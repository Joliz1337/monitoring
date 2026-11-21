"""Запасной адрес релея по замеру: годен ли он, умер ли, ожил ли негодный.

Только то, что говорит о запасных сам замер ноды (`LossReading.reserve`). Эпизод,
сроки, сообщения и запись пары — в backend_quarantine. Модуль чистый: без базы и
сети, время приходит снаружи.
"""

from typing import Optional

from app.services.loss_registry import LossReading, ReserveWay

# Столько проверок подряд подтверждают и молчание сервера с выходных адресов правила, и ответ с запасного
CONFIRM_CHECKS = 3
# Справочное окно пути — 30 попыток и набирается медленно: MIN_SAMPLES ждал бы его целиком
RESERVE_MIN_SAMPLES = 10


def _way_fits(way: ReserveWay, bound: float) -> bool:
    return (
        way.answers is True and way.checks >= CONFIRM_CHECKS and way.samples >= RESERVE_MIN_SAMPLES
        and way.loss_pct < bound and way.stalled is not True
    )


def fit_ways(reading: LossReading, dead: dict[str, Optional[float]], bound: float) -> list[str]:
    """Годные запасные адреса, лучший первым: меньше потерь, при равных — меньше задержка,
    дальше — порядок в замере. bound — порог потерь, dead — негодные для пары."""
    fit = [way for way in reading.reserve or () if way.ip not in dead and _way_fits(way, bound)]
    fit.sort(key=lambda way: (way.loss_pct, way.rtt_ms is None, way.rtt_ms or 0.0))
    return [way.ip for way in fit]


def _find_way(reading: LossReading, exit_ip: str) -> Optional[ReserveWay]:
    return next((way for way in reading.reserve or () if way.ip == exit_ip), None)


def exit_failed(reading: LossReading, exit_ip: str) -> bool:
    """Запасной умер: молчит на проверку, клиенты через его строку ответов не получают
    или его больше нет среди запасных — в том числе когда пришёл пустой список. Замер
    без списка вовсе — не смерть: список просто не пришёл (перерыв в просьбах панели)."""
    if reading.reserve is None:
        return False
    way = _find_way(reading, exit_ip)
    if way is None:
        return True
    return (way.answers is False and way.checks >= CONFIRM_CHECKS) or way.stalled is True


def watch_dead_exits(dead: dict[str, Optional[float]], reading: LossReading, calm_sec: float, now: float) -> None:
    """Негодный запасной снова годен, когда отвечал всё затишье подряд: мигающий
    запасной не переключает пару чаще раза за затишье. dead — адрес → с какого
    момента он снова отвечает (None — не отвечает); ожившие из него убираются."""
    for exit_ip, since in list(dead.items()):
        way = _find_way(reading, exit_ip)
        if way is None or way.answers is not True or way.stalled is True:
            dead[exit_ip] = None
        elif since is None:
            dead[exit_ip] = now
        elif now - since >= calm_sec:
            del dead[exit_ip]
