import unittest

from app.services.haproxy_config_lines import (
    ServerLine,
    parse_sections,
    server_lines,
    template_member,
)

CONFIG = """# шапка
global
    stats socket /run/h.sock   # socket

defaults
    mode tcp
    default-server inter 3s
frontend tcp_lb
    bind *:443
    default_backend backend_tcp_lb
backend backend_tcp_lb
    balance leastconn
    default-server check
    server srv1 10.0.0.1:443 weight 5
    server   srv2   10.0.0.2:443
    server-template tpl 3 example.org:443 check
"""


class ParseSectionsTests(unittest.TestCase):
    def test_sections_keep_order_kind_and_name(self):
        self.assertEqual([(s.kind, s.name) for s in parse_sections(CONFIG)],
                         [("", ""), ("global", ""), ("defaults", ""), ("frontend", "tcp_lb"),
                          ("backend", "backend_tcp_lb")])

    def test_leading_section_is_always_first(self):
        self.assertEqual(parse_sections("")[0].kind, "")
        self.assertEqual(len(parse_sections("")), 1)

    def test_skeleton_has_no_comments_blank_lines_or_server_lines(self):
        sections = parse_sections(CONFIG)
        self.assertEqual(sections[0].skeleton, ())
        self.assertEqual(sections[1].skeleton, ("global", "stats socket /run/h.sock"))
        self.assertEqual(sections[-1].skeleton, ("backend backend_tcp_lb", "balance leastconn", "default-server check",
                                                 "server-template tpl 3 example.org:443 check"))

    def test_servers_are_in_config_order(self):
        self.assertEqual(list(parse_sections(CONFIG)[-1].servers), ["srv1", "srv2"])

    def test_server_line_outside_a_rule_stays_in_the_skeleton(self):
        config = "frontend f\n    server x 1.1.1.1:1\n"
        self.assertEqual(parse_sections(config)[-1].skeleton, ("frontend f", "server x 1.1.1.1:1"))
        self.assertEqual(server_lines(config), {})

    def test_sections_of_newer_haproxy_end_the_rule_above_them(self):
        # Иначе строка server под такой секцией сошла бы за сервер правила выше и ушла бы в HAProxy на лету
        for header in ("traces", "log-profile syslog", "acme le", "namespace_list"):
            with self.subTest(header):
                sections = parse_sections(f"backend b\n    server s1 10.0.0.1:443\n{header}\n    server s2 10.0.0.2:443\n")
                self.assertEqual(list(sections[1].servers), ["s1"])
                self.assertEqual(sections[2].skeleton, (header, "server s2 10.0.0.2:443"))

    def test_short_server_lines_stay_in_the_skeleton(self):
        config = "backend b\n    server s\n    server-template t 3\n"
        section = parse_sections(config)[-1]
        self.assertEqual(section.skeleton, ("backend b", "server s", "server-template t 3"))
        self.assertEqual(dict(section.servers), {})

    def test_quoted_line_is_kept_verbatim(self):
        config = 'frontend f\n    http-request set-header X  "a  #b"   # note\n'
        self.assertEqual(parse_sections(config)[-1].skeleton,
                         ("frontend f", 'http-request set-header X  "a  #b"   # note'))

    def test_quoted_server_line_is_a_server_and_stays_in_the_skeleton(self):
        config = 'backend b\n    server s 1.1.1.1:1 cookie "a  b"\n    server t 1.1.1.2:1\n'
        section = parse_sections(config)[-1]
        self.assertEqual(section.skeleton, ("backend b", 'server s 1.1.1.1:1 cookie "a  b"'))
        self.assertEqual(list(section.servers), ["s", "t"])

    def test_comment_line_with_a_quote_is_still_a_comment(self):
        self.assertEqual(parse_sections("global\n    # it's a comment\n    maxconn 5\n")[-1].skeleton,
                         ("global", "maxconn 5"))

    def test_repeated_server_name_keeps_the_first_and_leaves_a_trace_in_the_skeleton(self):
        config = "backend b\n    server s 1.1.1.1:1\n    server s 2.2.2.2:2\n"
        section = parse_sections(config)[-1]
        self.assertEqual(list(section.servers), ["s"])
        self.assertEqual(section.servers["s"].address, "1.1.1.1:1")
        self.assertEqual(section.skeleton, ("backend b", "server s 2.2.2.2:2"))

    def test_non_breaking_space_makes_the_line_opaque(self):
        config = "frontend f\n    bind\xa0*:443\n"
        self.assertEqual(parse_sections(config)[-1].skeleton, ("frontend f", "bind\xa0*:443"))

    def test_non_ascii_trailing_comment_makes_the_line_opaque(self):
        self.assertEqual(parse_sections("global\n    maxconn 5   # лимит\n")[-1].skeleton,
                         ("global", "maxconn 5   # лимит"))

    def test_non_ascii_comment_line_is_still_a_comment(self):
        self.assertEqual(parse_sections("global\n    # только комментарий\n    maxconn 5\n")[-1].skeleton,
                         ("global", "maxconn 5"))

    def test_opaque_default_server_appears_once_in_the_skeleton(self):
        config = 'backend b\n    default-server  check "x  y"\n    server s 1.1.1.1:1\n'
        section = parse_sections(config)[-1]
        self.assertEqual(section.skeleton, ("backend b", 'default-server  check "x  y"'))

    def test_opaque_server_template_appears_once_in_the_skeleton(self):
        config = 'backend b\n    server-template t 2 h:1 cookie "a  b"\n'
        section = parse_sections(config)[-1]
        self.assertEqual(section.skeleton, ("backend b", 'server-template t 2 h:1 cookie "a  b"'))
        self.assertEqual([template.prefix for template in section.templates], ["t"])


class ServerLinesTests(unittest.TestCase):
    def test_server_lines_carry_inherited_options_in_config_order(self):
        lines = server_lines(CONFIG)
        self.assertEqual(list(lines), [("backend_tcp_lb", "srv1"), ("backend_tcp_lb", "srv2")])
        self.assertEqual(lines[("backend_tcp_lb", "srv1")],
                         ServerLine("10.0.0.1:443", ("weight", "5"), ("inter", "3s", "check")))
        self.assertEqual(lines[("backend_tcp_lb", "srv2")].options, ("inter", "3s", "check"))

    def test_options_put_inherited_before_own(self):
        self.assertEqual(server_lines(CONFIG)[("backend_tcp_lb", "srv1")].options,
                         ("inter", "3s", "check", "weight", "5"))

    def test_template_member_checks_the_range(self):
        self.assertEqual(template_member(CONFIG, "backend_tcp_lb", "tpl3"),
                         ServerLine("example.org:443", ("check",), ("inter", "3s", "check")))
        self.assertIsNone(template_member(CONFIG, "backend_tcp_lb", "tpl4"))
        self.assertIsNone(template_member(CONFIG, "backend_tcp_lb", "tpl"))

    def test_templates_belong_to_the_section_of_their_rule(self):
        sections = parse_sections(CONFIG)
        self.assertEqual([section.templates for section in sections[:-1]], [()] * (len(sections) - 1))
        rule = sections[-1]
        self.assertEqual([(template.prefix, template.count) for template in rule.templates], [("tpl", "3")])
        self.assertEqual((rule.template_of("tpl3"), rule.template_of("tpl4")), (rule.templates[0], None))

    def test_new_defaults_section_forgets_the_previous_default_server(self):
        config = "defaults\n    default-server check\ndefaults\n    mode tcp\nbackend b\n    server s 1.1.1.1:1\n"
        self.assertEqual(server_lines(config)[("b", "s")].inherited, ())

    def test_default_server_in_a_rule_applies_only_below_it(self):
        config = "backend b\n    server a 1.1.1.1:1\n    default-server rise 2\n    server c 1.1.1.2:1\n"
        lines = server_lines(config)
        self.assertEqual(lines[("b", "a")].inherited, ())
        self.assertEqual(lines[("b", "c")].inherited, ("rise", "2"))


if __name__ == "__main__":
    unittest.main()
