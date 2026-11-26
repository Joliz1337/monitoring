"""Тесты вставки запрета назначений в конфиг HAProxy (services/haproxy_dest_ban_config).

Запуск из node:  python -m unittest tests.test_haproxy_dest_ban_config -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.haproxy_dest_ban_config import (  # noqa: E402
    GuardedFrontend,
    apply_dest_ban,
    guarded_frontends,
    normalize_destination,
    server_host,
    strip_dest_ban,
)

ACL = "/etc/haproxy/torrent-dest-ban.acl"
HEAD = "global\n    maxconn 1000\n\n# === RULES START ===\n\n"
FRONTEND = "frontend tcp_lb\n    bind *:443\n    mode tcp\n    default_backend backend_tcp_lb\n"
BACKEND_HEAD = "backend backend_tcp_lb\n    mode tcp\n    balance roundrobin\n"
SERVER_A = "    server a 10.0.0.1:443 check\n"
SERVER_B = "    server b 10.0.0.2:443 check\n"
SERVER_C = "    server c 10.0.0.3:443 check\n"
END = "# === RULES END ===\n"
MIXED = HEAD + FRONTEND + "\n" + BACKEND_HEAD + SERVER_A + SERVER_B + SERVER_C + END
INSERT = (
    "    # torrent-dest-ban (auto)\n"
    "    acl torrent_dest_banned src -f /etc/haproxy/torrent-dest-ban.acl\n"
    "    use_backend torrent_ok__backend_tcp_lb if torrent_dest_banned\n"
)
MIRROR_HEAD = "backend torrent_ok__backend_tcp_lb\n"


def mirror_of(config: str, backend: str = "backend_tcp_lb") -> str:
    return config.split(f"backend torrent_ok__{backend}\n")[1]


class MixedRuleTest(unittest.TestCase):
    def test_mixed_rule_gets_acl_and_mirror(self):
        result = apply_dest_ban(MIXED, {"10.0.0.1", "10.0.0.2"}, ACL)
        self.assertEqual(result, (
            HEAD + FRONTEND + INSERT + "\n" + BACKEND_HEAD + SERVER_A + SERVER_B + SERVER_C
            + "\n" + MIRROR_HEAD + "    mode tcp\n    balance roundrobin\n" + SERVER_C + END
        ))

    def test_apply_is_idempotent_and_strip_restores_the_original(self):
        once = apply_dest_ban(MIXED, {"10.0.0.1"}, ACL)
        self.assertEqual(apply_dest_ban(once, {"10.0.0.1"}, ACL), once)
        self.assertEqual(strip_dest_ban(once), MIXED)
        self.assertEqual(apply_dest_ban(once, set(), ACL), MIXED)

    def test_config_without_destinations_is_returned_byte_for_byte(self):
        self.assertEqual(apply_dest_ban(MIXED, set(), ACL), MIXED)
        unterminated = MIXED.rstrip("\n")
        self.assertEqual(apply_dest_ban(unterminated, set(), ACL), unterminated)

    def test_destination_list_change_rebuilds_the_mirror(self):
        once = apply_dest_ban(MIXED, {"10.0.0.1"}, ACL)
        self.assertEqual(mirror_of(once), "    mode tcp\n    balance roundrobin\n" + SERVER_B + SERVER_C + END)
        twice = apply_dest_ban(once, {"10.0.0.1", "10.0.0.2"}, ACL)
        self.assertEqual(mirror_of(twice), "    mode tcp\n    balance roundrobin\n" + SERVER_C + END)

    def test_mirror_of_a_deleted_rule_is_removed(self):
        applied = apply_dest_ban(MIXED, {"10.0.0.1"}, ACL)
        # Так файл выглядит после delete_rule: frontend и основной backend вырезаны, второй набор остался
        orphaned = HEAD + MIRROR_HEAD + mirror_of(applied)
        result = apply_dest_ban(orphaned, {"10.0.0.1"}, ACL)
        self.assertNotIn("torrent_ok__", result)
        self.assertTrue(result.endswith("# === RULES START ===\n" + END), result)

    def test_domain_matches_without_case(self):
        config = MIXED.replace("10.0.0.1:443", "Node.Example.com:443")
        result = apply_dest_ban(config, {"node.example.com"}, ACL)
        self.assertEqual(mirror_of(result), "    mode tcp\n    balance roundrobin\n" + SERVER_B + SERVER_C + END)

    def test_source_copies_follow_their_own_address(self):
        copy = "    server a_o2 10.0.0.1:443 check source 192.0.2.7\n"
        config = MIXED.replace(SERVER_A, SERVER_A + copy)
        result = apply_dest_ban(config, {"10.0.0.1"}, ACL)
        self.assertEqual(mirror_of(result), "    mode tcp\n    balance roundrobin\n" + SERVER_B + SERVER_C + END)

    def test_comments_and_blank_lines_of_the_backend_are_copied(self):
        config = MIXED.replace(SERVER_B, "\n    # запасной\n" + SERVER_B)
        result = apply_dest_ban(config, {"10.0.0.1"}, ACL)
        self.assertEqual(
            mirror_of(result),
            "    mode tcp\n    balance roundrobin\n\n    # запасной\n" + SERVER_B + SERVER_C + END,
        )

    def test_comment_before_a_forbidden_last_server_does_not_grow_the_config(self):
        # Хвост из комментариев и пустых строк, оставшись во втором наборе, не вырезался бы следующим проходом
        tail = "    # server d 10.0.0.4:443 check\n\n"
        config = HEAD + FRONTEND + "\n" + BACKEND_HEAD + SERVER_C + tail + SERVER_A + END
        once = apply_dest_ban(config, {"10.0.0.1"}, ACL)
        self.assertEqual(mirror_of(once), "    mode tcp\n    balance roundrobin\n" + SERVER_C + END)
        self.assertEqual(apply_dest_ban(once, {"10.0.0.1"}, ACL), once)
        self.assertEqual(strip_dest_ban(once), config)

    def test_proxy_id_and_guid_are_not_copied(self):
        # HAProxy требует уникальных id и guid: копия сделала бы рабочий конфиг непроходящим проверку
        config = MIXED.replace("    balance roundrobin\n", "    balance roundrobin\n    id 77\n    guid lb-main\n")
        result = apply_dest_ban(config, {"10.0.0.1"}, ACL)
        self.assertEqual(mirror_of(result), "    mode tcp\n    balance roundrobin\n" + SERVER_B + SERVER_C + END)
        self.assertEqual(apply_dest_ban(result, {"10.0.0.1"}, ACL), result)

    def test_two_frontends_share_one_mirror(self):
        second = FRONTEND.replace("tcp_lb", "tcp_lb2").replace("*:443", "*:8443").replace("backend_tcp_lb2", "backend_tcp_lb")
        config = HEAD + FRONTEND + "\n" + second + "\n" + BACKEND_HEAD + SERVER_A + SERVER_C + END
        result = apply_dest_ban(config, {"10.0.0.1"}, ACL)
        self.assertEqual(result.count(INSERT), 2)
        self.assertEqual(result.count(MIRROR_HEAD), 1)

    def test_next_rule_stays_after_the_mirror(self):
        other = "\nfrontend tcp_one\n    bind *:8443\n    default_backend backend_tcp_one\n\nbackend backend_tcp_one\n    server srv1 10.0.0.9:443 check\n"
        config = HEAD + FRONTEND + "\n" + BACKEND_HEAD + SERVER_A + SERVER_C + other + END
        result = apply_dest_ban(config, {"10.0.0.1"}, ACL)
        self.assertEqual(mirror_of(result), "    mode tcp\n    balance roundrobin\n" + SERVER_C + other + END)
        self.assertEqual(apply_dest_ban(result, {"10.0.0.1"}, ACL), result)
        self.assertEqual(strip_dest_ban(result), config)


class SkippedRulesTest(unittest.TestCase):
    def assert_untouched(self, config: str, destinations: set[str]) -> None:
        self.assertEqual(apply_dest_ban(config, destinations, ACL), config)

    def test_rule_with_only_forbidden_or_only_allowed_servers_is_untouched(self):
        self.assert_untouched(MIXED, {"10.0.0.1", "10.0.0.2", "10.0.0.3"})
        self.assert_untouched(MIXED, {"10.9.9.9"})

    def test_frontend_with_its_own_use_backend_is_skipped(self):
        config = MIXED.replace("    default_backend", "    use_backend other if { src 192.0.2.0/24 }\n    default_backend")
        self.assert_untouched(config, {"10.0.0.1"})

    def test_frontend_with_two_default_backends_is_skipped(self):
        config = MIXED.replace("    default_backend backend_tcp_lb\n", "    default_backend backend_tcp_lb\n    default_backend other\n")
        self.assert_untouched(config, {"10.0.0.1"})

    def test_backend_with_server_template_is_skipped(self):
        config = MIXED.replace(SERVER_C, "    server-template pool 3 10.0.1.1:443 check\n")
        self.assert_untouched(config, {"10.0.0.1"})

    def test_backend_with_use_server_is_skipped(self):
        # use-server на запрещённый сервер во втором наборе ссылался бы на строку, которой там нет
        config = MIXED.replace(SERVER_C, SERVER_C + "    use-server a if { src 192.0.2.0/24 }\n")
        self.assert_untouched(config, {"10.0.0.1"})

    def test_listen_section_is_skipped(self):
        config = HEAD + "listen tcp_lb\n    bind *:443\n" + SERVER_A + SERVER_C + END
        self.assert_untouched(config, {"10.0.0.1"})

    def test_frontend_pointing_at_a_missing_backend_is_skipped(self):
        self.assert_untouched(HEAD + FRONTEND + END, {"10.0.0.1"})

    def test_backend_defined_twice_is_skipped(self):
        config = MIXED.replace(END, "\n" + BACKEND_HEAD + SERVER_A + END)
        self.assert_untouched(config, {"10.0.0.1"})


class AddressTest(unittest.TestCase):
    def test_server_host(self):
        cases = {
            "10.0.0.1:443": "10.0.0.1",
            "Ex.Com:443": "ex.com",
            "example.com": "example.com",
            "[2001:DB8::1]:443": "2001:db8::1",
            "ipv4@10.0.0.1:443": "10.0.0.1",
        }
        for address, host in cases.items():
            with self.subTest(address=address):
                self.assertEqual(server_host(address), host)

    def test_normalize_destination(self):
        self.assertEqual(normalize_destination(" 2001:0DB8::0001 "), "2001:db8::1")
        self.assertEqual(normalize_destination("Node.Example.COM"), "node.example.com")
        self.assertEqual(normalize_destination("node.example.com."), "node.example.com")


class GuardedFrontendsTest(unittest.TestCase):
    def test_ports_of_binds_without_accept_proxy(self):
        binds = "    bind 1.1.1.1:443,1.1.1.2:8443\n    bind *:9000-9010 accept-proxy\n    bind :2053\n    bind :443\n"
        applied = apply_dest_ban(MIXED.replace("    bind *:443\n", binds), {"10.0.0.1"}, ACL)
        self.assertEqual(guarded_frontends(applied), [
            GuardedFrontend("tcp_lb", "backend_tcp_lb", ((443, 443), (8443, 8443), (2053, 2053))),
        ])

    def test_port_range_is_kept_as_a_range(self):
        applied = apply_dest_ban(MIXED.replace("*:443", "*:9000-9010"), {"10.0.0.1"}, ACL)
        self.assertEqual(guarded_frontends(applied)[0].ports, ((9000, 9010),))

    def test_frontend_without_the_insert_is_not_guarded(self):
        self.assertEqual(guarded_frontends(MIXED), [])


if __name__ == "__main__":
    unittest.main()
