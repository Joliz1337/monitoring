"""Режим сетевой карты, который выбирает «Авто» на странице оптимизаций."""

# Очередь тянет около 1 Гбит/с: с трёх программная раскладка поверх них — только накладные расходы
HW_QUEUES_SUFFICIENT = 3


def pick_nic_mode(nic_info: dict) -> str:
    """Режим по ответу ноды `/api/system/nic-info`.

    Решает карта с наибольшим числом очередей: слабые рядом с ней (пара разных карт
    в LACP) скрипты настраивают каждую отдельно. То же правило у установщика —
    auto_detect_nic_mode() в install.sh.
    """
    queues = max((card["max_hw_queues"] for card in nic_info["interfaces"]), default=0)
    if queues <= 1:
        return "rps"
    if queues >= HW_QUEUES_SUFFICIENT or queues >= nic_info["cpu_threads"]:
        return "multiqueue"
    return "hybrid"
