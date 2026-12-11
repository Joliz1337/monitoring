"""Тесты сервиса и API запрета назначений (services/dest_ban, routers/ipset).

Запуск из node:  python -m unittest tests.test_dest_ban -v

Исполнитель подменён записывающим вызовы: сервис отвечает за порядок действий и за то,
кто из присланных адресов вообще попадает в список.
"""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from app.capabilities import Domain, domain_for_path  # noqa: E402
from app.routers import ipset as ipset_router  # noqa: E402
from app.routers.ipset import DestBanRequest, UnbanRequest  # noqa: E402
from app.services import ipset_manager as im  # noqa: E402
from app.services.dest_ban import DestBan, DestBanReport, EnforcerStatus  # noqa: E402
from app.services.dest_ban_state import DestBanState  # noqa: E402

CLIENT = "8.8.4.4"
OTHER = "1.1.1.1"
RELAY = "9.9.9.9"
FORBIDDEN = ["10.0.0.1"]
STATUS = EnforcerStatus("fake", True, None, 1)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeEnforcer:
    name = "fake"

    def __init__(self):
        self.calls: list[tuple] = []
        self.rebuilt = False
        self.closed = 0

    def destinations_changed(self) -> bool:
        self.calls.append(("destinations",))
        return self.rebuilt

    def clients_changed(self, active: frozenset[str]) -> None:
        self.calls.append(("clients", set(active)))

    def close_connections(self, clients) -> int:
        self.calls.append(("close", set(clients)))
        return self.closed

    def retry(self, active: frozenset[str]) -> None:
        self.calls.append(("retry", set(active)))

    def status(self) -> EnforcerStatus:
        return STATUS


class ServiceFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_path = Path(tmp.name) / "torrent_dest_ban.json"
        self.clock = Clock()
        self.allow: set[str] = set()
        self.enforcer = FakeEnforcer()
        self.state = DestBanState(self.state_path, self.clock)
        self.service = self.make_service()

    def make_service(self) -> DestBan:
        return DestBan(
            self.state, [self.enforcer],
            prepare_ips=im.IpsetManager().prepare_block_ips,
            allowlisted=lambda ips: self.allow & set(ips),
        )


class BanTests(ServiceFixture):
    def test_client_list_is_written_before_the_config_is_rebuilt(self):
        # Reload читает список из файла: клиент, записанный после reload, остался бы вне списка
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.assertEqual(self.enforcer.calls, [("clients", {CLIENT}), ("destinations",), ("close", {CLIENT})])

    def test_new_client_is_listed_before_its_connections_are_closed(self):
        self.service.ban([], FORBIDDEN, 1)
        self.enforcer.calls.clear()
        self.enforcer.closed = 3
        report = self.service.ban([CLIENT], FORBIDDEN, 600)
        self.assertEqual(self.enforcer.calls, [("clients", {CLIENT}), ("close", {CLIENT})])
        self.assertEqual(report, DestBanReport(
            added=1, skipped_allowlisted=0, invalid=(), total_clients=1, destinations=1,
            closed_connections=3, enforcers=(STATUS,),
        ))

    def test_sync_without_changes_does_nothing(self):
        self.service.ban([], FORBIDDEN, 1)
        self.enforcer.calls.clear()
        self.service.ban([], FORBIDDEN, 1)
        self.assertEqual(self.enforcer.calls, [])

    def test_repeated_catch_extends_and_does_not_close_again(self):
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.clock.now += 500
        report = self.service.ban([CLIENT], FORBIDDEN, 600)
        self.assertEqual(self.enforcer.calls, [])
        self.assertEqual((report.added, report.closed_connections), (1, 0))
        self.clock.now += 500
        self.assertEqual(self.state.active_clients(), frozenset({CLIENT}))

    def test_changed_config_closes_every_active_client(self):
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.enforcer.rebuilt = True
        self.service.ban([OTHER], FORBIDDEN + ["10.0.0.2"], 600)
        self.assertEqual(self.enforcer.calls, [
            ("clients", {CLIENT, OTHER}), ("destinations",), ("close", {CLIENT, OTHER}),
        ])

    def test_changed_config_without_new_clients_keeps_the_list_and_closes_the_active(self):
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.enforcer.rebuilt = True
        self.service.ban([], FORBIDDEN + ["10.0.0.2"], 1)
        self.assertEqual(self.enforcer.calls, [("destinations",), ("close", {CLIENT})])

    def test_allowlisted_address_is_not_steered(self):
        self.allow = {RELAY}
        report = self.service.ban([CLIENT, RELAY], FORBIDDEN, 600)
        self.assertEqual((report.added, report.skipped_allowlisted, report.total_clients), (1, 1, 1))
        self.assertEqual(self.state.active_clients(), frozenset({CLIENT}))

    def test_unreadable_allowlist_adds_nobody(self):
        # Белый список не прочитался: вышестоящий релей нечем отличить от клиента
        self.service = DestBan(
            self.state, [self.enforcer],
            prepare_ips=im.IpsetManager().prepare_block_ips, allowlisted=lambda ips: None,
        )
        with self.assertLogs("app.services.dest_ban", level="ERROR"):
            report = self.service.ban([CLIENT], FORBIDDEN, 600)
        self.assertEqual((report.added, report.total_clients, report.destinations), (0, 0, 1))
        self.assertEqual(self.enforcer.calls, [("destinations",)])

    def test_private_and_invalid_addresses_are_dropped(self):
        report = self.service.ban(["10.1.1.1", "nonsense", CLIENT], FORBIDDEN, 600)
        self.assertEqual((report.added, report.invalid), (1, ("nonsense",)))
        self.assertEqual(self.state.active_clients(), frozenset({CLIENT}))

    def test_report_without_changes(self):
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.assertEqual(self.service.report(), DestBanReport(
            added=0, skipped_allowlisted=0, invalid=(), total_clients=1, destinations=1,
            closed_connections=0, enforcers=(STATUS,),
        ))
        self.assertEqual(self.enforcer.calls, [])


class ReleaseTests(ServiceFixture):
    def test_released_client_leaves_the_list_and_the_rest_stay(self):
        self.service.ban([CLIENT, OTHER], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.assertEqual(self.service.release({CLIENT}), 1)
        self.assertEqual(self.enforcer.calls, [("clients", {OTHER})])
        self.assertEqual(self.state.active_clients(), frozenset({OTHER}))

    def test_release_of_an_unlisted_address_touches_nothing(self):
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.assertEqual(self.service.release({OTHER}), 0)
        self.assertEqual(self.enforcer.calls, [])


class RoundTests(ServiceFixture):
    def test_tick_drops_expired_clients_and_updates_the_list(self):
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.service.ban([OTHER], FORBIDDEN, 3600)
        self.enforcer.calls.clear()
        self.clock.now += 601
        self.service.tick()
        self.assertEqual(self.enforcer.calls, [("clients", {OTHER}), ("destinations",), ("retry", {OTHER})])

    def test_tick_without_changes_checks_the_insert_and_retries(self):
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.service.tick()
        self.assertEqual(self.enforcer.calls, [("destinations",), ("retry", {CLIENT})])

    def test_tick_that_restored_the_insert_closes_active_clients(self):
        # Вставку вернул круг (обновили HAProxy, конфиг переписала раскатка): клиенты могли сидеть на запрещённых
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.enforcer.rebuilt = True
        self.service.tick()
        self.assertEqual(self.enforcer.calls, [("destinations",), ("close", {CLIENT}), ("retry", {CLIENT})])

    def test_sync_brings_enforcers_to_the_saved_state(self):
        self.service.ban([CLIENT], FORBIDDEN, 600)
        self.enforcer.calls.clear()
        self.state = DestBanState(self.state_path, self.clock)
        self.make_service().sync()
        self.assertEqual(self.enforcer.calls, [("clients", {CLIENT}), ("destinations",)])

    def test_start_syncs_first_and_stop_ends_the_round(self):
        async def scenario() -> None:
            await self.service.start()
            await asyncio.sleep(0.05)
            await self.service.stop()

        asyncio.run(scenario())
        self.assertEqual(self.enforcer.calls, [("clients", set()), ("destinations",)])

    def test_failed_round_does_not_stop_the_loop(self):
        def broken(active: frozenset[str]) -> None:
            raise RuntimeError("boom")

        self.enforcer.clients_changed = broken

        async def scenario() -> bool:
            await self.service.start()
            await asyncio.sleep(0.05)
            alive = not self.service._task.done()
            await self.service.stop()
            return alive

        with self.assertLogs("app.services.dest_ban", level="ERROR"):
            self.assertTrue(asyncio.run(scenario()))


class AllowlistedTests(unittest.TestCase):
    LISTING = "Name: allowlist\nType: hash:net\nMembers:\n9.9.9.9\n45.0.0.0/8\n"

    def manager(self, listing: tuple[bool, str, str]) -> im.IpsetManager:
        manager = im.IpsetManager()
        self.listing = listing
        manager._run_cmd = lambda cmd, timeout=30: self.listing
        return manager

    def test_addresses_and_ranges_inside_the_allowlist(self):
        manager = self.manager((True, self.LISTING, ""))
        asked = {"9.9.9.9", "45.1.2.3", "45.1.0.0/16", "45.0.0.0/8", "8.8.4.4", "44.0.0.0/7", "9.9.9.8/31"}
        self.assertEqual(manager.allowlisted(asked), {"9.9.9.9", "45.1.2.3", "45.1.0.0/16", "45.0.0.0/8"})

    def test_whole_internet_in_the_allowlist_covers_everyone(self):
        manager = self.manager((True, "Members:\n0.0.0.0/0\n", ""))
        self.assertEqual(manager.allowlisted({"8.8.4.4", "1.0.0.0/8"}), {"8.8.4.4", "1.0.0.0/8"})

    def test_empty_allowlist_covers_nobody(self):
        manager = self.manager((True, "Name: allowlist\nMembers:\n", ""))
        self.assertEqual(manager.allowlisted({"9.9.9.9"}), set())

    def test_thousands_of_entries_are_not_walked_for_every_address(self):
        # 2000 нод дают белый список в тысячи записей: перебор «адрес × запись» с разбором занимал секунды
        entries = "\n".join(f"10.{n // 250}.{n % 250}.1" for n in range(6000))
        manager = self.manager((True, f"Members:\n{entries}\n", ""))
        caught = {f"8.8.{n // 250}.{n % 250}" for n in range(500)} | {"10.3.7.1"}
        parsed: list[str] = []
        real = im.ipaddress.ip_network

        def counting(value, strict=True):
            parsed.append(value)
            return real(value, strict=strict)

        with mock.patch.object(im.ipaddress, "ip_network", counting):
            self.assertEqual(manager.allowlisted(caught), {"10.3.7.1"})
        self.assertLessEqual(len(parsed), 6000 + len(caught))

    def test_unreadable_allowlist_is_unknown(self):
        manager = self.manager((False, "", "Kernel error"))
        with self.assertLogs("app.services.ipset_manager", level="ERROR"):
            self.assertIsNone(manager.allowlisted({"9.9.9.9"}))

    def test_unreadable_allowlist_falls_back_to_the_last_one_read(self):
        manager = self.manager((True, self.LISTING, ""))
        manager.allowlisted({"9.9.9.9"})
        self.listing = (False, "", "Kernel error")
        with self.assertLogs("app.services.ipset_manager", level="ERROR"):
            self.assertEqual(manager.allowlisted({"9.9.9.9", "8.8.4.4"}), {"9.9.9.9"})


class RequestModelTests(unittest.TestCase):
    def test_sync_without_ips_is_accepted(self):
        self.assertEqual(DestBanRequest(destinations=["10.0.0.1"], timeout=1).ips, [])

    def test_empty_destinations_switch_the_ban_off(self):
        self.assertEqual(DestBanRequest(destinations=[], timeout=1).destinations, [])

    def test_destinations_are_normalized_and_deduplicated(self):
        request = DestBanRequest(destinations=[" 2001:0DB8::1 ", "Node.Example.com", "node.example.COM."], timeout=1)
        self.assertEqual(request.destinations, ["2001:db8::1", "node.example.com"])

    def test_unusual_but_real_host_names_do_not_fail_the_whole_list(self):
        # Имя сервера панель берёт из его URL как есть; отказ из-за одного имени снял бы запрет со всех релеев
        names = ["node_1.example.com", "-edge.example.com", "xn--e1afmkfd.xn--p1ai"]
        self.assertEqual(DestBanRequest(destinations=names, timeout=1).destinations, names)

    def test_bad_destination_is_rejected(self):
        for bad in ("", "has space", "semi;colon", "tab\there", "a" * 254, "$(reboot)", "10.0.0.1:443", "пример.рф"):
            with self.subTest(destination=bad), self.assertRaises(ValidationError):
                DestBanRequest(destinations=[bad], timeout=1)

    def test_more_than_20000_destinations_are_rejected(self):
        DestBanRequest(destinations=[f"h{n}.example" for n in range(20000)], timeout=1)
        with self.assertRaises(ValidationError):
            DestBanRequest(destinations=[f"h{n}.example" for n in range(20001)], timeout=1)

    def test_timeout_limits(self):
        for bad in (0, 2592001):
            with self.subTest(timeout=bad), self.assertRaises(ValidationError):
                DestBanRequest(destinations=[], timeout=bad)


class RouteTests(unittest.TestCase):
    REPORT = DestBanReport(
        added=2, skipped_allowlisted=1, invalid=tuple(f"bad{n}" for n in range(12)), total_clients=5,
        destinations=3, closed_connections=4,
        enforcers=(EnforcerStatus("haproxy", False, "HAProxy 2.6 is older than 2.8", 0),),
    )
    ENFORCERS = [{"name": "haproxy", "active": False, "reason": "HAProxy 2.6 is older than 2.8", "rules": 0}]

    def setUp(self):
        self.service = mock.Mock()
        self.service.ban.return_value = self.REPORT
        self.service.report.return_value = self.REPORT
        patcher = mock.patch.object(ipset_router, "get_dest_ban", lambda: self.service)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_post_passes_the_request_and_returns_the_report(self):
        request = DestBanRequest(ips=[CLIENT], destinations=["10.0.0.1"], timeout=1800)
        self.assertEqual(ipset_router.dest_ban(request), {
            "success": True, "added": 2, "skipped_allowlisted": 1,
            "invalid": [f"bad{n}" for n in range(10)],
            "total_clients": 5, "destinations": 3, "closed_connections": 4, "enforcers": self.ENFORCERS,
        })
        self.service.ban.assert_called_once_with([CLIENT], ["10.0.0.1"], 1800)

    def test_get_returns_the_state(self):
        self.assertEqual(ipset_router.dest_ban_state(), {
            "total_clients": 5, "destinations": 3, "enforcers": self.ENFORCERS,
        })

    def test_route_belongs_to_the_ipset_capability(self):
        self.assertIs(domain_for_path("/api/ipset/dest-ban"), Domain.IPSET)
        self.assertIs(domain_for_path("/api/ipset/unban"), Domain.IPSET)


class UnbanRouteTests(unittest.TestCase):
    def setUp(self):
        self.manager = mock.Mock()
        self.manager.prepare_block_ips.return_value = ({CLIENT}, ["nonsense"], 0)
        self.manager.lift_temp_bans.return_value = (True, "Lifted bans of 1 address(es)")
        self.service = mock.Mock()
        self.service.release.return_value = 1
        for name, fake in (("get_ipset_manager", self.manager), ("get_dest_ban", self.service)):
            patcher = mock.patch.object(ipset_router, name, lambda fake=fake: fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_unban_lifts_the_ipset_bans_and_releases_the_destination_ban(self):
        request = UnbanRequest(ips=[CLIENT, "nonsense"])
        self.assertEqual(ipset_router.unban(request), {
            "success": True, "message": "Lifted bans of 1 address(es)",
            "invalid": ["nonsense"], "dest_ban_released": 1,
        })
        self.manager.lift_temp_bans.assert_called_once_with({CLIENT})
        self.service.release.assert_called_once_with({CLIENT})

    def test_failed_ipset_is_an_error_for_the_panel(self):
        self.manager.lift_temp_bans.return_value = (False, "ipset restore: boom")
        with self.assertRaises(HTTPException) as raised:
            ipset_router.unban(UnbanRequest(ips=[CLIENT]))
        self.assertEqual(raised.exception.status_code, 500)

    def test_empty_request_is_rejected(self):
        with self.assertRaises(ValidationError):
            UnbanRequest(ips=[])


if __name__ == "__main__":
    unittest.main()
