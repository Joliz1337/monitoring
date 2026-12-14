"""Тесты запасных адресов связи (app/services/node_link.py).

Голый unittest, без PostgreSQL. Там, где важен настоящий TLS, нода — живой
HTTPS-сервер на 127.0.0.2 с сертификатом из той же PKI, что выпускает панель,
а её основной адрес 127.0.0.1 молчит.

Основной адрес сервера перестал отвечать — панель переходит на запасной и держит
через него всю связь. Цена ошибки несимметрична: адрес мог переехать к другому
серверу парка, сертификат у нод общий, и панель раскатала бы настройки не туда.

Запуск из panel/backend:  python -m unittest discover -s tests -p "test_*.py"
"""

import asyncio
import gzip
import json
import os
import socket
import ssl
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from aiohttp import web
from pydantic import ValidationError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models import Server  # noqa: E402
from app.routers.servers import ServerUpdate  # noqa: E402
from app.services import http_client, network_transactions, node_link, server_alerter  # noqa: E402
from app.services.latest_metrics import get_latest_metrics  # noqa: E402
from app.services.metrics_collector import MetricsCollector  # noqa: E402
from app.services.node_link import (  # noqa: E402
    ANSWER_TIME_KEY,
    ANSWER_URL_KEY,
    CANDIDATES_PER_ROUND,
    FOREIGN_MACHINE_ERROR,
    PRIMARY_CHECK_SECONDS,
    RETRY_BASE_SECONDS,
    SEARCH_CONCURRENCY,
    LinkAddress,
    NodeAnswer,
    NodeLinks,
    clean_link_addresses,
    link_candidates,
    machine_macs,
    own_answer,
    parse_link_addresses,
    same_machine,
)
from app.services.pki import PKIKeygenData, generate_ca, generate_client_cert, generate_node_cert  # noqa: E402
from app.services.server_alerter import (  # noqa: E402
    RESERVE_LINK_ALERT,
    RESERVE_LINK_OVER_ALERT,
    ServerAlertState,
    ServerAlerter,
)
from app.services.ssh_target import LevelAccess, SshAccessRules, resolve_ssh_target  # noqa: E402

PRIMARY = "5.9.0.10"
EXTRA = "5.9.0.11"
NAT_LOCAL = "192.168.0.106"
NAT_PUBLIC = "89.232.163.73"
URL = f"https://{PRIMARY}:9100"
MAC = "52:54:00:aa:bb:01"
OTHER_MAC = "52:54:00:cc:dd:02"
WALL_NOW = 1_800_000_000.0
TEN_DAYS = 10 * 86400
# Потолок ожидания фоновых поисков: исправный код укладывается в миллисекунды,
# запас — на медленный раннер CI
SEARCH_START_SECONDS = 10.0


def interface(name: str, mac: str | None, *addresses: dict, virtual: bool = False) -> dict:
    return {"name": name, "mac": mac, "is_virtual": virtual, "addresses": list(addresses)}


def ipv4(address: str, public_address: str | None = None) -> dict:
    return {"type": "ipv4", "address": address, "public_address": public_address}


def answer_of(
    mac: str | None = MAC, boot_id: str = "boot-1", addresses: tuple[dict, ...] | None = None,
    uptime: float = TEN_DAYS, hostname: str = "node-1", url: str = URL,
) -> dict:
    """Ответ ноды, каким его хранит панель: с пометками сборщика о URL и моменте ответа."""
    if addresses is None:
        addresses = (ipv4(PRIMARY), ipv4(EXTRA), ipv4(NAT_LOCAL, NAT_PUBLIC))
    return {
        ANSWER_URL_KEY: url,
        ANSWER_TIME_KEY: WALL_NOW - 10,
        "system": {"boot_id": boot_id, "uptime_seconds": uptime, "hostname": hostname},
        "network": {"interfaces": [
            interface("lo", "00:00:00:00:00:00", ipv4("127.0.0.1")),
            interface("eth0", mac, *addresses),
            interface("docker0", "02:42:11:22:33:44", ipv4("172.17.0.1"), virtual=True),
        ]},
    }


def another_machine() -> dict:
    return answer_of(mac=OTHER_MAC, boot_id="boot-2")


def node(server_id: int = 1, **fields) -> SimpleNamespace:
    return SimpleNamespace(**{
        "id": server_id, "name": f"node-{server_id}", "url": URL, "pki_enabled": True,
        "dedicated_cert": False, "proxy_url": None, "api_key": None, "reserve_link_addresses": None,
        **fields,
    })


def reserve_url(address: str) -> str:
    return f"https://{address}:9100"


SILENT = NodeAnswer(error={"message": "Connection timeout", "code": 504}, unreachable=True)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class ScriptedNode:
    """Нода, чей ответ зависит от адреса, по которому её спросили."""

    def __init__(self, links: NodeLinks, server: SimpleNamespace) -> None:
        self.links = links
        self.server = server
        self.answers: dict[str, NodeAnswer] = {}
        self.asked: list[str] = []
        # Запросы ровно по названному адресу: поиск запасных и проверка основного
        self.exact: list[str] = []

    def answers_at(self, address: str, answer: dict | None = None) -> None:
        self.answers[reserve_url(address)] = NodeAnswer(metrics=answer or answer_of())

    def silent_at(self, address: str) -> None:
        self.answers.pop(reserve_url(address), None)

    async def ask(self, base_url: str | None) -> NodeAnswer:
        url = base_url or self.links.base_url(self.server)
        self.asked.append(url)
        if base_url is not None:
            self.exact.append(base_url)
        return self.answers.get(url, SILENT)

    async def poll(self, *, known: dict | None = None, failed_polls: int = 1) -> NodeAnswer:
        """Опрос и всё, что он запустил в фоне: поиск запасного адреса, проверка основного."""
        answer = await self.links.poll(
            self.server, known=answer_of() if known is None else known, failed_polls=failed_polls, ask=self.ask,
        )
        await self.links.wait_idle()
        return answer


class ManualAddressesTest(unittest.TestCase):
    def test_addresses_are_taken_with_any_separator_and_stored_one_way(self):
        typed = " 5.9.0.11,5.9.0.12:19100\n5.9.0.13 ; 5.9.0.11 "
        self.assertEqual(clean_link_addresses(typed), "5.9.0.11, 5.9.0.12:19100, 5.9.0.13")

    def test_empty_input_clears_the_list(self):
        for typed in (None, "", "  ,\n "):
            self.assertIsNone(clean_link_addresses(typed))

    def test_what_is_not_a_reachable_ipv4_is_refused(self):
        for typed in (
            "node.example.com", "5.9.0.300", "5.9.0.11:0", "5.9.0.11:70000", "5.9.0.11:ssh",
            "127.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0", "2a01:4f8::1",
        ):
            with self.subTest(typed=typed), self.assertRaises(ValueError):
                clean_link_addresses(typed)

    def test_private_address_is_allowed(self):
        # Панель и нода бывают в одной приватной сети
        self.assertEqual(clean_link_addresses("10.0.0.5"), "10.0.0.5")

    def test_list_longer_than_the_cap_is_refused(self):
        typed = ", ".join(f"5.9.0.{host}" for host in range(1, node_link.MAX_LINK_ADDRESSES + 2))
        with self.assertRaises(ValueError):
            clean_link_addresses(typed)

    def test_saved_line_is_read_back(self):
        self.assertEqual(
            parse_link_addresses("5.9.0.11, 5.9.0.12:19100"),
            [LinkAddress("5.9.0.11"), LinkAddress("5.9.0.12", 19100)],
        )

    def test_garbage_that_got_into_the_database_is_skipped(self):
        with self.assertLogs(node_link.logger, "WARNING"):
            self.assertEqual(parse_link_addresses("5.9.0.11, garbage"), [LinkAddress("5.9.0.11")])

    def test_server_form_stores_the_cleaned_line_and_refuses_a_bad_one(self):
        saved = ServerUpdate(reserve_link_addresses="5.9.0.11 5.9.0.12").reserve_link_addresses
        self.assertEqual(saved, "5.9.0.11, 5.9.0.12")
        self.assertIsNone(ServerUpdate(reserve_link_addresses="").reserve_link_addresses)
        with self.assertRaises(ValidationError):
            ServerUpdate(reserve_link_addresses="not-an-address")


class CandidatesTest(unittest.TestCase):
    def test_node_names_its_public_addresses_and_those_behind_nat(self):
        self.assertEqual(
            link_candidates(node(), answer_of(), PRIMARY),
            [LinkAddress(EXTRA), LinkAddress(NAT_PUBLIC)],
        )

    def test_typed_addresses_go_first_and_are_not_repeated(self):
        server = node(reserve_link_addresses=f"203.0.113.7:19100, {NAT_PUBLIC}")
        self.assertEqual(
            link_candidates(server, answer_of(), PRIMARY),
            [LinkAddress("203.0.113.7", 19100), LinkAddress(NAT_PUBLIC), LinkAddress(EXTRA)],
        )

    def test_address_from_the_url_is_not_its_own_reserve(self):
        server = node(reserve_link_addresses=f"{PRIMARY}, {PRIMARY}:9100")
        self.assertEqual(link_candidates(server, None, PRIMARY), [])

    def test_same_address_on_another_port_is_a_reserve(self):
        # Проброс порта через NAT: адрес тот же, вход другой
        server = node(reserve_link_addresses=f"{PRIMARY}:19100")
        self.assertEqual(link_candidates(server, None, PRIMARY), [LinkAddress(PRIMARY, 19100)])

    def test_node_on_a_dedicated_cert_is_not_believed(self):
        server = node(dedicated_cert=True, reserve_link_addresses="203.0.113.7")
        self.assertEqual(link_candidates(server, answer_of(), PRIMARY), [LinkAddress("203.0.113.7")])

    def test_node_that_never_answered_has_only_typed_addresses(self):
        self.assertEqual(link_candidates(node(), None, PRIMARY), [])

    def test_answer_taken_under_another_url_is_not_the_answer_of_this_server(self):
        # URL сменили: за новым адресом может стоять другая машина
        moved = node(url="https://203.0.113.50:9100")
        self.assertIsNone(own_answer(moved, answer_of()))
        self.assertIsNotNone(own_answer(node(), answer_of()))

    def test_answer_saved_before_the_url_was_noted_is_not_trusted(self):
        saved_by_old_panel = {key: value for key, value in answer_of().items() if key != ANSWER_URL_KEY}
        self.assertIsNone(own_answer(node(), saved_by_old_panel))


class SameMachineTest(unittest.TestCase):
    def same(self, known: dict | None, answer: dict) -> bool:
        return same_machine(known, answer, WALL_NOW)

    def test_only_physical_cards_identify_the_machine(self):
        self.assertEqual(machine_macs(answer_of()), frozenset({MAC}))

    def test_mac_every_lxc_host_gives_its_bridge_does_not_identify_a_machine(self):
        self.assertEqual(machine_macs(answer_of(mac="00:16:3E:00:00:00")), frozenset())

    def test_machine_answering_again_within_one_boot_is_recognised(self):
        self.assertTrue(self.same(answer_of(), answer_of(mac=MAC.upper())))

    def test_rebooted_machine_is_recognised_by_its_card(self):
        self.assertTrue(self.same(answer_of(boot_id="before"), answer_of(boot_id="after", uptime=40)))

    def test_another_machine_is_not_taken_for_this_one_by_a_docker_bridge(self):
        # MAC моста Docker в обоих ответах один и тот же
        self.assertFalse(self.same(answer_of(), another_machine()))

    def test_long_running_machine_with_the_same_mac_is_not_the_rebooted_server(self):
        # MAC совпадает у разных машин (GCP выводит его из внутреннего адреса): чужая
        # работала и до последнего ответа сервера, а значит, это не его перезагрузка
        self.assertFalse(self.same(answer_of(boot_id="boot-1"), answer_of(boot_id="boot-2", uptime=TEN_DAYS)))

    def test_same_boot_on_other_cards_is_another_machine(self):
        # boot_id общий у контейнеров одного хоста
        self.assertFalse(self.same(answer_of(), answer_of(mac=OTHER_MAC)))

    def test_machine_without_mac_is_recognised_by_boot_and_hostname(self):
        venet = answer_of(mac=None)
        self.assertTrue(self.same(venet, answer_of(mac=None)))
        self.assertFalse(self.same(venet, answer_of(mac=None, hostname="node-2")))
        self.assertFalse(self.same(venet, answer_of(mac=None, boot_id="boot-2")))

    def test_machine_nothing_is_known_about_cannot_be_recognised(self):
        self.assertFalse(self.same(None, answer_of()))
        self.assertFalse(self.same({}, answer_of()))

    def test_answers_without_any_identity_do_not_match(self):
        bare = {"system": {}, "network": {"interfaces": []}}
        self.assertFalse(self.same(bare, bare))

    def test_reboot_cannot_be_judged_without_uptime_or_the_moment_of_the_last_answer(self):
        rebooted = answer_of(boot_id="after", uptime=40)
        without_uptime = {**rebooted, "system": {"boot_id": "after"}}
        without_moment = {key: value for key, value in answer_of().items() if key != ANSWER_TIME_KEY}
        self.assertFalse(self.same(answer_of(), without_uptime))
        self.assertFalse(self.same(without_moment, rebooted))

    def test_malformed_answer_is_not_a_match(self):
        for garbage in ({"network": None}, {"network": {"interfaces": [None, 5, {"mac": 7}]}}, {"system": "x"}):
            with self.subTest(garbage=garbage):
                self.assertFalse(self.same(answer_of(), garbage))


class LinkCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.links = NodeLinks(self.clock, wall_clock=lambda: WALL_NOW)
        self.links.set_enabled(True)
        self.server = node()
        self.node = ScriptedNode(self.links, self.server)

    async def asyncTearDown(self) -> None:
        await self.links.stop()

    async def open_link(self, address: str = EXTRA) -> None:
        self.node.answers_at(address)
        await self.node.poll()
        self.assertEqual(self.links.state_of(self.server.id).address, address)
        self.node.asked.clear()
        self.node.exact.clear()

    async def return_to_primary(self) -> None:
        self.node.answers_at(PRIMARY)
        for _ in range(node_link.PRIMARY_CHECKS_TO_RETURN):
            self.clock.now += PRIMARY_CHECK_SECONDS + 1
            await self.node.poll()
        self.assertIsNone(self.links.state_of(self.server.id))


class SwitchToReserveTest(LinkCase):
    async def test_silent_primary_is_replaced_by_the_reserve_that_answers(self):
        self.node.answers_at(NAT_PUBLIC)

        lost = await self.node.poll()
        found = await self.node.poll(failed_polls=2)

        self.assertTrue(lost.unreachable)
        self.assertIsNotNone(found.metrics)
        self.assertIsNone(found.error)
        self.assertEqual(self.links.state_of(1).address, NAT_PUBLIC)
        self.assertEqual(self.links.base_url(self.server), reserve_url(NAT_PUBLIC))

    async def test_search_does_not_hold_the_poll(self):
        # Раунд идёт секунды: внутри опроса он занял бы его слот и не уложился бы в срок
        release = asyncio.Event()

        async def slow_reserves(base_url: str | None) -> NodeAnswer:
            if base_url is not None:
                await release.wait()
                return NodeAnswer(metrics=answer_of())
            return SILENT

        answer = await asyncio.wait_for(
            self.links.poll(self.server, known=answer_of(), failed_polls=1, ask=slow_reserves), timeout=1,
        )

        self.assertTrue(answer.unreachable)
        self.assertIsNone(self.links.state_of(1))
        release.set()
        await self.links.wait_idle()
        self.assertIsNotNone(self.links.state_of(1))

    async def test_one_lost_poll_does_not_move_the_link(self):
        self.node.answers_at(EXTRA)

        answer = await self.node.poll(failed_polls=0)

        self.assertTrue(answer.unreachable)
        self.assertEqual(self.node.asked, [URL])
        self.assertIsNone(self.links.state_of(1))

    async def test_answering_primary_is_never_bypassed(self):
        self.node.answers_at(PRIMARY)
        self.node.answers_at(EXTRA)

        await self.node.poll(failed_polls=5)

        self.assertEqual(self.node.asked, [URL])
        self.assertIsNone(self.links.state_of(1))

    async def test_refusal_of_the_node_itself_is_not_a_reason_to_switch(self):
        self.node.answers[URL] = NodeAnswer(error={"message": "Authentication failed", "code": 403})
        self.node.answers_at(EXTRA)

        answer = await self.node.poll()

        self.assertEqual(answer.error["code"], 403)
        self.assertEqual(self.node.asked, [URL])

    async def test_switched_off_feature_asks_only_the_primary(self):
        self.links.set_enabled(False)
        self.node.answers_at(EXTRA)

        answer = await self.node.poll(failed_polls=5)

        self.assertTrue(answer.unreachable)
        self.assertEqual(self.node.asked, [URL])

    async def test_legacy_node_never_gets_a_reserve(self):
        # Её сертификат не проверяется: ключ API ушёл бы тому, кому достался адрес
        self.server.pki_enabled = False
        self.node.answers_at(EXTRA)

        await self.node.poll(failed_polls=5)

        self.assertEqual(self.node.asked, [URL])

    async def test_node_that_never_answered_has_no_reserve(self):
        self.server.reserve_link_addresses = EXTRA
        self.node.answers_at(EXTRA)

        answer = await self.links.poll(self.server, known=None, failed_polls=5, ask=self.node.ask)
        await self.links.wait_idle()

        self.assertTrue(answer.unreachable)
        self.assertEqual(self.node.asked, [URL])

    async def test_server_moved_to_another_url_is_not_looked_for_at_its_old_addresses(self):
        # Сервер перевели на новую машину, она ещё не отвечает. Прежняя жива и
        # узнала бы себя по своим же приметам — связь ушла бы на неё
        self.server.url = "https://203.0.113.50:9100"
        self.node.answers_at(PRIMARY)
        self.node.answers_at(EXTRA)

        answer = await self.node.poll(known=answer_of(url=URL), failed_polls=5)

        self.assertTrue(answer.unreachable)
        self.assertEqual(self.node.asked, ["https://203.0.113.50:9100"])
        self.assertIsNone(self.links.state_of(1))

    async def test_domain_that_does_not_resolve_is_bypassed_by_the_addresses_of_the_node(self):
        self.server.url = "https://node.example.com:9100"
        self.node.answers_at(EXTRA)

        async def resolver_hangs(host: str) -> str | None:
            await asyncio.sleep(3600)

        with mock.patch.object(node_link, "host_to_ip", resolver_hangs), \
                mock.patch.object(node_link, "PRIMARY_RESOLVE_SECONDS", 0.05):
            await self.node.poll(known=answer_of(url=self.server.url))

        self.assertEqual(self.links.base_url(self.server), reserve_url(EXTRA))
        target = self.links.redirect(httpx.URL("https://node.example.com:9100/api/version"))
        self.assertEqual(str(target), f"https://{EXTRA}:9100/api/version")

    async def test_typed_address_with_a_port_is_asked_on_that_port(self):
        self.server.reserve_link_addresses = "203.0.113.7:19100"
        self.node.answers["https://203.0.113.7:19100"] = NodeAnswer(metrics=answer_of())

        await self.node.poll()

        self.assertEqual(self.links.base_url(self.server), "https://203.0.113.7:19100")


class ForeignMachineTest(LinkCase):
    async def test_address_answered_by_another_machine_is_not_taken(self):
        self.node.answers_at(EXTRA, another_machine())

        with self.assertLogs(node_link.logger, "WARNING"):
            await self.node.poll()

        self.assertIsNone(self.links.state_of(1))

    async def test_own_address_is_found_past_a_foreign_one(self):
        self.node.answers_at(EXTRA, another_machine())
        self.node.answers_at(NAT_PUBLIC)

        with self.assertLogs(node_link.logger, "WARNING"):
            await self.node.poll()

        self.assertEqual(self.links.state_of(1).address, NAT_PUBLIC)

    async def test_foreign_address_is_left_alone_for_a_while(self):
        self.node.answers_at(EXTRA, another_machine())
        with self.assertLogs(node_link.logger, "WARNING"):
            await self.node.poll()
        self.node.asked.clear()

        self.clock.now += RETRY_BASE_SECONDS + 1
        await self.node.poll()

        self.assertNotIn(reserve_url(EXTRA), self.node.asked)
        self.assertIn(reserve_url(NAT_PUBLIC), self.node.asked)

    async def test_address_taken_away_during_the_link_drops_it(self):
        await self.open_link()
        self.node.answers_at(EXTRA, another_machine())

        with self.assertLogs(node_link.logger, "WARNING"):
            answer = await self.node.poll()

        self.assertIsNone(answer.metrics)
        self.assertEqual(answer.error["message"], FOREIGN_MACHINE_ERROR)
        self.assertIsNone(self.links.state_of(1))

    async def test_reboot_during_the_link_keeps_it(self):
        await self.open_link()
        self.node.answers_at(EXTRA, answer_of(boot_id="after-reboot", uptime=40))

        answer = await self.node.poll()

        self.assertIsNotNone(answer.metrics)
        self.assertEqual(self.links.state_of(1).address, EXTRA)


class DeadServerTest(LinkCase):
    async def test_server_that_is_down_is_not_searched_every_poll(self):
        await self.node.poll()
        first_round = len(self.node.asked)
        self.assertGreater(first_round, 1)

        await self.node.poll(failed_polls=2)

        self.assertEqual(self.node.asked[first_round:], [URL])

    async def test_pause_between_rounds_grows(self):
        await self.node.poll()
        self.clock.now += RETRY_BASE_SECONDS + 1
        await self.node.poll()
        self.node.asked.clear()

        self.clock.now += RETRY_BASE_SECONDS + 1
        await self.node.poll()

        self.assertEqual(self.node.asked, [URL])

    async def test_every_address_of_a_relay_gets_its_turn(self):
        addresses = tuple(ipv4(f"5.9.1.{host}") for host in range(1, 3 * CANDIDATES_PER_ROUND + 1))
        known = answer_of(addresses=(ipv4(PRIMARY), *addresses))

        asked = set()
        for _ in range(3):
            self.node.exact.clear()
            await self.node.poll(known=known)
            self.assertEqual(len(self.node.exact), CANDIDATES_PER_ROUND)
            asked.update(self.node.exact)
            self.clock.now += node_link.RETRY_MAX_SECONDS + 1

        self.assertEqual(len(asked), 3 * CANDIDATES_PER_ROUND)

    async def test_server_without_reserve_addresses_is_left_to_its_primary(self):
        answer = await self.node.poll(known=answer_of(addresses=(ipv4(PRIMARY),)))

        self.assertTrue(answer.unreachable)
        self.assertEqual(self.node.asked, [URL])

    async def test_answering_primary_resets_the_pause(self):
        await self.node.poll()
        self.node.answers_at(PRIMARY)
        await self.node.poll(failed_polls=2)
        self.node.silent_at(PRIMARY)
        self.node.answers_at(EXTRA)

        await self.node.poll()

        self.assertEqual(self.links.state_of(1).address, EXTRA)

    async def test_mass_outage_finds_every_server_without_searching_for_all_at_once(self):
        # Упал хостер: поиски идут очередью, и никто не остаётся без своего раунда
        release = asyncio.Event()
        queue_is_full = asyncio.Event()
        asks_of_full_queue = SEARCH_CONCURRENCY * 2
        searching = 0
        peak = 0

        async def ask(base_url: str | None) -> NodeAnswer:
            nonlocal searching, peak
            if base_url is None:
                return SILENT
            searching += 1
            peak = max(peak, searching)
            if searching == asks_of_full_queue:
                queue_is_full.set()
            await release.wait()
            searching -= 1
            return NodeAnswer(metrics=answer_of())

        fleet = [node(server_id) for server_id in range(1, 3 * SEARCH_CONCURRENCY + 1)]
        for server in fleet:
            await self.links.poll(server, known=answer_of(), failed_polls=1, ask=ask)
        # Ждём самого события, а не отведённое время: фоновые поиски доходят до ноды за
        # несколько оборотов цикла, и на медленной машине за 50 мс не доходил ни один.
        # Поиски сверх очереди стартовали бы тем же оборотом, что и первые, и попали бы в пик
        await asyncio.wait_for(queue_is_full.wait(), SEARCH_START_SECONDS)

        self.assertEqual(peak, asks_of_full_queue)
        release.set()
        await self.links.wait_idle()
        self.assertTrue(all(self.links.has_link(server.id) for server in fleet))


class InterruptedSearchTest(LinkCase):
    """Пока шёл раунд, сервер удалили, сменили или выключили запасные адреса."""

    async def search_then(self, interrupt) -> None:
        release = asyncio.Event()

        async def ask(base_url: str | None) -> NodeAnswer:
            if base_url is None:
                return SILENT
            await release.wait()
            return NodeAnswer(metrics=answer_of())

        await self.links.poll(self.server, known=answer_of(), failed_polls=1, ask=ask)
        await asyncio.sleep(0)
        interrupt()
        release.set()
        await self.links.wait_idle()

        self.assertIsNone(self.links.state_of(1))
        self.assertIsNone(self.links.redirect(httpx.URL(f"{URL}/api/metrics")))

    async def test_removed_server_gets_no_link(self):
        await self.search_then(lambda: self.links.forget(1))

    async def test_switching_the_feature_off_stops_the_search(self):
        await self.search_then(lambda: self.links.set_enabled(False))

    async def test_restored_backup_stops_the_search(self):
        await self.search_then(self.links.reset)

    async def test_primary_that_came_back_stops_the_search(self):
        release = asyncio.Event()

        async def ask(base_url: str | None) -> NodeAnswer:
            if base_url is None:
                return SILENT if not release.is_set() else NodeAnswer(metrics=answer_of())
            await asyncio.sleep(3600)

        await self.links.poll(self.server, known=answer_of(), failed_polls=1, ask=ask)
        await asyncio.sleep(0)
        release.set()
        answer = await self.links.poll(self.server, known=answer_of(), failed_polls=2, ask=ask)
        await self.links.wait_idle()

        self.assertIsNotNone(answer.metrics)
        self.assertIsNone(self.links.state_of(1))


class ReturnToPrimaryTest(LinkCase):
    async def test_polls_go_to_the_reserve_while_the_link_is_open(self):
        await self.open_link()

        await self.node.poll()

        self.assertEqual(self.node.asked, [reserve_url(EXTRA)])

    async def test_primary_is_checked_on_the_side_and_not_every_poll(self):
        await self.open_link()

        await self.node.poll()
        self.assertEqual(self.node.exact, [])

        self.clock.now += PRIMARY_CHECK_SECONDS + 1
        await self.node.poll()
        await self.node.poll()

        self.assertEqual(self.node.exact, [URL])

    async def test_one_answer_of_the_primary_is_not_enough_to_return(self):
        await self.open_link()
        self.node.answers_at(PRIMARY)

        self.clock.now += PRIMARY_CHECK_SECONDS + 1
        await self.node.poll()

        self.assertEqual(self.links.state_of(1).address, EXTRA)

    async def test_link_returns_to_the_primary_that_keeps_answering(self):
        await self.open_link()

        await self.return_to_primary()

        self.assertEqual(self.links.base_url(self.server), URL)

    async def test_flapping_primary_does_not_take_the_link_back(self):
        await self.open_link()

        for alive in (True, False, True):
            if alive:
                self.node.answers_at(PRIMARY)
            else:
                self.node.silent_at(PRIMARY)
            self.clock.now += PRIMARY_CHECK_SECONDS + 1
            await self.node.poll()

        self.assertEqual(self.links.state_of(1).address, EXTRA)

    async def test_primary_given_to_another_machine_does_not_take_the_link_back(self):
        await self.open_link()
        self.node.answers_at(PRIMARY, another_machine())

        with self.assertLogs(node_link.logger, "WARNING") as logged:
            for _ in range(node_link.PRIMARY_CHECKS_TO_RETURN + 1):
                self.clock.now += PRIMARY_CHECK_SECONDS + 1
                await self.node.poll()

        self.assertEqual(self.links.state_of(1).address, EXTRA)
        # Об этом говорится один раз, а не каждую минуту
        self.assertEqual(len(logged.records), 1)

    async def test_checks_of_a_slow_primary_do_not_pile_up(self):
        # Сотни связей и медленные проверки: новая не ставится, пока идёт прежняя
        await self.open_link()
        release = asyncio.Event()
        checks = 0

        async def ask(base_url: str | None) -> NodeAnswer:
            nonlocal checks
            if base_url is None:
                return NodeAnswer(metrics=answer_of())
            checks += 1
            await release.wait()
            return SILENT

        for _ in range(5):
            self.clock.now += PRIMARY_CHECK_SECONDS + 1
            await self.links.poll(self.server, known=answer_of(), failed_polls=0, ask=ask)
            await asyncio.sleep(0)

        self.assertEqual(checks, 1)
        release.set()
        await self.links.wait_idle()

    async def test_reserve_that_stopped_answering_is_left(self):
        await self.open_link()
        self.node.silent_at(EXTRA)

        answer = await self.node.poll()

        self.assertTrue(answer.unreachable)
        self.assertIsNone(self.links.state_of(1))

    async def test_address_that_already_helped_is_tried_first(self):
        known = answer_of(addresses=(ipv4(PRIMARY), *(ipv4(f"5.9.1.{host}") for host in range(1, 9))))
        self.node.answers_at("5.9.1.8")
        while self.links.state_of(1) is None:
            await self.node.poll(known=known)
            self.clock.now += node_link.RETRY_MAX_SECONDS + 1
        self.node.silent_at("5.9.1.8")
        await self.node.poll(known=known)
        self.node.answers_at("5.9.1.8")
        self.node.exact.clear()

        await self.node.poll(known=known)

        self.assertEqual(self.links.state_of(1).address, "5.9.1.8")
        self.assertLessEqual(len(self.node.exact), CANDIDATES_PER_ROUND)

    async def test_switching_the_feature_off_returns_every_link(self):
        await self.open_link()

        self.links.set_enabled(False)

        self.assertIsNone(self.links.state_of(1))
        self.assertEqual(self.links.base_url(self.server), URL)

    async def test_changed_server_forgets_its_link(self):
        await self.open_link()

        self.links.forget(1)

        self.assertIsNone(self.links.state_of(1))
        self.assertIsNone(self.links.redirect(httpx.URL(f"{URL}/api/metrics")))

    async def test_restored_backup_drops_everything_found_before_it(self):
        await self.open_link()

        self.links.reset()

        self.assertIsNone(self.links.state_of(1))
        self.assertIsNone(self.links.redirect(httpx.URL(f"{URL}/api/metrics")))
        self.assertEqual(self.links.base_url(self.server), URL)

    async def test_node_that_became_legacy_loses_its_link(self):
        await self.open_link()
        self.server.pki_enabled = False

        await self.node.poll()

        self.assertIsNone(self.links.state_of(1))
        self.assertEqual(self.node.asked, [URL])


class RedirectTest(LinkCase):
    async def test_requests_to_the_url_of_the_server_go_to_the_reserve(self):
        await self.open_link()

        target = self.links.redirect(httpx.URL(f"{URL}/api/haproxy/status?full=1"))

        self.assertEqual(str(target), f"https://{EXTRA}:9100/api/haproxy/status?full=1")

    async def test_requests_to_other_servers_are_not_touched(self):
        await self.open_link()

        for url in ("https://5.9.0.99:9100/api/metrics", f"https://{PRIMARY}:9200/api/metrics"):
            self.assertIsNone(self.links.redirect(httpx.URL(url)))

    async def test_nothing_is_redirected_without_links(self):
        self.assertIsNone(self.links.redirect(httpx.URL(f"{URL}/api/metrics")))

    async def test_typed_port_replaces_the_port_of_the_url(self):
        self.server.reserve_link_addresses = "203.0.113.7:19100"
        self.node.answers["https://203.0.113.7:19100"] = NodeAnswer(metrics=answer_of())
        await self.node.poll()

        target = self.links.redirect(httpx.URL(f"{URL}/api/version"))

        self.assertEqual(str(target), "https://203.0.113.7:19100/api/version")

    async def test_second_record_of_the_same_url_keeps_its_redirect_when_the_first_returns(self):
        twin = node(2)
        await self.open_link()
        self.links._open(twin, LinkAddress(NAT_PUBLIC), answer_of())

        self.links.forget(2)

        target = self.links.redirect(httpx.URL(f"{URL}/api/version"))
        self.assertEqual(str(target), f"https://{EXTRA}:9100/api/version")

    async def test_ssh_goes_to_the_link_address_that_sits_on_the_machine_itself(self):
        rules = SshAccessRules(shared=LevelAccess(password="secret"), folders={})
        server = Server(id=1, name="node-1", url=URL)
        with mock.patch.object(node_link, "_node_links", self.links):
            self.assertEqual(resolve_ssh_target(server, rules).host, PRIMARY)
            await self.open_link()
            self.assertEqual(resolve_ssh_target(server, rules).host, EXTRA)
            server.ssh_host = "10.0.0.5"
            self.assertEqual(resolve_ssh_target(server, rules).host, "10.0.0.5")

    async def test_ssh_does_not_go_to_an_address_behind_nat_or_a_forwarded_port(self):
        # Своя машина проверена на порту API: на 22-м там может быть шлюз или чужой сервер
        rules = SshAccessRules(shared=LevelAccess(password="secret"), folders={})
        server = Server(id=1, name="node-1", url=URL)
        with mock.patch.object(node_link, "_node_links", self.links):
            await self.open_link(NAT_PUBLIC)
            self.assertEqual(resolve_ssh_target(server, rules).host, PRIMARY)

            self.links.forget(1)
            self.links._open(self.server, LinkAddress(EXTRA, 19100), answer_of())
            self.assertEqual(resolve_ssh_target(server, rules).host, PRIMARY)

    async def test_address_the_link_runs_through_cannot_be_taken_off_the_node(self):
        with mock.patch.object(node_link, "_node_links", self.links):
            self.assertEqual(await network_transactions.access_address(self.server), PRIMARY)
            await self.open_link()
            self.assertEqual(await network_transactions.access_address(self.server), EXTRA)


def make_keygen() -> PKIKeygenData:
    ca_cert, ca_key = generate_ca()
    client_cert, client_key = generate_client_cert(ca_cert, ca_key)
    return PKIKeygenData(
        ca_cert=ca_cert, ca_key=ca_key,
        client_cert=client_cert, client_key=client_key,
        shared_node_cert="", shared_node_key="",
    )


def free_port(address: str) -> int:
    with socket.socket() as probe:
        probe.bind((address, 0))
        return probe.getsockname()[1]


# Закрытый порт на Linux отказывает сразу, на Windows — молчит до таймаута
NO_CONNECTION = (httpx.ConnectError, httpx.ConnectTimeout)


class LiveNodeTest(unittest.IsolatedAsyncioTestCase):
    """Основной адрес ноды 127.0.0.1 молчит, сама она слушает 127.0.0.2."""

    LOCAL_PRIMARY = "127.0.0.1"
    LOCAL_RESERVE = "127.0.0.2"

    @classmethod
    def setUpClass(cls) -> None:
        cls.keygen = make_keygen()
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.certs = Path(tmp.name)
        cert, key = generate_node_cert(cls.keygen.ca_cert, cls.keygen.ca_key, "shared-node")
        (cls.certs / "node.crt").write_text(cert)
        (cls.certs / "node.key").write_text(key)

    async def asyncSetUp(self) -> None:
        await http_client.init_http_clients(self.keygen)
        self.addAsyncCleanup(http_client.close_http_clients)
        self.links = NodeLinks()
        self.links.set_enabled(True)
        patcher = mock.patch.object(node_link, "_node_links", self.links)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addAsyncCleanup(self.links.stop)
        # Петлевой адрес запасным не назначить ни вводом, ни ответом ноды
        candidates = mock.patch.object(
            node_link, "link_candidates", return_value=[LinkAddress(self.LOCAL_RESERVE)],
        )
        candidates.start()
        self.addCleanup(candidates.stop)

        self.port = free_port(self.LOCAL_RESERVE)
        self.server = node(url=f"https://{self.LOCAL_PRIMARY}:{self.port}")
        self.machine = self.answer()
        self.hits: list[str] = []
        await self.listen(self.LOCAL_RESERVE)
        get_latest_metrics().put(self.server.id, {**self.answer(), ANSWER_TIME_KEY: time.time()})
        self.addCleanup(get_latest_metrics().forget, self.server.id)
        self.collector = MetricsCollector()
        self.collector._node_failures[self.server.id] = 1

    def answer(self, **fields) -> dict:
        return answer_of(url=self.server.url, **fields)

    async def listen(self, address: str) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certs / "node.crt", self.certs / "node.key")
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=self.keygen.ca_cert)
        app = web.Application()
        app.router.add_get("/api/metrics", self.metrics)
        app.router.add_get("/api/version", self.version)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, address, self.port, ssl_context=context).start()

    async def metrics(self, request: web.Request) -> web.Response:
        self.hits.append(request.host)
        return web.Response(
            body=gzip.compress(json.dumps(self.machine).encode()),
            headers={"Content-Encoding": "gzip"}, content_type="application/json",
        )

    async def version(self, request: web.Request) -> web.Response:
        return web.json_response({"version": "10.36.2"})

    async def switch_to_reserve(self) -> None:
        with self.assertLogs(node_link.logger, "WARNING"):
            lost, error = await self.collector._fetch_metrics(self.server)
            await self.links.wait_idle()
        self.assertIsNone(lost)
        self.assertEqual(error["code"], 502)
        self.assertEqual(self.links.state_of(self.server.id).address, self.LOCAL_RESERVE)
        self.hits.clear()

    async def test_collector_reaches_the_node_at_its_reserve_address(self):
        await self.switch_to_reserve()

        metrics, error = await self.collector._fetch_metrics(self.server)

        self.assertIsNone(error)
        self.assertEqual(metrics["system"]["boot_id"], "boot-1")
        self.assertEqual(self.hits, [f"{self.LOCAL_RESERVE}:{self.port}"])

    async def test_accepted_answer_is_marked_with_the_url_of_the_server_and_its_moment(self):
        await self.switch_to_reserve()
        before = time.time()

        metrics, _ = await self.collector._fetch_metrics(self.server)

        # Запасной адрес — не URL сервера: по нему ответ и узнаётся при следующем поиске
        self.assertEqual(metrics[ANSWER_URL_KEY], self.server.url)
        self.assertGreaterEqual(metrics[ANSWER_TIME_KEY], before)
        self.assertIn(self.server.id, self.collector._last_success_mono)

    async def test_search_does_not_touch_what_the_collector_knows_about_the_node(self):
        await self.switch_to_reserve()

        # Ответ, по которому найден запасной адрес, в цикл сбора не попал
        self.assertNotIn(self.server.id, self.collector._last_success_mono)

    async def test_node_skipped_by_the_circuit_breaker_is_polled_once_it_has_a_link(self):
        await self.switch_to_reserve()
        self.collector._node_skip_cycles[self.server.id] = 3

        metrics, error = await self.collector._fetch_server_metrics(self.server)

        self.assertIsNone(error)
        self.assertIsNotNone(metrics)
        self.assertNotIn(self.server.id, self.collector._node_skip_cycles)

    async def test_every_other_request_follows_the_link(self):
        await self.switch_to_reserve()

        response = await http_client.get_node_client(self.server).get(f"{self.server.url}/api/version")

        self.assertEqual(response.status_code, 200)
        # Вызывающий код видит адрес из URL сервера: по нему пишутся логи и ошибки
        self.assertEqual(response.request.url.host, self.LOCAL_PRIMARY)

    async def test_long_requests_and_fresh_connections_follow_the_link_too(self):
        await self.switch_to_reserve()

        applied = await http_client.get_node_apply_client(self.server).get(f"{self.server.url}/api/version")
        async with http_client.new_node_probe_client(self.server) as probe:
            fresh = await probe.get(f"{self.server.url}/api/version")

        self.assertEqual((applied.status_code, fresh.status_code), (200, 200))

    async def test_request_to_an_exact_address_is_not_redirected(self):
        # Так проверяется основной адрес: уйди запрос на запасной, тот «ожил» бы всегда
        await self.switch_to_reserve()

        with self.assertRaises(NO_CONNECTION):
            await http_client.get_node_client(self.server).get(
                f"{self.server.url}/api/version", extensions={http_client.EXACT_ADDRESS: True},
            )

    async def test_legacy_record_with_the_same_url_is_not_redirected(self):
        # Её сертификат не проверяется, а в заголовке ключ API
        await self.switch_to_reserve()
        legacy = node(2, url=self.server.url, pki_enabled=False, api_key="legacy-key")

        with self.assertRaises(NO_CONNECTION):
            await http_client.get_node_client(legacy).get(f"{legacy.url}/api/version")

    async def test_without_a_link_the_dead_primary_is_not_bypassed(self):
        with self.assertRaises(NO_CONNECTION):
            await http_client.get_node_client(self.server).get(f"{self.server.url}/api/version")

    async def test_link_returns_once_the_primary_answers_as_the_same_machine(self):
        await self.switch_to_reserve()
        await self.listen(self.LOCAL_PRIMARY)
        link = self.links._links[self.server.id]

        for _ in range(node_link.PRIMARY_CHECKS_TO_RETURN):
            link.next_primary_check = 0.0
            await self.collector._fetch_metrics(self.server)
            await self.links.wait_idle()

        self.assertIsNone(self.links.state_of(self.server.id))
        # Проверки шли по основному адресу, а не по запасному
        self.assertIn(f"{self.LOCAL_PRIMARY}:{self.port}", self.hits)

    async def test_machine_of_another_server_at_the_reserve_address_is_refused(self):
        self.machine = another_machine()

        with self.assertLogs(node_link.logger, "WARNING"):
            await self.collector._fetch_metrics(self.server)
            await self.links.wait_idle()
        metrics, error = await self.collector._fetch_metrics(self.server)

        self.assertIsNone(metrics)
        self.assertEqual(error["code"], 502)
        self.assertIsNone(self.links.state_of(self.server.id))

    async def test_first_failed_poll_is_reported_as_before(self):
        self.collector._node_failures.clear()

        metrics, error = await self.collector._fetch_metrics(self.server)
        await self.links.wait_idle()

        self.assertIsNone(metrics)
        self.assertEqual(error["code"], 502)
        self.assertEqual(self.hits, [])


COOLDOWN = 1800
ALERTING = SimpleNamespace(
    offline_enabled=True, check_interval=60, offline_fail_threshold=3, alert_cooldown=COOLDOWN,
    language="ru", offline_recovery_notify=True, reserve_link_sustained_seconds=0,
)
HOLD = 600
HOLDING = SimpleNamespace(**{**vars(ALERTING), "reserve_link_sustained_seconds": HOLD})
T0 = 1_000_000.0


class SentAlerts:
    def __init__(self, alerter: ServerAlerter) -> None:
        self.alerts: list[tuple[str, str]] = []
        alerter._send_and_save = self

    async def __call__(self, srv, settings, alert_type, severity, message, details) -> None:
        self.alerts.append((alert_type, message))

    def take(self) -> list[str]:
        taken, self.alerts = [alert_type for alert_type, _ in self.alerts], []
        return taken


class HistoryRows:
    """Подмена async_session: на любой запрос отдаёт готовые строки истории."""

    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows

    def __call__(self) -> "HistoryRows":
        return self

    async def __aenter__(self) -> "HistoryRows":
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False

    async def execute(self, statement) -> SimpleNamespace:
        return SimpleNamespace(all=lambda: list(self.rows))


class ReserveLinkAlertTest(LinkCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(node_link, "_node_links", self.links)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.alerter = ServerAlerter()
        self.sent = SentAlerts(self.alerter)
        self.state = ServerAlertState()

    async def check(self, *, seconds_later: float = 0.0, online: bool = True, settings=ALERTING) -> list[str]:
        await self.alerter._check_reserve_link(self.server, self.state, settings, online, T0 + seconds_later)
        return self.sent.take()

    async def test_silent_primary_is_reported_once(self):
        await self.open_link()

        self.assertEqual(await self.check(), [RESERVE_LINK_ALERT])
        self.assertEqual(await self.check(seconds_later=COOLDOWN + 60), [])

    async def test_alert_names_both_addresses(self):
        await self.open_link()
        await self.alerter._check_reserve_link(self.server, self.state, ALERTING, True, T0)

        message = self.sent.alerts[0][1]

        self.assertIn(PRIMARY, message)
        self.assertIn(EXTRA, message)
        self.assertIn(self.server.name, message)

    async def test_server_on_its_primary_raises_nothing(self):
        self.node.answers_at(PRIMARY)
        await self.node.poll(failed_polls=0)

        self.assertEqual(await self.check(), [])

    async def test_return_is_reported_once_a_poll_reaches_the_node_at_its_primary(self):
        await self.open_link()
        await self.check()
        await self.return_to_primary()

        # Связь закрыта, но опроса по основному адресу ещё не было
        self.assertEqual(await self.check(seconds_later=60), [])
        await self.node.poll(failed_polls=0)

        self.assertEqual(await self.check(seconds_later=120), [RESERVE_LINK_OVER_ALERT])
        self.assertEqual(await self.check(seconds_later=180), [])

    async def test_server_that_went_down_completely_is_not_reported_as_back_on_its_primary(self):
        # Запасной адрес замолчал вместе с сервером: связи нет, а «онлайн» держится ещё минуты
        await self.open_link()
        await self.check()
        self.node.silent_at(EXTRA)
        await self.node.poll()
        await self.node.poll(failed_polls=2)

        self.assertEqual(await self.check(seconds_later=60), [])
        self.assertEqual(await self.check(seconds_later=120), [])
        self.assertEqual(await self.check(seconds_later=240, online=False), [])
        self.assertFalse(self.state.reserve_link_alerted)

    async def test_restart_of_the_panel_is_not_taken_for_a_return(self):
        # Состояние восстановлено из истории, а запасной адрес панель ещё не нашла заново
        self.state.reserve_link_alerted = True

        self.assertEqual(await self.check(), [])
        self.assertEqual(await self.check(seconds_later=60), [])
        await self.open_link()

        self.assertEqual(await self.check(seconds_later=120), [])
        self.assertTrue(self.state.reserve_link_alerted)

    async def test_primary_that_came_back_while_the_panel_was_down_is_reported(self):
        self.state.reserve_link_alerted = True
        self.node.answers_at(PRIMARY)
        await self.node.poll(failed_polls=0)

        self.assertEqual(await self.check(), [RESERVE_LINK_OVER_ALERT])

    async def test_return_is_silent_when_recovery_notices_are_off(self):
        quiet = SimpleNamespace(**{**vars(ALERTING), "offline_recovery_notify": False})
        await self.open_link()
        await self.check()
        await self.return_to_primary()
        await self.node.poll(failed_polls=0)

        self.assertEqual(await self.check(seconds_later=60, settings=quiet), [])
        self.assertFalse(self.state.reserve_link_alerted)

    async def test_switching_the_feature_off_is_not_reported_as_a_return(self):
        await self.open_link()
        await self.check()
        self.links.set_enabled(False)

        self.assertEqual(await self.check(seconds_later=60), [])
        self.assertEqual(await self.check(seconds_later=120), [])
        self.assertFalse(self.state.reserve_link_alerted)

    async def test_repeated_switch_within_the_cooldown_is_held_back(self):
        await self.open_link()
        await self.check()
        await self.return_to_primary()
        await self.node.poll(failed_polls=0)
        await self.check(seconds_later=60)
        self.node.silent_at(PRIMARY)
        await self.node.poll()
        self.assertIsNotNone(self.links.state_of(1))

        self.assertEqual(await self.check(seconds_later=180), [])
        self.assertEqual(await self.check(seconds_later=COOLDOWN + 60), [RESERVE_LINK_ALERT])

    async def test_primary_silent_longer_than_the_hold_is_reported(self):
        await self.open_link()

        self.assertEqual(await self.check(settings=HOLDING), [])
        self.assertEqual(await self.check(seconds_later=HOLD - 1, settings=HOLDING), [])
        self.assertEqual(await self.check(seconds_later=HOLD, settings=HOLDING), [RESERVE_LINK_ALERT])

    async def test_short_silence_of_the_primary_is_not_reported_at_all(self):
        await self.open_link()
        await self.check(settings=HOLDING)
        await self.return_to_primary()
        await self.node.poll(failed_polls=0)

        # Ни «не отвечает», ни «снова отвечает»
        self.assertEqual(await self.check(seconds_later=120, settings=HOLDING), [])

        # Следующее молчание отсчитывается заново, а не от первого
        self.node.silent_at(PRIMARY)
        await self.node.poll()
        self.assertIsNotNone(self.links.state_of(1))
        self.assertEqual(await self.check(seconds_later=180, settings=HOLDING), [])
        self.assertEqual(await self.check(seconds_later=HOLD + 60, settings=HOLDING), [])
        self.assertEqual(await self.check(seconds_later=HOLD + 180, settings=HOLDING), [RESERVE_LINK_ALERT])

    async def test_change_of_the_reserve_address_does_not_restart_the_hold(self):
        await self.open_link()
        await self.check(settings=HOLDING)
        self.links.forget(1)

        # Связи нет, но и по основному адресу нода не отвечала
        self.assertEqual(await self.check(seconds_later=60, settings=HOLDING), [])
        await self.open_link()

        self.assertEqual(await self.check(seconds_later=HOLD, settings=HOLDING), [RESERVE_LINK_ALERT])

    async def test_open_alert_survives_a_restart_of_the_panel(self):
        opened = datetime.now(timezone.utc) - timedelta(minutes=5)
        history = HistoryRows([(1, RESERVE_LINK_ALERT, opened)])

        with mock.patch.object(server_alerter, "async_session", history):
            await self.alerter._restore_state_from_history()

        self.assertTrue(self.alerter._states[1].reserve_link_alerted)

    async def test_closed_alert_stays_closed_after_a_restart(self):
        opened = datetime.now(timezone.utc) - timedelta(minutes=30)
        closed = datetime.now(timezone.utc) - timedelta(minutes=5)
        history = HistoryRows([(1, RESERVE_LINK_ALERT, opened), (1, RESERVE_LINK_OVER_ALERT, closed)])

        with mock.patch.object(server_alerter, "async_session", history):
            await self.alerter._restore_state_from_history()

        self.assertFalse(self.alerter._states[1].reserve_link_alerted)


if __name__ == "__main__":
    unittest.main()
