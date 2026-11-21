import ipaddress
import unittest
from typing import Optional

from app.services.haproxy_config_lines import ServerLine, server_lines
from app.services.haproxy_live_apply import (
    LivePlan, LiveRefusal, NewRow, Readdress, apply_live, live_plan_or_refusal, plan_live_change,
)
from app.services.haproxy_reserve_rows import REGISTERED_REPLY

BASE = """global
    stats socket /var/run/haproxy.sock mode 660 level admin
defaults
    mode tcp
frontend tcp_lb
    bind *:443
    default_backend backend_tcp_lb
backend backend_tcp_lb
    balance leastconn
    server srv1 10.0.0.1:443 check inter 5s fall 3 rise 2
    server srv2 10.0.0.2:443 check inter 5s fall 3 rise 2
"""
LB = "backend_tcp_lb"
SRV2 = "    server srv2 10.0.0.2:443 check inter 5s fall 3 rise 2\n"
SRV3 = "    server srv3 10.0.0.3:443 check\n"
HEAD = "global\n    stats socket /run/h.sock level admin\ndefaults\n    mode tcp\n"
CHECK = ("check", "inter", "5s", "fall", "3", "rise", "2")
NEW_SRV3 = NewRow(LB, "srv3", ServerLine("10.0.0.3:443", CHECK, ()))
ADD_SRV3 = f"add server {LB}/srv3 10.0.0.3:443 check inter 5s fall 3 rise 2"
REFUSED_ADD = "Backend must use a dynamic load balancing to support dynamic servers."
PERMISSION_DENIED = "Permission denied\n"
STATES = {"ready": "UP", "maint": "MAINT"}
# Правило с server-template, у которого вместо числа серверов диапазон номеров
RANGED = BASE + "    server-template tpl 3-5 example.org:443 check\n"
# Имя по образцу запасной строки автоотключения: <сервер>_rsv_<IPv4>
RESERVE_NAMED = "edge_rsv_10.0.0.77"


def edited(old: str, new: str) -> Optional[LivePlan]:
    return plan_live_change(BASE, BASE.replace(old, new))


def shown_address(ip: str, port: int) -> str:
    """Колонка addr в show stat: HAProxy печатает IPv6 в каноническом виде и в скобках."""
    parsed = ipaddress.ip_address(ip)
    return f"[{parsed}]:{port}" if parsed.version == 6 else f"{parsed}:{port}"


class FakeHAProxy:
    """Строки правил за админ-сокетом: выполняет команды apply_live, срез отдаёт как read_live_proxies()."""

    def __init__(self, config: str):
        self.rows = {key: {"name": key[1], "status": "UP", "addr": line.address}
                     for key, line in server_lines(config).items()}
        self.commands: list[str] = []
        self.reads = 0
        # Ответ на любую add server; строка при этом не регистрируется
        self.add_reply: Optional[str] = None
        # Команда → ответ HAProxy, который её не выполнил
        self.answers: dict[str, str] = {}
        self.socket_down = False

    def run(self, command: str) -> str:
        self.commands.append(command)
        if self.socket_down:
            raise OSError("Connection refused")
        if command in self.answers:
            return self.answers[command]
        words = command.split()
        backend, name = words[2].split("/", 1)
        if words[0] == "add":
            return self._add(backend, name, words[3])
        row = self.rows.get((backend, name))
        if row is None:
            return "No such server.\n"
        if words[0] == "enable":
            return ""
        if words[3] == "state":
            row["status"] = STATES[words[4]]
            return ""
        previous = row["addr"]
        row["addr"] = shown_address(words[4], int(words[6]))
        return f"IP changed from '{previous}' to '{row['addr']}' by 'stats socket command'\n"

    def _add(self, backend: str, name: str, address: str) -> str:
        if self.add_reply is not None:
            return self.add_reply
        if (backend, name) in self.rows:
            return "Already exists a server with the same name in backend.\n"
        self.rows[(backend, name)] = {"name": name, "status": "MAINT", "addr": address}
        return f"{REGISTERED_REPLY}\n"

    def read(self) -> list[dict]:
        self.reads += 1
        if self.socket_down:
            raise OSError("Connection refused")
        proxies: dict[str, dict] = {}
        for (backend, _name), row in self.rows.items():
            proxies.setdefault(backend, {"name": backend, "servers": []})["servers"].append(dict(row))
        return list(proxies.values())


class PlanLiveChangeTests(unittest.TestCase):
    def test_same_text_is_an_empty_plan(self):
        plan = plan_live_change(BASE, BASE)
        self.assertTrue(plan.is_empty)
        self.assertEqual(plan.summary(), "no functional changes")

    def test_comments_blank_lines_and_spacing_change_nothing(self):
        # перевод строки в начале: иначе замена задела бы и «default_backend backend_tcp_lb»
        self.assertTrue(edited("\nbackend backend_tcp_lb\n", "\n\n# правило\nbackend   backend_tcp_lb   # lb\n").is_empty)

    def test_reordered_servers_change_nothing(self):
        swapped = BASE.replace(SRV2, "").replace("    server srv1", SRV2 + "    server srv1")
        self.assertTrue(plan_live_change(BASE, swapped).is_empty)

    def test_added_server(self):
        plan = edited(SRV2, SRV2 + "    server srv3 10.0.0.3:443 check inter 5s fall 3 rise 2 source 10.0.0.97\n")
        self.assertEqual(plan, LivePlan(add=(NewRow(LB, "srv3", ServerLine("10.0.0.3:443", CHECK + ("source", "10.0.0.97"), ())),)))
        self.assertEqual(plan.summary(), "+1 server")

    def test_removed_server(self):
        plan = edited(SRV2, "")
        self.assertEqual(plan, LivePlan(remove=((LB, "srv2"),)))
        self.assertEqual(plan.summary(), "-1 server")

    def test_changed_address_and_port(self):
        plan = edited("10.0.0.2:443", "10.0.0.9:8443")
        self.assertEqual(plan, LivePlan(readdress=(Readdress(LB, "srv2", "10.0.0.9", 8443),)))
        self.assertEqual(plan.summary(), "1 address changed")

    def test_ipv6_address(self):
        self.assertEqual(edited("10.0.0.2:443", "[2001:db8::1]:443").readdress, (Readdress(LB, "srv2", "2001:db8::1", 443),))

    def test_everything_at_once_reads_as_one_summary(self):
        new = BASE.replace("10.0.0.1:443", "10.0.0.8:443").replace(SRV2, "    server srv3 10.0.0.3:443 check\n    server srv4 10.0.0.4:443 check\n")
        self.assertEqual(plan_live_change(BASE, new).summary(), "+2 servers, -1 server, 1 address changed")

    def test_plural_of_addresses_and_servers(self):
        new = BASE.replace("10.0.0.1:443", "10.0.0.8:443").replace("10.0.0.2:443", "10.0.0.9:443")
        self.assertEqual(plan_live_change(BASE, new).summary(), "2 addresses changed")
        self.assertEqual(plan_live_change(BASE, BASE.replace(SRV2, "").replace("    server srv1 10.0.0.1:443 check inter 5s fall 3 rise 2\n", "")).summary(), "-2 servers")

    def test_changes_that_need_a_reload(self):
        cases = {
            "опция строки": ("server srv2 10.0.0.2:443 check", "server srv2 10.0.0.2:443 weight 5 check"),
            "порт входа": ("bind *:443", "bind *:8443"),
            "алгоритм": ("balance leastconn", "balance roundrobin"),
            "новое правило": ("frontend tcp_lb", "frontend extra\n    bind *:9000\nfrontend tcp_lb"),
            "default-server": ("    balance leastconn\n", "    balance leastconn\n    default-server maxconn 5\n"),
            "домен вместо адреса": ("10.0.0.2:443", "example.org:443"),
            "таймаут": ("    mode tcp\n", "    mode tcp\n    timeout connect 5s\n"),
        }
        for name, (old, new) in cases.items():
            with self.subTest(name):
                self.assertIsNone(edited(old, new))

    def test_new_server_that_haproxy_would_not_take(self):
        for line in ("server srv3 example.org:443 check",
                     "server srv3 10.0.0.3:443 check resolvers mydns",
                     "server srv3 10.0.0.3:443 ssl verify none",
                     "server srv3 10.0.0.3:443 disabled",
                     "server srv3 10.0.0.3:443 weight"):
            with self.subTest(line):
                self.assertIsNone(edited(SRV2, SRV2 + f"    {line}\n"))

    def test_address_must_be_strictly_numeric(self):
        for address in ("10.0.0.3", "ipv4@10.0.0.3:443", "unix@/run/s.sock", "10.0.0.3:+1", "10.0.0.3:443-445",
                        "2001:db8::1:443", "[2001:db8::1]", "10.0.0.3:0", "10.0.0.3:65536", "10.0.0.300:443",
                        "[fe80::1%eth0]:443", "[10.0.0.3]:443", "[2001:db8::1]:44x"):
            with self.subTest(address):
                self.assertIsNone(edited(SRV2, SRV2 + f"    server srv3 {address} check\n"))
                self.assertIsNone(edited("10.0.0.2:443", address))

    def test_static_balance_takes_no_new_server_but_lets_others_change(self):
        static = BASE.replace("balance leastconn", "balance source")
        self.assertIsNone(plan_live_change(static, static.replace(SRV2, SRV2 + SRV3)))
        self.assertEqual(plan_live_change(static, static.replace(SRV2, "")).remove, ((LB, "srv2"),))
        self.assertEqual(len(plan_live_change(static, static.replace("10.0.0.2:443", "10.0.0.9:443")).readdress), 1)
        consistent = static.replace("balance source", "balance source\n    hash-type consistent")
        self.assertEqual(len(plan_live_change(consistent, consistent.replace(SRV2, SRV2 + SRV3)).add), 1)

    def test_hash_type_of_the_defaults_section_counts(self):
        inherited = BASE.replace("    mode tcp\n", "    mode tcp\n    hash-type consistent\n").replace("balance leastconn", "balance uri")
        self.assertEqual(len(plan_live_change(inherited, inherited.replace(SRV2, SRV2 + SRV3)).add), 1)

    def test_server_moved_under_another_default_server_needs_a_reload(self):
        old = BASE.replace(SRV2, "    default-server maxconn 5\n" + SRV2)
        new = BASE.replace(SRV2, SRV2 + "    default-server maxconn 5\n")
        self.assertIsNone(plan_live_change(old, new))

    def test_removed_domain_server_goes_live(self):
        old = BASE.replace(SRV2, SRV2 + "    server srv3 example.org:443 resolvers mydns init-addr none\n")
        self.assertEqual(plan_live_change(old, BASE).remove, ((LB, "srv3"),))

    def test_order_is_a_change_for_first_and_static_balance(self):
        for algorithm in ("first", "source", "static-rr"):
            with self.subTest(algorithm):
                base = BASE.replace("balance leastconn", f"balance {algorithm}")
                swapped = base.replace(SRV2, "").replace("    server srv1", SRV2 + "    server srv1")
                self.assertIsNone(plan_live_change(base, swapped))

    def test_first_takes_no_new_server_but_lets_others_change(self):
        first = BASE.replace("balance leastconn", "balance first")
        self.assertIsNone(plan_live_change(first, first.replace(SRV2, SRV2 + SRV3)))
        self.assertEqual(plan_live_change(first, first.replace(SRV2, "")).remove, ((LB, "srv2"),))
        self.assertEqual(len(plan_live_change(first, first.replace("10.0.0.2:443", "10.0.0.9:443")).readdress), 1)

    def test_algorithm_of_the_defaults_section_counts(self):
        inherited = BASE.replace("    balance leastconn\n", "").replace("    mode tcp\n", "    mode tcp\n    balance source\n")
        self.assertIsNone(plan_live_change(inherited, inherited.replace(SRV2, SRV2 + SRV3)))
        own = inherited.replace("\nbackend backend_tcp_lb\n", "\nbackend backend_tcp_lb\n    balance leastconn\n")
        self.assertEqual(len(plan_live_change(own, own.replace(SRV2, SRV2 + SRV3)).add), 1)

    def test_named_defaults_take_no_new_server(self):
        named = BASE.replace("\nbackend backend_tcp_lb\n", "\nbackend backend_tcp_lb from base\n")
        self.assertIsNone(plan_live_change(named, named.replace(SRV2, SRV2 + SRV3)))
        self.assertEqual(plan_live_change(named, named.replace(SRV2, "")).remove, ((LB, "srv2"),))

    def test_output_follows_the_order_of_the_config(self):
        two = BASE + "backend second\n    balance leastconn\n    server a 10.1.0.1:443\n"
        new = two.replace("    server srv1", "    server srv9 10.0.0.9:443\n    server srv1").replace(
            "server a 10.1.0.1:443\n", "server a 10.1.0.1:443\n    server b 10.1.0.2:443\n")
        plan = plan_live_change(two, new)
        self.assertEqual([(row.backend, row.name) for row in plan.add], [(LB, "srv9"), ("second", "b")])

    def test_same_text_with_preprocessor_lines_is_an_empty_plan(self):
        text = HEAD + "backend b\n    server s1 10.0.0.1:443\n.if defined(SPARE)\n    server s2 10.0.0.2:443\n.endif\n"
        self.assertTrue(plan_live_change(text, text).is_empty)

    def test_preprocessor_blocks_go_through_a_reload(self):
        inside = HEAD + "backend b\n    balance roundrobin\n    server s1 10.0.0.1:443\n.if defined(SPARE)\n    server s2 10.0.0.2:443\n.endif\n"
        grown = inside.replace("    server s2 10.0.0.2:443\n", "    server s2 10.0.0.2:443\n    server s3 10.0.0.3:443\n")
        moved_out = HEAD + "backend b\n    balance roundrobin\n    server s1 10.0.0.1:443\n    server s2 10.0.0.2:443\n.if defined(SPARE)\n.endif\n"
        self.assertIsNone(plan_live_change(inside, grown))
        self.assertIsNone(plan_live_change(inside, moved_out))

    def test_template_line_makes_order_a_change_for_first(self):
        old = HEAD + "backend b\n    balance first\n    server-template web 2 10.0.1.1:443\n    server s1 10.0.0.1:443\n"
        new = HEAD + "backend b\n    balance first\n    server s1 10.0.0.1:443\n    server-template web 2 10.0.1.1:443\n"
        self.assertIsNone(plan_live_change(old, new))

    def test_named_defaults_make_the_algorithm_unknown(self):
        old = ("defaults base\n    mode tcp\n    balance first\ndefaults\n    mode tcp\n"
               "backend b from base\n    server s1 10.0.0.1:443 maxconn 10\n    server s2 10.0.0.2:443 maxconn 10\n")
        swapped = old.replace("    server s1 10.0.0.1:443 maxconn 10\n    server s2 10.0.0.2:443 maxconn 10\n",
                              "    server s2 10.0.0.2:443 maxconn 10\n    server s1 10.0.0.1:443 maxconn 10\n")
        self.assertIsNone(plan_live_change(old, swapped))
        self.assertEqual(plan_live_change(old, old.replace("    server s2 10.0.0.2:443 maxconn 10\n", "")).remove, (("b", "s2"),))
        self.assertEqual(len(plan_live_change(old, old.replace("10.0.0.2:443", "10.0.0.9:443")).readdress), 1)

    def test_balance_hash_is_static_unless_consistent(self):
        old = HEAD + "backend b\n    balance hash req.hdr(host)\n    server s1 10.0.0.1:443\n    server s2 10.0.0.2:443\n"
        grown = old.replace("    server s2 10.0.0.2:443\n", "    server s2 10.0.0.2:443\n    server s3 10.0.0.3:443\n")
        swapped = old.replace("    server s1 10.0.0.1:443\n    server s2 10.0.0.2:443\n",
                              "    server s2 10.0.0.2:443\n    server s1 10.0.0.1:443\n")
        self.assertIsNone(plan_live_change(old, grown))
        self.assertIsNone(plan_live_change(old, swapped))
        consistent = old.replace("balance hash", "hash-type consistent\n    balance hash")
        grown = consistent.replace("    server s2 10.0.0.2:443\n", "    server s2 10.0.0.2:443\n    server s3 10.0.0.3:443\n")
        self.assertEqual(len(plan_live_change(consistent, grown).add), 1)

    def test_static_rr_stays_static_with_consistent_hash_type(self):
        old = (HEAD.replace("    mode tcp\n", "    mode tcp\n    hash-type consistent\n")
               + "backend b\n    balance static-rr\n    server s1 10.0.0.1:443\n    server s2 10.0.0.2:443\n")
        grown = old.replace("    server s2 10.0.0.2:443\n", "    server s2 10.0.0.2:443\n    server s3 10.0.0.3:443\n")
        self.assertIsNone(plan_live_change(old, grown))

    def test_same_options_split_differently_change_nothing(self):
        old = HEAD + "backend b\n    default-server maxconn 5\n    server s1 10.0.0.1:443 check\n"
        new = HEAD + "backend b\n    server s1 10.0.0.1:443 maxconn 5 check\n    default-server maxconn 5\n"
        self.assertTrue(plan_live_change(old, new).is_empty)

    def test_same_address_spelled_differently_changes_nothing(self):
        old = HEAD + "backend b\n    server s1 10.0.0.1:443\n"
        self.assertTrue(plan_live_change(old, old.replace("10.0.0.1:443", "10.0.0.1:0443")).is_empty)

    def test_same_ipv6_address_spelled_differently_changes_nothing(self):
        old = HEAD + "backend b\n    server s1 [2001:db8::1]:443\n"
        self.assertTrue(plan_live_change(old, old.replace("[2001:db8::1]", "[2001:DB8:0::1]")).is_empty)

    def test_readdress_carries_the_canonical_ipv6_text(self):
        old = HEAD + "backend b\n    server s1 10.0.0.1:443\n"
        plan = plan_live_change(old, old.replace("10.0.0.1", "[2001:DB8:0::1]"))
        self.assertEqual(plan.readdress, (Readdress("b", "s1", "2001:db8::1", 443),))

    def test_named_defaults_of_the_nearest_defaults_make_the_algorithm_unknown(self):
        old = ("defaults base\n    mode tcp\n    balance first\ndefaults d2 from base\n    mode tcp\n"
               "backend b\n    server s1 10.0.0.1:443\n    server s2 10.0.0.2:443\n")
        swapped = old.replace("    server s1 10.0.0.1:443\n    server s2 10.0.0.2:443\n",
                              "    server s2 10.0.0.2:443\n    server s1 10.0.0.1:443\n")
        self.assertIsNone(plan_live_change(old, swapped))
        self.assertIsNone(plan_live_change(old, old + "    server s3 10.0.0.3:443\n"))
        self.assertEqual(plan_live_change(old, old.replace("    server s2 10.0.0.2:443\n", "")).remove, (("b", "s2"),))
        self.assertEqual(len(plan_live_change(old, old.replace("10.0.0.2:443", "10.0.0.9:443")).readdress), 1)

    def test_every_part_of_the_plan_follows_the_order_of_the_config(self):
        old = (HEAD + "backend first_rule\n    balance leastconn\n    server a 10.0.0.1:443\n    server b 10.0.0.2:443\n"
               "backend second\n    balance leastconn\n    server c 10.1.0.1:443\n    server d 10.1.0.2:443\n")
        new = (old.replace("    server b 10.0.0.2:443\n", "").replace("server a 10.0.0.1:443", "server a 10.0.0.9:443")
               .replace("    server c 10.1.0.1:443\n    server d 10.1.0.2:443\n", "    server d 10.1.0.8:443\n"))
        plan = plan_live_change(old, new)
        self.assertEqual(plan.remove, (("first_rule", "b"), ("second", "c")))
        self.assertEqual([(r.backend, r.name) for r in plan.readdress], [("first_rule", "a"), ("second", "d")])

    def test_range_template_sends_any_server_change_of_its_rule_to_a_reload(self):
        # Слот диапазона (`3-5`) не узнаётся разбором: доживающую строку такого правила автоотключение
        # приняло бы за свой сервер и вернуло в работу
        changes = {
            "удаление": RANGED.replace(SRV2, ""),
            "добавление": RANGED.replace(SRV2, SRV2 + SRV3),
            "смена адреса": RANGED.replace("10.0.0.2:443", "10.0.0.9:443"),
            "порядок": RANGED.replace(SRV2, "").replace("    server srv1", SRV2 + "    server srv1"),
        }
        for name, new in changes.items():
            with self.subTest(name):
                self.assertIsNone(plan_live_change(RANGED, new))
                self.assertIsNone(plan_live_change(new, RANGED))

    def test_range_template_leaves_a_change_without_meaning_and_other_rules_alone(self):
        self.assertTrue(plan_live_change(RANGED, RANGED + "# заметка\n").is_empty)
        two = RANGED + "backend second\n    balance leastconn\n    server a 10.1.0.1:443\n    server b 10.1.0.2:443\n"
        self.assertEqual(plan_live_change(two, two.replace("    server b 10.1.0.2:443\n", "")).remove, (("second", "b"),))

    def test_plain_template_count_keeps_the_removal_live(self):
        counted = BASE + "    server-template tpl 3 10.0.0.50:443 check\n"
        self.assertEqual(plan_live_change(counted, counted.replace(SRV2, "")).remove, ((LB, "srv2"),))

    def test_removal_of_a_server_named_like_a_reserve_row_needs_a_reload(self):
        # После удаления из файла такую строку все части ноды считали бы запасной строкой автоотключения
        named = BASE.replace("server srv2 ", f"server {RESERVE_NAMED} ")
        self.assertIsNone(plan_live_change(named, BASE.replace(SRV2, "")))
        self.assertEqual(len(plan_live_change(named, named.replace("10.0.0.2:443", "10.0.0.9:443")).readdress), 1)

    def test_removal_of_a_name_that_only_looks_like_a_reserve_row_goes_live(self):
        named = BASE.replace("server srv2 ", "server edge_rsv_spare ")
        self.assertEqual(plan_live_change(named, BASE.replace(SRV2, "")).remove, ((LB, "edge_rsv_spare"),))


def swapped(config: str) -> str:
    return config.replace(SRV2, "").replace("    server srv1", SRV2 + "    server srv1")


class ReloadReasonTests(unittest.TestCase):
    """Причина reload — фраза из постоянного набора с именами правила и сервера: по ней оператор
    объясняет массовые reload в журнале синхронизации панели."""

    def test_each_kind_of_change_names_its_reason(self):
        static = BASE.replace("balance leastconn", "balance source")
        first = BASE.replace("balance leastconn", "balance first")
        named = BASE.replace("\nbackend backend_tcp_lb\n", "\nbackend backend_tcp_lb from base\n")
        reserve = BASE.replace("server srv2 ", f"server {RESERVE_NAMED} ")
        ordered = HEAD + "backend b\n    balance first\n    server-template web 2 10.0.1.1:443\n"
        ordered += "    server s1 10.0.0.1:443\n"
        blocks = HEAD + "backend b\n    server s1 10.0.0.1:443\n.if defined(SPARE)\n"
        blocks += "    server s2 10.0.0.2:443\n.endif\n"
        domain = "    server srv3 example.org:443\n"
        cases = {
            "sections added or removed": (BASE, BASE + "backend extra\n    server x 10.9.9.9:443\n"),
            "frontend tcp_lb changed outside server lines": (BASE, BASE.replace("bind *:443", "bind *:8443")),
            "preprocessor directives in the config": (blocks, blocks.replace("10.0.0.2", "10.0.0.9")),
            f"options of {LB}/srv2 changed": (BASE, BASE.replace(SRV2, SRV2.replace(" check", " weight 5 check"))),
            f"{LB}/srv2: address is not numeric": (BASE, BASE.replace("10.0.0.2:443", "example.org:443")),
            f"{LB}/srv3: address is not numeric": (BASE, BASE.replace(SRV2, SRV2 + domain)),
            f"new {LB}/srv3 has options add server does not take": (
                BASE, BASE.replace(SRV2, SRV2 + "    server srv3 10.0.0.3:443 ssl verify none\n")),
            f"new {LB}/srv3 in a rule balanced statically or by first": (static, static.replace(SRV2, SRV2 + SRV3)),
            f"new {LB}/srv3 under named defaults": (named, named.replace(SRV2, SRV2 + SRV3)),
            f"order of servers changed in {LB}, where it matters": (first, swapped(first)),
            "server-template in b, where server order matters": (ordered, ordered + "    server s2 10.0.0.2:443\n"),
            f"server lines changed in {LB} with a range server-template": (RANGED, RANGED.replace(SRV2, "")),
            f"removed {LB}/{RESERVE_NAMED} is named like a reserve row": (reserve, BASE.replace(SRV2, "")),
        }
        for reason, (old, new) in cases.items():
            with self.subTest(reason):
                self.assertEqual(live_plan_or_refusal(old, new), LiveRefusal(reason))
                self.assertIsNone(plan_live_change(old, new))

    def test_named_defaults_elsewhere_name_the_new_server(self):
        # Правило выше берёт defaults как обычно, а `from` стоит у другого правила
        old = "defaults base\n    mode tcp\n" + BASE + "backend other from base\n    server o1 10.2.0.1:443\n"
        self.assertEqual(live_plan_or_refusal(old, old.replace(SRV2, SRV2 + SRV3)),
                         LiveRefusal(f"new {LB}/srv3 under named defaults"))

    def test_change_that_goes_live_is_a_plan(self):
        self.assertEqual(live_plan_or_refusal(BASE, BASE.replace(SRV2, "")), LivePlan(remove=((LB, "srv2"),)))
        self.assertEqual(live_plan_or_refusal(BASE, BASE), LivePlan())


class ApplyLiveTests(unittest.TestCase):
    def setUp(self):
        self.haproxy = FakeHAProxy(BASE)

    def test_commands_for_each_kind_of_change(self):
        plan = LivePlan(add=(NewRow(LB, "srv3", ServerLine("10.0.0.3:443", CHECK, ())),), remove=((LB, "srv1"),),
                        readdress=(Readdress(LB, "srv2", "10.0.0.9", 8443),))
        self.assertIsNone(apply_live(plan, self.haproxy.run, self.haproxy.read))
        self.assertEqual(self.haproxy.commands, [
            f"set server {LB}/srv2 addr 10.0.0.9 port 8443",
            f"add server {LB}/srv3 10.0.0.3:443 check inter 5s fall 3 rise 2",
            f"enable health {LB}/srv3",
            f"set server {LB}/srv3 state ready",
            f"set server {LB}/srv1 state maint",
        ])
        self.assertEqual(self.haproxy.reads, 1)

    def test_server_without_check_gets_no_enable_health(self):
        plan = LivePlan(add=(NewRow(LB, "srv3", ServerLine("10.0.0.3:443", ("weight", "5"), ())),))
        self.assertIsNone(apply_live(plan, self.haproxy.run, self.haproxy.read))
        self.assertEqual(self.haproxy.commands,
                         [f"add server {LB}/srv3 10.0.0.3:443 weight 5", f"set server {LB}/srv3 state ready"])

    def test_options_of_default_server_go_into_the_command(self):
        # default-server на строку, добавленную через сокет, не действует
        plan = LivePlan(add=(NewRow(LB, "srv3", ServerLine("10.0.0.3:443", ("check",), ("maxconn", "5"))),))
        self.assertIsNone(apply_live(plan, self.haproxy.run, self.haproxy.read))
        self.assertEqual(self.haproxy.commands[0], f"add server {LB}/srv3 10.0.0.3:443 maxconn 5 check")

    def test_readdressed_row_keeps_its_state(self):
        self.haproxy.rows[(LB, "srv2")]["status"] = "MAINT"
        plan = LivePlan(readdress=(Readdress(LB, "srv2", "10.0.0.9", 8443),))
        self.assertIsNone(apply_live(plan, self.haproxy.run, self.haproxy.read))
        self.assertEqual(self.haproxy.commands, [f"set server {LB}/srv2 addr 10.0.0.9 port 8443"])
        self.assertEqual(self.haproxy.rows[(LB, "srv2")], {"name": "srv2", "status": "MAINT", "addr": "10.0.0.9:8443"})

    def test_readdress_of_ipv6_row_is_verified(self):
        plan = LivePlan(readdress=(Readdress(LB, "srv2", "2001:DB8:0::9", 443),))
        self.assertIsNone(apply_live(plan, self.haproxy.run, self.haproxy.read))
        self.assertEqual(self.haproxy.commands, [f"set server {LB}/srv2 addr 2001:DB8:0::9 port 443"])
        self.assertEqual(self.haproxy.rows[(LB, "srv2")]["addr"], "[2001:db8::9]:443")

    def test_refused_add_is_an_error(self):
        self.haproxy.add_reply = REFUSED_ADD
        refusal = apply_live(LivePlan(add=(NEW_SRV3,), remove=((LB, "srv1"),)), self.haproxy.run, self.haproxy.read)
        self.assertIn(ADD_SRV3, refusal.reason)
        self.assertIn(REFUSED_ADD, refusal.reason)
        self.assertEqual((self.haproxy.commands, self.haproxy.reads), ([ADD_SRV3], 0))
        self.assertFalse(refusal.touched)

    def test_failed_enable_health_is_an_error(self):
        # Без enable health строка встала бы в работу без проверок, а сверка этого не видит
        self.haproxy.answers[f"enable health {LB}/srv3"] = "Health checks are not configured on this server.\n"
        refusal = apply_live(LivePlan(add=(NEW_SRV3,)), self.haproxy.run, self.haproxy.read)
        self.assertIn(f"enable health {LB}/srv3", refusal.reason)
        self.assertNotIn(f"set server {LB}/srv3 state ready", self.haproxy.commands)
        self.assertTrue(refusal.touched)

    def test_error_reply_to_a_state_command_is_an_error(self):
        self.haproxy.answers[f"set server {LB}/srv1 state maint"] = PERMISSION_DENIED
        plan = LivePlan(remove=((LB, "srv1"), (LB, "srv2")))
        refusal = apply_live(plan, self.haproxy.run, self.haproxy.read)
        self.assertIn(f"set server {LB}/srv1 state maint", refusal.reason)
        self.assertIn("Permission denied", refusal.reason)
        self.assertEqual((len(self.haproxy.commands), self.haproxy.reads), (1, 0))
        self.assertFalse(refusal.touched)

    def test_added_row_left_in_maint_is_an_error(self):
        # HAProxy промолчал, но строку не включил — это видит только сверка
        self.haproxy.answers[f"set server {LB}/srv3 state ready"] = ""
        refusal = apply_live(LivePlan(add=(NEW_SRV3,)), self.haproxy.run, self.haproxy.read)
        self.assertIn(f"{LB}/srv3", refusal.reason)
        self.assertIn("MAINT", refusal.reason)
        self.assertTrue(refusal.touched)

    def test_added_row_without_status_is_an_error(self):
        # Строку CSV, обрезанную лимитом ответа сокета, _parse_show_stat отдаёт с пустым статусом
        def truncated() -> list[dict]:
            proxies = self.haproxy.read()
            for row in proxies[0]["servers"]:
                if row["name"] == "srv3":
                    row["status"] = ""
            return proxies

        refusal = apply_live(LivePlan(add=(NEW_SRV3,)), self.haproxy.run, truncated)
        self.assertIn(f"added {LB}/srv3", refusal.reason)
        self.assertTrue(refusal.touched)

    def test_added_row_cut_inside_its_status_is_an_error(self):
        # Колонка addr идёт после status: пустой addr — строка обрезана, статус «MAI» недочитан
        def truncated() -> list[dict]:
            proxies = self.haproxy.read()
            for row in proxies[0]["servers"]:
                if row["name"] == "srv3":
                    row["status"], row["addr"] = "MAI", None
            return proxies

        refusal = apply_live(LivePlan(add=(NEW_SRV3,)), self.haproxy.run, truncated)
        self.assertIn(f"added {LB}/srv3", refusal.reason)
        self.assertTrue(refusal.touched)

    def test_added_row_missing_from_show_stat_is_an_error(self):
        row = NewRow(LB, "srv3", ServerLine("10.0.0.3:443", (), ()))
        self.haproxy.answers[f"add server {LB}/srv3 10.0.0.3:443"] = REGISTERED_REPLY
        self.haproxy.answers[f"set server {LB}/srv3 state ready"] = ""
        refusal = apply_live(LivePlan(add=(row,)), self.haproxy.run, self.haproxy.read)
        self.assertIn(f"{LB}/srv3", refusal.reason)
        self.assertIn("missing", refusal.reason)
        self.assertTrue(refusal.touched)

    def test_address_that_did_not_change_is_an_error(self):
        self.haproxy.answers[f"set server {LB}/srv2 addr 10.0.0.9 port 8443"] = PERMISSION_DENIED
        refusal = apply_live(LivePlan(readdress=(Readdress(LB, "srv2", "10.0.0.9", 8443),)),
                            self.haproxy.run, self.haproxy.read)
        self.assertIn(f"{LB}/srv2", refusal.reason)
        self.assertIn("10.0.0.2:443", refusal.reason)
        self.assertTrue(refusal.touched)

    def test_removed_row_still_in_work_is_an_error(self):
        self.haproxy.answers[f"set server {LB}/srv1 state maint"] = ""
        refusal = apply_live(LivePlan(remove=((LB, "srv1"),)), self.haproxy.run, self.haproxy.read)
        self.assertIn(f"removed {LB}/srv1 is still UP", refusal.reason)
        self.assertTrue(refusal.touched)

    def test_removed_row_deleted_before_the_check_is_fine(self):
        # Строку в maint, которой нет в конфиге на диске, круг удаления может убрать ещё до сверки
        self.haproxy.answers[f"set server {LB}/srv1 state maint"] = ""
        del self.haproxy.rows[(LB, "srv1")]
        self.assertIsNone(apply_live(LivePlan(remove=((LB, "srv1"),)), self.haproxy.run, self.haproxy.read))

    def test_socket_failure_is_an_error(self):
        self.haproxy.socket_down = True
        plan = LivePlan(add=(NEW_SRV3,), readdress=(Readdress(LB, "srv2", "10.0.0.9", 8443),))
        refusal = apply_live(plan, self.haproxy.run, self.haproxy.read)
        self.assertIn(f"set server {LB}/srv2 addr 10.0.0.9 port 8443", refusal.reason)
        self.assertIn("Connection refused", refusal.reason)
        self.assertEqual(len(self.haproxy.commands), 1)
        self.assertTrue(refusal.touched)

    def test_unreadable_show_stat_is_an_error(self):
        def unreadable() -> list[dict]:
            raise OSError("HAProxy did not answer 'show stat'")

        refusal = apply_live(LivePlan(remove=((LB, "srv1"),)), self.haproxy.run, unreadable)
        self.assertIn("show stat", refusal.reason)
        self.assertIn("did not answer", refusal.reason)
        self.assertTrue(refusal.touched)

    def test_empty_plan_touches_nothing(self):
        self.assertIsNone(apply_live(LivePlan(), self.haproxy.run, self.haproxy.read))
        self.assertEqual((self.haproxy.commands, self.haproxy.reads), ([], 0))


if __name__ == "__main__":
    unittest.main()
