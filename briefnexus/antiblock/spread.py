"""时间摊平原语：把 N 个任务摊到多个白天窗口里。

用途：
    长周期采集最怕「凌晨三点还在跑」和「整点准时发车」。本模块只产出执行
    计划表（任务 → 时刻），不执行、不睡眠、不内置 cron——什么时候唤醒由应用
    层的调度器决定。计划天然满足：窗口外不排、同小时不扎堆、任务间有随机
    抖动、超出日容量逐日顺延。

用法::

    from briefnexus.antiblock import SpreadTask, plan_spread

    tasks = [SpreadTask(str(i), weight=1.0) for i in range(12)]
    slots = plan_spread(tasks, per_hour=(1, 2), seed=42)
    for slot in slots:
        ...  # 应用层按 slot.at 唤醒并执行 slot.task_id

设计取舍：
    - 纯函数：不读墙上时钟（默认 ``start_at=None`` 时才取当前时间）、不睡、
      不起线程；给定 ``seed`` 计划完全可复现。
    - ``weight`` 表示任务占几个连续时间槽：weight=2 相当于「浏览一整个页面」
      要占两格，后面的任务因此往后顺延。
    - 时间窗用 ``Asia/Shanghai`` 之类的 IANA 时区解释（标准库 ``zoneinfo``），
      不手写 UTC 偏移。
"""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dt_time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_MINUTES_PER_HOUR = 60
_SECONDS_PER_HOUR = 3600.0


@dataclass
class SpreadTask:
    """一个待摊平的任务描述（纯数据，不含执行逻辑）。"""

    task_id: str
    """任务唯一标识（调用方定义）。"""

    weight: float = 1.0
    """权重：重的任务占更长时间槽（向上取整成连续槽数）。"""


@dataclass
class SpreadSlot:
    """一个执行时刻。"""

    task_id: str
    at: float
    """Unix 时间戳。"""


def _zone(tz: str) -> ZoneInfo:
    """解析 IANA 时区；非法值转成带说明的 ValueError。"""
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"未知时区: {tz}") from exc


def _parse_clock(value: str, *, allow_24: bool = False) -> int:
    """把 ``"HH:MM"`` 解析成「当日第几分钟」。"""
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"时间格式应为 HH:MM，收到: {value!r}")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"时间格式应为 HH:MM，收到: {value!r}") from exc

    if minute < 0 or minute > 59:
        raise ValueError(f"分钟必须在 0-59，收到: {value!r}")
    if hour < 0 or hour > 24:
        raise ValueError(f"小时必须在 0-24，收到: {value!r}")
    if hour == 24:
        if not allow_24:
            raise ValueError(f"起点不能是 24:00，收到: {value!r}")
        if minute != 0:
            raise ValueError(f"24 点只能是 24:00，收到: {value!r}")
    return hour * _MINUTES_PER_HOUR + minute


def _slot_cost(weight: float) -> int:
    """任务的权重换算成占用的连续槽数（至少 1 格）。"""
    if not isinstance(weight, (int, float)) or isinstance(weight, bool):
        raise TypeError(f"weight 必须是数字，收到: {weight!r}")
    if weight <= 0:
        raise ValueError(f"weight 必须为正，收到: {weight!r}")
    return max(1, math.ceil(float(weight)))


def _block_times(
    rng: random.Random,
    block_start: float,
    width: float,
    count: int,
    min_gap: float,
    max_gap: float,
    lower: float,
) -> list[float]:
    """生成一个时间块内的任务时刻（当日分钟偏移，升序）。

    ``lower`` 是「必须晚于上一块最后一个任务至少 min_gap」带来的下界。
    """
    if count <= 0:
        return []
    if count == 1:
        upper = width - 1e-6
        if upper <= lower:
            return []
        return [block_start + rng.uniform(lower, upper)]

    # 后面的任务必须留得下：把每段间隔压到能塞进剩余宽度的上限。
    room = max(0.0, width - lower - 1e-6)
    hi_gap = min(max_gap, room / (count - 1))
    lo_gap = min(min_gap, hi_gap)
    if hi_gap <= 0.0:
        return []
    gaps = [rng.uniform(lo_gap, hi_gap) for _ in range(count - 1)]
    span = sum(gaps)
    upper = width - span - 1e-6
    if upper < lower:
        # 极端参数下随机间隔挤不下，退回最小间隔（仍不越过窗口）。
        return []

    times: list[float] = []
    offset = rng.uniform(lower, upper)
    times.append(block_start + offset)
    for gap in gaps:
        offset += gap
        times.append(block_start + offset)
    return times


def _even_picks(total: int, need: int) -> list[int]:
    """从 total 个候选位置等距挑 need 个下标（升序）。

    等距抽样保证任务覆盖整个窗口而不是堆在开头；need >= total 时全取。
    """
    if need <= 0 or total <= 0:
        return []
    if need >= total:
        return list(range(total))
    step = total / need
    picks: list[int] = []
    for i in range(need):
        idx = min(int(i * step + step / 2), total - 1)
        if not picks or idx > picks[-1]:
            picks.append(idx)
    return picks


def _day_positions(
    rng: random.Random,
    day_start_ts: float,
    window_start_min: int,
    window_end_min: int,
    per_hour: tuple[int, int],
    min_gap: float,
    max_gap: float,
) -> list[float]:
    """生成某一天窗口内的所有候选时刻（Unix 时间戳，升序）。"""
    low, high = per_hour
    positions: list[float] = []
    cursor = float(window_start_min)
    previous: float | None = None

    while cursor < window_end_min:
        block_end = min(cursor + _MINUTES_PER_HOUR, float(window_end_min))
        width = block_end - cursor
        lower = 0.0 if previous is None else max(0.0, previous + min_gap - cursor)
        if lower >= width - 1e-6:
            cursor = block_end
            continue

        if min_gap > 0:
            fits = 1 + int(max(0.0, width - lower - 1e-6) // min_gap)
        else:
            fits = high
        count_hi = min(high, fits)
        if count_hi < low:
            # 参数上这一小时放不下 low 个：按实际能放下的数量排，不硬塞。
            count = count_hi
        else:
            count = rng.randint(low, count_hi)

        times = _block_times(
            rng, cursor, width, count, min_gap, max_gap, lower
        )
        for item in times:
            positions.append(day_start_ts + item * 60.0)
        if times:
            previous = times[-1]
        cursor = block_end

    return positions


def plan_spread(
    tasks: list[SpreadTask],
    *,
    window_start: str = "08:00",
    window_end: str = "23:00",
    per_hour: tuple[int, int] = (1, 2),
    jitter_minutes: tuple[float, float] = (2.0, 8.0),
    start_at: float | None = None,
    tz: str = "Asia/Shanghai",
    seed: int | None = None,
) -> list[SpreadSlot]:
    """把任务摊到窗口内，返回按时间排序的执行计划。

    window 形如 "08:00"-"23:00"：窗口内每小时随机 ``per_hour[0]``~``[1]`` 个
    任务，任务间随机间隔 ``jitter_minutes[0]``~``[1]`` 分钟（模拟人类节奏）。
    夜间（窗口外）不排任务。任务多于一天的容量 → 剩余任务排到次日的窗口
    （逐日顺延）。
    """
    if not isinstance(tasks, list):
        raise TypeError("tasks 必须是 list")

    window_start_min = _parse_clock(window_start)
    window_end_min = _parse_clock(window_end, allow_24=True)
    if window_start_min >= window_end_min:
        raise ValueError("窗口起点必须早于终点")

    low, high = per_hour
    if not isinstance(low, int) or not isinstance(high, int):
        raise TypeError("per_hour 必须是两个整数")
    if low < 0 or high < low:
        raise ValueError("per_hour 必须满足 0 <= low <= high")
    if high == 0:
        raise ValueError("per_hour 全为 0 时无法排任务")

    min_gap, max_gap = jitter_minutes
    if min_gap < 0 or max_gap < min_gap:
        raise ValueError("jitter_minutes 必须满足 0 <= low <= high")

    for task in tasks:
        _slot_cost(task.weight)

    if not tasks:
        return []

    zone = _zone(tz)
    start_ts = time.time() if start_at is None else float(start_at)
    start_local = datetime.fromtimestamp(start_ts, zone)
    rng = random.Random(seed)

    pending = list(tasks)
    slots: list[SpreadSlot] = []
    # 理论上一天至少有 1 格容量；上限只是防止参数病态时死循环。
    for day_offset in range(10000):
        day = start_local.date() + timedelta(days=day_offset)
        midnight = datetime.combine(day, dt_time(0, 0), tzinfo=zone)
        day_start_ts = midnight.timestamp()

        positions = _day_positions(
            rng,
            day_start_ts,
            window_start_min,
            window_end_min,
            (low, high),
            min_gap,
            max_gap,
        )
        if day_offset == 0:
            # 起点当天只排起点之后的时间。
            positions = [item for item in positions if item >= start_ts - 1e-9]

        # 任务数通常远少于候选时刻数。若直接从头取，任务全挤在窗口开头
        # （实测 12 个任务全落 08:04-15:32，晚间完全空档），失去摊平意义。
        # 改为等距抽样铺满整个窗口，再按时间顺序分配任务。
        need = 0
        for _task in pending:
            need += _slot_cost(_task.weight)
        picks = _even_picks(len(positions), need)
        if not picks:
            break

        cursor = 0
        for _task in list(pending):
            cost = _slot_cost(_task.weight)
            if cursor + cost > len(picks):
                break
            slots.append(SpreadSlot(task_id=_task.task_id, at=positions[picks[cursor]]))
            cursor += cost
            pending.pop(0)
        if not pending:
            break
    else:
        raise RuntimeError("无法在合理天数内排完任务，请检查窗口/容量参数")

    return slots


def slots_for_hour(
    slots: list[SpreadSlot],
    ts: float,
    *,
    tz: str = "Asia/Shanghai",
) -> list[SpreadSlot]:
    """返回 ``ts`` 所在小时内的所有计划槽（按 ``at`` 升序）。

    ``ts`` 可以是该小时内的任意时刻；小时边界按 ``tz`` 的本地时间计算。
    """
    zone = _zone(tz)
    local = datetime.fromtimestamp(float(ts), zone)
    hour_start = local.replace(minute=0, second=0, microsecond=0)
    begin = hour_start.timestamp()
    end = begin + _SECONDS_PER_HOUR
    return [slot for slot in slots if begin <= slot.at < end]
