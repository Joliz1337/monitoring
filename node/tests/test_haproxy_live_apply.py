import unittest
from typing import Optional

from app.services.haproxy_config_lines import ServerLine
from app.services.haproxy_live_apply import LivePlan, NewRow, Readdress, plan_live_change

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


def edited(old: str, new: str) -> Optional[LivePlan]:
    return plan_live_change(BASE, BASE.replace(old, new))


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

    def test_every_part_of_the_plan_follows_the_order_of_the_config(self):
        old = (HEAD + "backend first_rule\n    balance leastconn\n    server a 10.0.0.1:443\n    server b 10.0.0.2:443\n"
               "backend second\n    balance leastconn\n    server c 10.1.0.1:443\n    server d 10.1.0.2:443\n")
        new = (old.replace("    server b 10.0.0.2:443\n", "").replace("server a 10.0.0.1:443", "server a 10.0.0.9:443")
               .replace("    server c 10.1.0.1:443\n    server d 10.1.0.2:443\n", "    server d 10.1.0.8:443\n"))
        plan = plan_live_change(old, new)
        self.assertEqual(plan.remove, (("first_rule", "b"), ("second", "c")))
        self.assertEqual([(r.backend, r.name) for r in plan.readdress], [("first_rule", "a"), ("second", "d")])


if __name__ == "__main__":
    unittest.main()
