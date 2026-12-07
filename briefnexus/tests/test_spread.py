"""spread 时间摊平测试：容量、夜间、顺延、可复现、抖动、weight。"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest

from briefnexus.antiblock import SpreadSlot, SpreadTask, plan_spread, slots_for_hour

TZ = ZoneInfo("Asia/Shanghai")
# 固定起点，保证测试不依赖运行时的墙上时钟。
START = datetime(2026, 6, 1, 7, 0, tzinfo=TZ).timestamp()


def _local(slot: SpreadSlot) -> datetime:
    return datetime.fromtimestamp(slot.at, TZ)


def _hours(slot: SpreadSlot) -> float:
    local = _local(slot)
    return local.hour + local.minute / 60.0


def _tasks(count: int, weight: float = 1.0) -> list[SpreadTask]:
    return [SpreadTask(str(index), weight=weight) for index in range(count)]


def test_twelve_tasks_fit_one_day_window():
    slots = plan_spread(_tasks(12), start_at=START, seed=42)

    assert len(slots) == 12
    assert {slot.task_id for slot in slots} == {str(i) for i in range(12)}
    assert {_local(slot).date() for slot in slots} == {_local(slots[0]).date()}
    assert [slot.at for slot in slots] == sorted(slot.at for slot in slots)
    for slot in slots:
        assert 8.0 <= _hours(slot) < 23.0


def test_no_tasks_at_night():
    """任务跨多天时，夜间 23:00-08:00 也不能出现任务。"""
    slots = plan_spread(_tasks(40), per_hour=(1, 1), start_at=START, seed=7)

    assert {_local(slot).date() for slot in slots} >= {
        _local(slots[0]).date(),
        _local(slots[-1]).date(),
    }
    for slot in slots:
        assert 8.0 <= _hours(slot) < 23.0


def test_overflow_spills_to_next_day():
    """per_hour=(1,1) 每天 15 格容量；30 个任务 → 两天各 15 个。"""
    slots = plan_spread(_tasks(30), per_hour=(1, 1), start_at=START, seed=1)

    assert len(slots) == 30
    per_day = Counter(_local(slot).date() for slot in slots)
    days = sorted(per_day)
    assert len(days) == 2
    assert per_day[days[0]] == 15
    assert per_day[days[1]] == 15


def test_seed_makes_plan_reproducible():
    first = plan_spread(_tasks(12), start_at=START, seed=123)
    second = plan_spread(_tasks(12), start_at=START, seed=123)
    other = plan_spread(_tasks(12), start_at=START, seed=124)

    assert [(s.task_id, s.at) for s in first] == [(s.task_id, s.at) for s in second]
    assert [s.at for s in first] != [s.at for s in other]


def test_consecutive_slots_respect_jitter_lower_bound():
    slots = plan_spread(
        _tasks(30),
        per_hour=(1, 1),
        jitter_minutes=(2.0, 8.0),
        start_at=START,
        seed=5,
    )
    gaps = [b.at - a.at for a, b in pairwise(slots)]
    assert all(gap >= 2.0 * 60 - 1e-6 for gap in gaps)
    # 没有整点聚集：至少大部分时刻不是 :00。
    assert sum(1 for slot in slots if _local(slot).minute == 0) < len(slots) / 2


def test_weight_consumes_consecutive_slots():
    """weight=2 占两格：15 格/天最多排 7 个重任务，其余顺延次日。"""
    slots = plan_spread(_tasks(10, weight=2.0), per_hour=(1, 1), start_at=START, seed=3)

    assert len(slots) == 10
    per_day = Counter(_local(slot).date() for slot in slots)
    days = sorted(per_day)
    assert per_day[days[0]] == 7
    assert per_day[days[1]] == 3


def test_start_at_mid_window_skips_earlier_hours():
    late_start = datetime(2026, 6, 1, 20, 0, tzinfo=TZ).timestamp()
    slots = plan_spread(_tasks(12), per_hour=(1, 1), start_at=late_start, seed=9)

    first_day = [slot for slot in slots if _local(slot).date() == _local(slots[0]).date()]
    assert len(first_day) == 3  # 20:00、21:00、22:00 三个小时
    assert all(slot.at >= late_start for slot in first_day)


def test_empty_tasks_returns_empty_plan():
    assert plan_spread([]) == []


def test_slots_for_hour_returns_that_hour_only():
    slots = plan_spread(_tasks(12), start_at=START, seed=42)
    target = slots[3]
    bucket = slots_for_hour(slots, target.at)

    assert target in bucket
    assert all(_local(slot).hour == _local(target).hour for slot in bucket)
    # 用小时内的任意时刻查询结果一致。
    assert slots_for_hour(slots, target.at + 60) == bucket


@pytest.mark.parametrize(
    "kwargs",
    [
        {"window_start": "8点"},
        {"window_start": "08:00", "window_end": "08:00"},
        {"window_start": "23:00", "window_end": "08:00"},
        {"tz": "Not/AZone"},
        {"per_hour": (0, 0)},
        {"per_hour": (2, 1)},
        {"jitter_minutes": (8.0, 2.0)},
    ],
)
def test_invalid_parameters_raise(kwargs):
    with pytest.raises(ValueError):
        plan_spread(_tasks(1), start_at=START, **kwargs)


def test_non_positive_weight_raises():
    with pytest.raises(ValueError):
        plan_spread([SpreadTask("bad", weight=0)], start_at=START)
    with pytest.raises(ValueError):
        plan_spread([SpreadTask("bad", weight=-1)], start_at=START)


def test_slots_span_whole_window_not_crowded_at_start():
    """回归：任务不得全挤在窗口开头（实测曾全落 08-15，晚间空档）。"""
    slots = plan_spread(_tasks(12), start_at=START, seed=7)
    assert len(slots) == 12
    hours = [_local(slot).hour for slot in slots]
    assert max(hours) >= 19, f"最晚任务应落在傍晚之后，实际 {max(hours)} 点：{hours}"
    assert min(hours) <= 11, f"最早任务不应晚于上午，实际 {min(hours)} 点：{hours}"


def test_even_picks_covers_range():
    """_even_picks 抽样必须铺满下标区间。"""
    from briefnexus.antiblock.spread import _even_picks

    picks = _even_picks(22, 12)
    assert len(picks) == 12
    assert picks[0] <= 2
    assert picks[-1] >= 18
    assert picks == sorted(picks)
    assert _even_picks(5, 9) == list(range(5))
    assert _even_picks(5, 0) == []
