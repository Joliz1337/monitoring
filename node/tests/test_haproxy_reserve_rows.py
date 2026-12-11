"""Tests for names and `add server` commands of reserve HAProxy rows (services/haproxy_reserve_rows).

Runnable with plain stdlib:  python -m unittest discover -s node/tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.haproxy_reserve_rows import (  # noqa: E402
    AddFailure,
    add_failure,
    add_server_command,
    effective_options,
    has_check,
    parse_reserve_row,
    reserve_row_name,
    reserve_rows,
)

CONFIG = """
defaults
    default-server inter 3s
backend tcp_x
    default-server check send-proxy-v2
    server srv9 1.2.3.4:443 weight 5 source 10.0.0.97  # основной
    default-server maxconn 10
    server srv10 1.2.3.5:443
    server-template tpl 3 example.org:443 check resolvers mydns init-addr none
listen other
    server srv9 9.9.9.9:80 backup
"""


class NameTests(unittest.TestCase):
    def test_name_round_trip(self):
        self.assertEqual(reserve_row_name("srv9", "10.0.0.113"), "srv9_rsv_10.0.0.113")
        self.assertEqual(parse_reserve_row("srv9_rsv_10.0.0.113"), ("srv9", "10.0.0.113"))

    def test_only_names_ending_with_an_ipv4_are_reserve_rows(self):
        for name in ("srv9", "srv9_o2", "srv9_rsv_", "srv9_rsv_host", "srv9_rsv_10.0.0", "srv9_rsv_::1"):
            self.assertIsNone(parse_reserve_row(name), name)

    def test_mark_inside_the_main_name_is_kept(self):
        self.assertEqual(parse_reserve_row("a_rsv_b_rsv_10.0.0.1"), ("a_rsv_b", "10.0.0.1"))


class ReserveRowsTests(unittest.TestCase):
    """Запасная строка — только своя: сервер из конфига с таким же по виду именем — обычный сервер."""

    CONFIG = ("backend tcp_x\n    server srv9 1.2.3.4:443\n    server old_rsv_10.0.0.5 1.2.3.6:443\n"
              "    server-template t_rsv_10.0.0. 3 example.org:443\n"
              "backend other\n    server srv9 9.9.9.9:80\n")

    def setUp(self):
        self.reads = 0

    def read_config(self) -> str:
        self.reads += 1
        return self.CONFIG

    def test_row_named_by_the_mark_and_absent_from_the_config_is_a_reserve_row(self):
        rows = [("tcp_x", "srv9"), ("tcp_x", "srv9_rsv_10.0.0.113"), ("other", "old_rsv_10.0.0.5")]
        self.assertEqual(reserve_rows(rows, self.read_config),
                         frozenset({("tcp_x", "srv9_rsv_10.0.0.113"), ("other", "old_rsv_10.0.0.5")}))

    def test_server_of_the_config_with_such_a_name_is_a_main_row(self):
        rows = [("tcp_x", "old_rsv_10.0.0.5"), ("tcp_x", "t_rsv_10.0.0.2")]
        self.assertEqual(reserve_rows(rows, self.read_config), frozenset())

    def test_config_is_read_only_when_such_a_name_is_there(self):
        self.assertEqual(reserve_rows([("tcp_x", "srv9"), ("other", "srv9")], self.read_config), frozenset())
        self.assertEqual(self.reads, 0)
        reserve_rows([("tcp_x", "srv9_rsv_10.0.0.113"), ("tcp_x", "srv8_rsv_10.0.0.113")], self.read_config)
        self.assertEqual(self.reads, 1)


class EffectiveOptionsTests(unittest.TestCase):
    def test_default_server_lines_above_come_first(self):
        self.assertEqual(effective_options(CONFIG, "tcp_x", "srv9"),
                         ["inter", "3s", "check", "send-proxy-v2", "weight", "5", "source", "10.0.0.97"])

    def test_default_server_below_the_line_does_not_apply(self):
        self.assertNotIn("maxconn", effective_options(CONFIG, "tcp_x", "srv9"))
        self.assertIn("maxconn", effective_options(CONFIG, "tcp_x", "srv10"))

    def test_same_name_in_another_rule_is_another_server(self):
        self.assertEqual(effective_options(CONFIG, "other", "srv9"), ["inter", "3s", "backup"])

    def test_template_server_takes_the_template_line(self):
        self.assertEqual(effective_options(CONFIG, "tcp_x", "tpl2"),
                         ["inter", "3s", "check", "send-proxy-v2", "maxconn", "10",
                          "check", "resolvers", "mydns", "init-addr", "none"])

    def test_row_missing_from_the_config_has_no_options(self):
        self.assertIsNone(effective_options(CONFIG, "tcp_x", "ghost"))
        self.assertIsNone(effective_options(CONFIG, "tcp_x", "tpl"))

    def test_new_defaults_section_drops_the_accumulated_default_server(self):
        config = "defaults\n default-server inter 3s\ndefaults\n default-server rise 2\n" \
                 "backend b\n server s 1.1.1.1:1\n"
        self.assertEqual(effective_options(config, "b", "s"), ["rise", "2"])


class CommandTests(unittest.TestCase):
    def test_command_keeps_the_line_and_swaps_the_source(self):
        options = ["check", "inter", "5s", "fall", "3", "rise", "2", "send-proxy-v2", "weight", "5",
                   "source", "10.0.0.97"]
        self.assertEqual(
            add_server_command("tcp_x", "srv9", "1.2.3.4:443", options, "10.0.0.113"),
            "add server tcp_x/srv9_rsv_10.0.0.113 1.2.3.4:443 check inter 5s fall 3 rise 2 send-proxy-v2 "
            "weight 5 source 10.0.0.113",
        )

    def test_options_haproxy_refuses_or_that_belong_to_the_main_row_are_dropped(self):
        options = ["resolvers", "mydns", "resolve-prefer", "ipv4", "init-addr", "none", "disabled",
                   "track", "b/s", "id", "7", "source", "10.0.0.97", "usesrc", "clientip", "check"]
        self.assertEqual(add_server_command("b", "s", "1.2.3.4:443", options, "10.0.0.113"),
                         "add server b/s_rsv_10.0.0.113 1.2.3.4:443 check source 10.0.0.113")

    def test_cookie_value_becomes_the_row_name(self):
        command = add_server_command("b", "s", "1.2.3.4:443", ["cookie", "s"], "10.0.0.113")
        self.assertIn(" cookie s_rsv_10.0.0.113 ", command)

    def test_check_is_seen_among_inherited_options(self):
        self.assertTrue(has_check(["inter", "3s", "check"]))
        self.assertFalse(has_check(["inter", "3s"]))


class ReplyTests(unittest.TestCase):
    def test_reply_kinds(self):
        self.assertIsNone(add_failure("New server registered."))
        self.assertIs(add_failure("Backend must use a dynamic load balancing to support dynamic servers."),
                      AddFailure.STATIC_BALANCE)
        self.assertIs(add_failure("Unknown command: 'add server'"), AddFailure.UNSUPPORTED)
        self.assertIs(add_failure("'resolvers' option is not accepted for dynamic server"), AddFailure.ERROR)
        self.assertIs(add_failure(""), AddFailure.ERROR)
