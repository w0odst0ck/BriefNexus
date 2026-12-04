"""AntiblockMemory 双边防抖（P0-a）测试：风险侧 streak + 渐进恢复。

覆盖点：
    - 单次风险不罚、连续 N 次风险升一档
    - 升档后 streak 清零、可再次累计升档
    - 恢复侧同样连续 M 次成功才降一档（下限 1.0）
    - 两侧 streak 独立、互相打断
    - record_risk 走防抖但仍逐条记录证据
    - 持久化往返 + 旧文件缺 risk_streak 字段兼容
    - threshold 校验、single_strike_mode 旧行为、Throttle 挂载联动
"""
from __future__ import annotations

import json

import pytest

from briefnexus.antiblock import AntiblockMemory, Throttle, attach_memory

# ----------------------------------------------------------------------
# 风险侧：单次不罚，连续 N 次升一档
# ----------------------------------------------------------------------


def test_single_risk_does_not_penalize():
    """默认模式下第一次风险只记 streak，penalty 保持不变。"""
    memory = AntiblockMemory()

    assert memory.penalize("k") == 1.0
    state = memory.get_state("k")
    assert state["penalty"] == 1.0
    assert state["risk_streak"] == 1
    assert state["success_streak"] == 0
    assert memory.risk_streak("k") == 1
    assert memory.success_streak("k") == 0


def test_consecutive_risk_upgrades_once_at_threshold():
    """连续 3 次风险：前两次不罚，第三次恰好升一档并清零 streak。"""
    memory = AntiblockMemory()

    assert [memory.penalize("k") for _ in range(3)] == [1.0, 1.0, 2.0]
    assert memory.risk_streak("k") == 0  # 升档后清零重新累计
    assert memory.get_state("k")["penalty"] == 2.0


def test_risk_streak_restarts_after_upgrade():
    """升档后新的 3 连击可以再升一档（2.0 → 4.0）。"""
    memory = AntiblockMemory()
    for _ in range(3):
        memory.penalize("k")
    assert memory.get_state("k")["penalty"] == 2.0

    assert memory.penalize("k") == 2.0  # streak=1
    assert memory.penalize("k") == 2.0  # streak=2
    assert memory.penalize("k") == 4.0  # streak=3 → 再升一档
    assert memory.risk_streak("k") == 0


def test_custom_risk_threshold_controls_tier():
    """risk_threshold 决定升档门槛（这里 5 次才升）。"""
    memory = AntiblockMemory(risk_threshold=5)

    assert [memory.penalize("k") for _ in range(4)] == [1.0, 1.0, 1.0, 1.0]
    assert memory.risk_streak("k") == 4
    assert memory.penalize("k") == 2.0
    assert memory.risk_streak("k") == 0


def test_risk_upgrades_are_capped_at_max_penalty():
    """反复升档不会突破惩罚上限（与 Throttle 共享 16.0）。"""
    memory = AntiblockMemory()
    for _ in range(15):  # 5 个 3 连击：2→4→8→16→16
        memory.penalize("k")
    assert memory.get_state("k")["penalty"] == 16.0


# ----------------------------------------------------------------------
# 恢复侧：连续 M 次成功才降一档
# ----------------------------------------------------------------------


def test_reward_requires_consecutive_successes():
    """连续 3 次成功：前两次不动，第三次降一档。"""
    memory = AntiblockMemory()
    for _ in range(3):
        memory.penalize("k")
    assert memory.get_state("k")["penalty"] == 2.0

    assert [memory.reward("k") for _ in range(3)] == [2.0, 2.0, 1.0]
    assert memory.success_streak("k") == 0  # 降档后清零重新累计
    assert memory.risk_streak("k") == 0


def test_reward_never_goes_below_one():
    """恢复侧有 1.0 下限，不会把倍率压到 1 以下。"""
    memory = AntiblockMemory(recover_threshold=1)

    assert memory.reward("k") == 1.0
    assert memory.reward("k") == 1.0
    assert memory.get_state("k")["penalty"] == 1.0


def test_custom_recover_threshold_controls_recovery():
    """recover_threshold 决定恢复门槛（这里 2 次成功即降档）。"""
    memory = AntiblockMemory(recover_threshold=2)
    for _ in range(3):
        memory.penalize("k")
    assert memory.get_state("k")["penalty"] == 2.0

    assert memory.reward("k") == 2.0
    assert memory.reward("k") == 1.0
    assert memory.success_streak("k") == 0


# ----------------------------------------------------------------------
# 两侧 streak 独立、互相打断
# ----------------------------------------------------------------------


def test_risk_and_success_streaks_are_independent():
    """风险打断成功连续性、成功打断风险连续性，互不串味。"""
    memory = AntiblockMemory(risk_threshold=3, recover_threshold=3)

    memory.penalize("k")
    memory.penalize("k")
    assert memory.risk_streak("k") == 2
    assert memory.success_streak("k") == 0

    memory.reward("k")  # 成功 → risk 清零
    assert memory.success_streak("k") == 1
    assert memory.risk_streak("k") == 0

    memory.penalize("k")  # 风险 → success 清零
    assert memory.risk_streak("k") == 1
    assert memory.success_streak("k") == 0


def test_record_risk_is_pure_evidence():
    """record_risk 只记证据：不动 streak、不清 success、不推惩罚。

    惩罚信号的唯一入口是 penalize——否则同一 429 被两条路径各记一次
    （Throttle 挂载的调用方默认就会 penalize + record_risk），阈值形同虚设。
    """
    memory = AntiblockMemory()
    memory.reward("k")
    memory.reward("k")
    assert memory.success_streak("k") == 2

    memory.record_risk("k", {"layer": "request", "status": 429})
    assert memory.success_streak("k") == 2, "证据不应打断成功连续性"
    assert memory.risk_streak("k") == 0, "证据不应累计风险 streak"
    assert memory.get_state("k")["penalty"] == 1.0
    assert len(memory.get_state("k")["risk_events"]) == 1, "证据照常记录"


def test_reward_breaks_risk_streak():
    """一次 reward 就把 risk_streak 清零。"""
    memory = AntiblockMemory()
    memory.penalize("k")
    memory.penalize("k")
    assert memory.risk_streak("k") == 2

    memory.reward("k")
    assert memory.risk_streak("k") == 0


# ----------------------------------------------------------------------
# record_risk：防抖但证据照记
# ----------------------------------------------------------------------


def test_record_risk_events_always_recorded_no_penalty():
    """连记 N 条风险证据也不升惩罚（惩罚入口只有 penalize）。"""
    memory = AntiblockMemory()

    for index in range(5):
        memory.record_risk("k", {"note": index})

    state = memory.get_state("k")
    assert state["penalty"] == 1.0, "证据不该推惩罚"
    assert [e["note"] for e in state["risk_events"]] == [0, 1, 2, 3, 4]


# ----------------------------------------------------------------------
# 查询接口 / 持久化 / 参数校验
# ----------------------------------------------------------------------


def test_streak_queries_and_get_state_expose_risk_streak():
    """查询接口对未知 key 返回 0；get_state 同时带两个 streak 字段。"""
    memory = AntiblockMemory()
    assert memory.risk_streak("missing") == 0
    assert memory.success_streak("missing") == 0

    memory.penalize("k")
    state = memory.get_state("k")
    assert state["risk_streak"] == 1
    assert state["success_streak"] == 0


def test_persistence_roundtrip_keeps_risk_streak(tmp_path):
    """risk_streak 落盘并在重启后延续（跨重启仍是同一串连续风险）。"""
    path = tmp_path / "m.json"
    memory = AntiblockMemory(str(path))

    memory.penalize("k")
    memory.penalize("k")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1  # 存储版本不变，格式向后兼容
    assert payload["keys"]["k"]["risk_streak"] == 2

    restarted = AntiblockMemory(str(path))
    assert restarted.risk_streak("k") == 2
    assert restarted.penalize("k") == 2.0  # 第 3 次才升档
    assert restarted.risk_streak("k") == 0


def test_old_file_without_risk_streak_loads_zero(tmp_path):
    """旧格式文件缺 risk_streak → 读成 0，不炸，其余字段照旧。"""
    path = tmp_path / "old.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "keys": {
                    "k": {
                        "penalty": 2.0,
                        "success_streak": 2,
                        "learned_interval": None,
                        "last_risk_at": None,
                        "risk_events": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    memory = AntiblockMemory(str(path))
    assert memory.risk_streak("k") == 0
    assert memory.success_streak("k") == 2
    assert memory.get_state("k")["penalty"] == 2.0
    assert memory.get_state("k")["risk_streak"] == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"risk_threshold": 0},
        {"risk_threshold": -1},
        {"recover_threshold": 0},
        {"recover_threshold": -3},
    ],
)
def test_thresholds_must_be_positive(kwargs):
    """threshold 必须 >= 1，否则构造期 ValueError。"""
    with pytest.raises(ValueError):
        AntiblockMemory(**kwargs)


def test_thresholds_reject_bool_and_non_int():
    """bool / 非整数不是合法 threshold（避免 True==1 这类隐式通过）。"""
    with pytest.raises(ValueError):
        AntiblockMemory(risk_threshold=True)
    with pytest.raises(ValueError):
        AntiblockMemory(recover_threshold=1.5)


def test_threshold_one_means_immediate_change():
    """threshold=1 是合法边界：每次信号都立即升/降一档。"""
    memory = AntiblockMemory(risk_threshold=1, recover_threshold=1)

    assert memory.penalize("k") == 2.0
    assert memory.risk_streak("k") == 0
    assert memory.reward("k") == 1.0
    assert memory.success_streak("k") == 0


# ----------------------------------------------------------------------
# single_strike_mode：旧行为
# ----------------------------------------------------------------------


def test_single_strike_mode_keeps_immediate_penalty():
    """single_strike_mode=True：一次风险立即 ×2，不累计 risk_streak。"""
    memory = AntiblockMemory(single_strike_mode=True)

    assert memory.penalize("k") == 2.0
    assert memory.risk_streak("k") == 0

    assert memory.reward("k") == 1.0
    assert memory.success_streak("k") == 1
    assert memory.risk_streak("k") == 0


def test_single_strike_mode_record_risk_only_records_evidence():
    """旧模式下 record_risk 不动惩罚、不动 streak（与旧版一致）。"""
    memory = AntiblockMemory(single_strike_mode=True)

    memory.record_risk("k", {"layer": "request", "status": 429})
    state = memory.get_state("k")
    assert state["penalty"] == 1.0
    assert state["risk_streak"] == 0
    assert state["success_streak"] == 0
    assert len(state["risk_events"]) == 1


# ----------------------------------------------------------------------
# Throttle 联动：挂载后以 memory 的防抖结果为准
# ----------------------------------------------------------------------


def test_throttle_follows_memory_debounce():
    """throttle.penalize 1 次仍是 1.0；累计 3 次才变 2.0。"""
    memory = AntiblockMemory()
    throttle = Throttle(min_interval=0.0, memory=memory)

    assert throttle.penalize("k") == 1.0
    assert memory.risk_streak("k") == 1
    assert throttle.penalize("k") == 1.0
    assert throttle.penalize("k") == 2.0
    assert throttle.penalty_of("k") == 2.0
    assert memory.get_state("k")["penalty"] == 2.0

    # 恢复侧同样跟随 memory 的连续成功门槛。
    assert throttle.reward("k") == 2.0
    assert throttle.reward("k") == 2.0
    assert throttle.reward("k") == 1.0
    assert memory.get_state("k")["penalty"] == 1.0


def test_attach_memory_wires_debounce_chain():
    """attach_memory 挂载后链路一致：Throttle 返回值 = memory 算出的 penalty。"""
    memory = AntiblockMemory()
    throttle = Throttle(min_interval=0.0)
    attach_memory(throttle, memory)

    assert throttle.penalize("k") == memory.get_state("k")["penalty"] == 1.0
    assert throttle.penalize("k") == 1.0
    assert throttle.penalize("k") == 2.0
    assert throttle.penalize("k") == 2.0
    assert throttle.penalize("k") == 2.0
    assert throttle.penalize("k") == 4.0
    assert memory.risk_streak("k") == 0

def test_record_risk_does_not_double_count():
    """同一 429 走 penalize + record_risk 两条路径，惩罚只升一档。

    历史坑：record_risk 也推 streak 时，Throttle 挂载 memory 的调用方
    （penalize 一次 + record_risk 记事件一次）会把 risk_threshold=3 实际
    变成 1.5 次就升档。
    """
    from briefnexus.antiblock import AntiblockMemory

    m = AntiblockMemory(path=None)          # risk_threshold=3
    for _ in range(3):
        m.penalize("k")                     # 惩罚信号
        m.record_risk("k", {"status": 429}) # 证据记录（不推动 streak）
    assert m.get_state("k")["penalty"] == 2.0, "双重计数了"
    assert len(m.get_state("k")["risk_events"]) == 3, "证据应照常记录"


def test_pending_factor_honored_on_threshold():
    """防抖模式下 factor 传入最新值在升档时生效，不被默默换成 2.0。"""
    from briefnexus.antiblock import AntiblockMemory

    m = AntiblockMemory(path=None)          # risk_threshold=3
    m.penalize("k", 4.0)                    # 前两次不升档，factor 记入 pending
    m.penalize("k", 4.0)
    v = m.penalize("k", 4.0)                # 第 3 次升档
    assert v == 4.0, f"factor 被忽略，期望 4.0 实际 {v}"
