"""探活通道隔离（P1-a）测试：key 分道、抖动时刻表、到期查询。

覆盖：
    1. probe_key 前缀与空 host 校验
    2. probe_schedule 基本形（数量/升序/首项）
    3. 抖动存在性（同 seed 可复现、不同 seed 不同）
    4. 节拍模糊性（相邻间隔有界且非等差）
    5. 参数校验（count/interval/jitter）
    6. due_probes 到期查询
    7. Throttle 上探活 key 与业务 key 双向隔离
    8. attach_probe_throttle 返回 probe key 且不污染业务
    9. 纯函数性（传 seed 不扰动全局 random）
"""

from __future__ import annotations

import random
from itertools import pairwise

import pytest

from briefnexus.antiblock import (
    PROBE_KEY_PREFIX,
    Throttle,
    attach_probe_throttle,
    due_probes,
    probe_key,
    probe_schedule,
)

HOST = "zhipin.com"


# ----------------------------------------------------------------------
# 1. probe_key：前缀正确、空 host 抛 ValueError
# ----------------------------------------------------------------------


def test_probe_key_prefix():
    assert PROBE_KEY_PREFIX == "probe:"
    assert probe_key(HOST) == "probe:zhipin.com"
    # 探活 key 与业务 key 必须不同，这是通道隔离的前提
    assert probe_key(HOST) != HOST


@pytest.mark.parametrize("bad", ["", "   ", "\t\n"])
def test_probe_key_rejects_empty_host(bad):
    with pytest.raises(ValueError):
        probe_key(bad)


@pytest.mark.parametrize("bad", [None, 123])
def test_probe_key_rejects_non_string_host(bad):
    with pytest.raises(TypeError):
        probe_key(bad)


# ----------------------------------------------------------------------
# 2. probe_schedule 基本形
# ----------------------------------------------------------------------


def test_schedule_shape_count_sorted_positive():
    schedule = probe_schedule(count=10, interval_s=100.0, jitter_s=10.0, seed=1)

    assert len(schedule) == 10
    assert schedule == sorted(schedule)
    assert schedule[0] > 0
    assert all(offset > 0 for offset in schedule)
    # 默认参数也应是有限个正偏移
    default = probe_schedule(seed=1)
    assert len(default) == 24
    assert default == sorted(default)


# ----------------------------------------------------------------------
# 3. 抖动存在性：同 seed 可复现，不同 seed 不同
# ----------------------------------------------------------------------


def test_same_seed_reproduces_and_different_seed_differs():
    kwargs = {"count": 24, "interval_s": 1800.0, "jitter_s": 180.0}
    first = probe_schedule(seed=7, **kwargs)
    second = probe_schedule(seed=7, **kwargs)
    other = probe_schedule(seed=8, **kwargs)

    assert first == second
    assert first != other


# ----------------------------------------------------------------------
# 4. 节拍模糊性：没有严格等差（等差 = 机械节拍 = 风控信号）
# ----------------------------------------------------------------------


def test_gaps_are_bounded_and_not_arithmetic():
    interval, jitter = 1800.0, 180.0
    schedule = probe_schedule(count=24, interval_s=interval, jitter_s=jitter, seed=7)
    gaps = [right - left for left, right in pairwise(schedule)]

    for gap in gaps:
        assert interval - 2 * jitter - 1e-9 <= gap <= interval + 2 * jitter + 1e-9

    # 相邻间隔不能全部相同（否则就是整点打卡式的机械节拍）
    assert len({round(gap, 9) for gap in gaps}) > 1


# ----------------------------------------------------------------------
# 5. 参数校验
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"count": 0},
        {"count": -3},
        {"interval_s": 0.0},
        {"interval_s": -1.0},
        {"jitter_s": -0.1},
        # jitter 不能超过 interval / 2：抖动是模糊信号，不是乱跳
        {"interval_s": 100.0, "jitter_s": 50.01},
    ],
)
def test_schedule_rejects_bad_params(kwargs):
    with pytest.raises(ValueError):
        probe_schedule(**kwargs)


def test_schedule_allows_jitter_at_half_interval():
    """边界值 jitter == interval/2 合法（约束是 <=）。"""
    schedule = probe_schedule(count=5, interval_s=100.0, jitter_s=50.0, seed=3)
    assert len(schedule) == 5
    assert schedule == sorted(schedule)


# ----------------------------------------------------------------------
# 6. due_probes 到期查询
# ----------------------------------------------------------------------


def test_due_probes_empty_until_elapsed():
    schedule = [10.0, 20.0, 30.0, 40.0]

    assert due_probes(schedule, 0) == []
    assert due_probes(schedule, 9.999) == []
    assert due_probes(schedule, 10.0) == [10.0]


def test_due_probes_exactly_first_three():
    schedule = [10.0, 20.0, 30.0, 40.0]

    assert due_probes(schedule, 30.0) == [10.0, 20.0, 30.0]
    assert due_probes(schedule, 100.0) == schedule
    # 纯查询：不改动传入的时刻表
    assert schedule == [10.0, 20.0, 30.0, 40.0]


# ----------------------------------------------------------------------
# 7. 核心：同一个 Throttle 上探活 key / 业务 key 双向隔离
# ----------------------------------------------------------------------


def test_probe_penalty_does_not_affect_business():
    throttle = Throttle(min_interval=5.0)
    probe = probe_key(HOST)

    assert throttle.penalize(probe) == 2.0
    assert throttle.penalty_of(probe) == 2.0
    # 业务通道完全不受探活被罚影响
    assert throttle.penalty_of(HOST) == 1.0


def test_business_penalty_does_not_affect_probe():
    throttle = Throttle(min_interval=5.0)
    probe = probe_key(HOST)

    assert throttle.penalize(HOST) == 2.0
    assert throttle.penalty_of(HOST) == 2.0
    # 探活通道完全不受业务被罚影响
    assert throttle.penalty_of(probe) == 1.0


# ----------------------------------------------------------------------
# 8. attach_probe_throttle：显式落点 + 不污染业务
# ----------------------------------------------------------------------


def test_attach_returns_probe_key_and_isolates_business():
    throttle = Throttle(min_interval=5.0)

    probe = attach_probe_throttle(HOST, throttle, interval_s=1800.0)

    assert probe.startswith(PROBE_KEY_PREFIX)
    assert probe == probe_key(HOST)
    # 预置了探活频段（倍率 > 1），但业务 key 仍是 1.0
    assert throttle.penalty_of(probe) > 1.0
    assert throttle.penalty_of(HOST) == 1.0


def test_attach_is_idempotent():
    """重复 attach 不重复叠倍率（避免上线重启把探活拖成天级）。"""
    throttle = Throttle(min_interval=10.0)
    probe = attach_probe_throttle(HOST, throttle, interval_s=160.0)
    first = throttle.penalty_of(probe)

    attach_probe_throttle(HOST, throttle, interval_s=160.0)

    assert throttle.penalty_of(probe) == first


def test_attach_rejects_bad_interval():
    throttle = Throttle(min_interval=5.0)
    for bad in (0, -1.0):
        with pytest.raises(ValueError):
            attach_probe_throttle(HOST, throttle, interval_s=bad)


# ----------------------------------------------------------------------
# 9. 纯函数性：传 seed 不扰动全局 random
# ----------------------------------------------------------------------


def test_seeded_schedule_does_not_touch_global_random():
    random.seed(2024)
    expected = [random.random() for _ in range(3)]

    random.seed(2024)
    first = probe_schedule(count=8, interval_s=100.0, jitter_s=10.0, seed=11)
    second = probe_schedule(count=8, interval_s=100.0, jitter_s=10.0, seed=11)

    assert first == second
    # 传 seed 时用独立 Random 实例，全局序列一点没动
    assert [random.random() for _ in range(3)] == expected


def test_seed_none_uses_global_random():
    random.seed(99)
    first = probe_schedule(count=6, interval_s=100.0, jitter_s=10.0)
    random.seed(99)
    second = probe_schedule(count=6, interval_s=100.0, jitter_s=10.0)

    assert first == second
