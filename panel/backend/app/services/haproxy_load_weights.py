"""Веса бэкендов балансировщика HAProxy по загрузке их канала и процессора.

Чистый расчёт без ввода-вывода: что отправить релеям, решает он, а ходит в БД
и на ноды исполнитель (`haproxy_load_weights_runner`).
"""

from dataclasses import dataclass
from functools import lru_cache
from typing import Mapping, Optional, Sequence

from app.services.haproxy_config import (
    DYNAMIC_ALGORITHMS,
    BackendServer,
    HAProxyRule,
    get_config_generator,
    rule_backend_name,
)

# До LOAD_SOFT сервер получает долю по каналу целиком, дальше доля линейно
# уходит в ноль к LOAD_HARD: забитому серверу новых клиентов не шлём
LOAD_SOFT = 0.70
LOAD_HARD = 0.95
# Шкала веса от 100 — шаг в процент, как у ручных весов формы правила
MAX_WEIGHT = 100

BITS_PER_BYTE = 8
BITS_PER_MBIT = 1_000_000

# Мелкие колебания не шлём: каждый цикл метрик засыпал бы релеи командами
WEIGHT_PUSH_STEP = 5
# Полная повторная отправка лечит reload HAProxy, о котором панель не знает
WEIGHT_RESEND_SECONDS = 60
# Срок, после которого нода сама вернёт веса из конфига, если панель замолчала
WEIGHT_TTL_SECONDS = 3 * WEIGHT_RESEND_SECONDS

WeightKey = tuple[str, str]


@dataclass(frozen=True)
class NodeLoad:
    rx_bytes_per_sec: float
    tx_bytes_per_sec: float
    cpu_percent: float


@dataclass(frozen=True)
class LineWeight:
    server_name: str
    panel_server_id: int
    weight: int
    # None — свежих данных о нагрузке нет, стоит базовый вес
    utilization: Optional[float]
    # None — канал не задан: при равных долях у такого сервера нет потолка по каналу
    capacity_mbit: Optional[int]


def _round(value: float) -> int:
    # round() банковский: 2.5 дал бы 2, а соседний 3.5 — 4
    return int(value + 0.5)


def utilization(load: NodeLoad, capacity_mbit: Optional[int]) -> float:
    """Порт full-duplex, поэтому упирается большее из направлений; процессор
    может упереться раньше канала (шифрование на ВМ без AES-NI). Без канала
    судить можно только по процессору."""
    busiest_bytes = max(load.rx_bytes_per_sec, load.tx_bytes_per_sec)
    net = busiest_bytes * BITS_PER_BYTE / (capacity_mbit * BITS_PER_MBIT) if capacity_mbit else 0.0
    return min(max(net, load.cpu_percent / 100, 0.0), 1.0)


def load_factor(util: float) -> float:
    if util <= LOAD_SOFT:
        return 1.0
    if util >= LOAD_HARD:
        return 0.0
    return (LOAD_HARD - util) / (LOAD_HARD - LOAD_SOFT)


def rule_line_weights(
    servers: Sequence[BackendServer],
    owners: Mapping[str, int],
    capacities: Mapping[int, int],
    loads: Mapping[int, NodeLoad],
    equal_share: bool = False,
) -> list[LineWeight]:
    """Веса строк одного правила. Доля сервера — по его каналу, строки без канала
    веса не получают. С `equal_share` доля у всех серверов панели одна, а канал —
    только потолок: сервер без канала участвует наравне и упирается лишь в процессор.
    Строки без сервера панели остаются с весом из конфига в обоих режимах."""
    candidates: list[tuple[BackendServer, int]] = []
    for line in servers:
        if line.backup or line.disabled:
            continue
        server_id = owners.get(line.address.strip().lower())
        if server_id is not None and (equal_share or capacities.get(server_id)):
            candidates.append((line, server_id))
    if not candidates:
        return []

    node_ids = list(dict.fromkeys(server_id for _, server_id in candidates))
    if equal_share:
        base = dict.fromkeys(node_ids, float(MAX_WEIGHT))
    else:
        max_capacity = max(capacities[server_id] for server_id in node_ids)
        base = {server_id: MAX_WEIGHT * capacities[server_id] / max_capacity for server_id in node_ids}
    util = {
        server_id: utilization(loads[server_id], capacities.get(server_id))
        for server_id in node_ids if server_id in loads
    }
    node_weight = {
        server_id: _round(base[server_id] * load_factor(util[server_id])) if server_id in util else _round(base[server_id])
        for server_id in node_ids
    }
    # Все разом забиты — отрезать клиентов хуже, чем дать им лаги
    if not any(node_weight.values()):
        node_weight = {server_id: _round(base[server_id]) for server_id in node_ids}

    # Канал у сервера один на все его адреса: иначе нода с тремя IP получила бы тройную долю.
    # Копии одного адреса:порта под выходные IP релея (_oN) — одна цель, вес у них общий.
    targets: dict[int, set[tuple[str, int]]] = {}
    for line, server_id in candidates:
        targets.setdefault(server_id, set()).add((line.address.strip().lower(), line.port))

    result = []
    for line, server_id in candidates:
        weight = node_weight[server_id]
        share = 0 if weight == 0 else max(1, _round(weight / len(targets[server_id])))
        result.append(LineWeight(line.name, server_id, share, util.get(server_id), capacities.get(server_id) or None))
    return result


def _rule_weights(
    rule: HAProxyRule,
    owners: Mapping[str, int],
    capacities: Mapping[int, int],
    loads: Mapping[int, NodeLoad],
) -> list[LineWeight]:
    return rule_line_weights(rule.servers, owners, capacities, loads, rule.balancer_options.load_weights_equal)


# Исполнитель зовёт разбор для каждого релея каждый цикл метрик, а текст конфига
# меняется редко — кэш по самому тексту
@lru_cache(maxsize=256)
def load_weight_rules(config: str) -> tuple[HAProxyRule, ...]:
    """Правила с весами по нагрузке. Алгоритм проверяется и здесь: маркер могли
    вписать руками в бэкенд со static-rr, где смена веса на лету невозможна."""
    return tuple(
        rule for rule in get_config_generator().parse_rules_from_config(config)
        if rule.is_balancer and rule.balancer_options
        and rule.balancer_options.load_weights
        and (rule.balancer_options.algorithm or "roundrobin") in DYNAMIC_ALGORITHMS
    )


def relay_weights(
    rendered_config: str,
    owners: Mapping[str, int],
    capacities: Mapping[int, int],
    loads: Mapping[int, NodeLoad],
) -> dict[WeightKey, int]:
    """Что отправить релею: по конфигу, собранному именно под него (с копиями _oN)."""
    return {
        (rule_backend_name(rule), weight.server_name): weight.weight
        for rule in load_weight_rules(rendered_config)
        for weight in _rule_weights(rule, owners, capacities, loads)
    }


def rule_views(
    config: str,
    owners: Mapping[str, int],
    capacities: Mapping[int, int],
    loads: Mapping[int, NodeLoad],
) -> dict[str, list[LineWeight]]:
    """Текущие веса по правилам профиля — для формы правила, без копий релеев."""
    return {
        rule.name: _rule_weights(rule, owners, capacities, loads)
        for rule in load_weight_rules(config)
    }


def should_push(
    previous: Optional[Mapping[WeightKey, int]],
    current: Mapping[WeightKey, int],
    seconds_since_push: Optional[float],
    forced: bool,
) -> bool:
    if not current:
        return False
    if forced or previous is None or previous.keys() != current.keys():
        return True
    if seconds_since_push is None or seconds_since_push >= WEIGHT_RESEND_SECONDS:
        return True
    return any(
        abs(current[key] - previous[key]) >= WEIGHT_PUSH_STEP or (current[key] == 0) != (previous[key] == 0)
        for key in current
    )


def nic_speed_mbps(metrics: Optional[dict]) -> Optional[int]:
    """Скорость карты, через которую идёт трафик, из последнего ответа ноды:
    подсказка к каналу сервера.

    Виртуальные интерфейсы (docker0, veth) отчитываются фиктивными 10 Гбит/с,
    поэтому берётся невиртуальный с наибольшим трафиком."""
    if not metrics:
        return None
    network = metrics.get("network")
    interfaces = network.get("interfaces") if isinstance(network, dict) else None
    candidates = [
        interface for interface in interfaces or []
        if isinstance(interface, dict)
        and not interface.get("is_virtual")
        and isinstance(interface.get("speed_mbps"), int)
        and interface["speed_mbps"] > 0
    ]
    if not candidates:
        return None
    busiest = max(candidates, key=lambda i: (i.get("rx_bytes") or 0) + (i.get("tx_bytes") or 0))
    return busiest["speed_mbps"]
