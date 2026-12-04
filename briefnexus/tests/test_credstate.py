"""凭证状态机原语（P0-b）测试：五态 + 纯函数转移规则。

覆盖蓝图状态图的每一条边：

    ACTIVE  --risk_streak>=1-->     SUSPECT
    SUSPECT --success_streak>=3-->  ACTIVE
    SUSPECT --risk_streak>=3-->     DEAD
    ACTIVE  --expired-->            DEAD
    任意    --expired-->            DEAD（RENEWING/ABANDON 除外）
    DEAD    --renew_started-->      RENEWING
    RENEWING --renew_succeeded=True-->  ACTIVE
    RENEWING --renew_succeeded=False--> ABANDON
    任意    --manual_abandon-->     ABANDON

外加：信号优先级、speed_of 三档、action_hint 五态、state_from_memory
四映射、纯函数性（同输入同结果且不改变 memory）。
"""
from __future__ import annotations

import pytest

from briefnexus.antiblock import (
    AntiblockMemory,
    CredState,
    action_hint,
    next_state,
    speed_of,
    state_from_memory,
)

# ----------------------------------------------------------------------
# 状态图：五态枚举与每一条边
# ----------------------------------------------------------------------


def test_five_states_with_distinct_values():
    """状态机是五态，不是布尔。"""
    assert len(CredState) == 5
    names = {state.name for state in CredState}
    assert names == {"ACTIVE", "SUSPECT", "DEAD", "RENEWING", "ABANDON"}
    assert len({state.value for state in CredState}) == 5


def test_active_to_suspect_on_first_risk():
    """ACTIVE →(risk_streak=1) SUSPECT：首见异常即降级半速。"""
    assert next_state(CredState.ACTIVE, risk_streak=1) is CredState.SUSPECT


def test_suspect_to_active_after_three_successes():
    """SUSPECT →(success_streak=3) ACTIVE：连续正常才恢复全速。"""
    assert next_state(CredState.SUSPECT, success_streak=3) is CredState.ACTIVE


def test_suspect_to_dead_after_three_risks():
    """SUSPECT →(risk_streak=3) DEAD：连续异常判死。"""
    assert next_state(CredState.SUSPECT, risk_streak=3) is CredState.DEAD


def test_active_to_dead_when_expired():
    """ACTIVE →(expired) DEAD：过期直接判死，不经 SUSPECT。"""
    assert next_state(CredState.ACTIVE, expired=True) is CredState.DEAD


def test_dead_to_renewing_on_renew_started():
    """DEAD →(renew_started) RENEWING。"""
    assert next_state(CredState.DEAD, renew_started=True) is CredState.RENEWING


def test_renewing_to_active_on_renew_success():
    """RENEWING →(renew_succeeded=True) ACTIVE。"""
    assert (
        next_state(CredState.RENEWING, renew_succeeded=True) is CredState.ACTIVE
    )


def test_renewing_to_abandon_on_renew_failure():
    """RENEWING →(renew_succeeded=False) ABANDON。"""
    assert (
        next_state(CredState.RENEWING, renew_succeeded=False)
        is CredState.ABANDON
    )


# ----------------------------------------------------------------------
# 人工放弃：压过一切
# ----------------------------------------------------------------------


def test_manual_abandon_from_active():
    assert next_state(CredState.ACTIVE, manual_abandon=True) is CredState.ABANDON


def test_manual_abandon_from_suspect():
    assert next_state(CredState.SUSPECT, manual_abandon=True) is CredState.ABANDON


def test_manual_abandon_from_dead():
    assert next_state(CredState.DEAD, manual_abandon=True) is CredState.ABANDON


def test_manual_abandon_from_renewing_and_abandon():
    """刷新中/已放弃也接受人工放弃（幂等）。"""
    assert (
        next_state(CredState.RENEWING, manual_abandon=True) is CredState.ABANDON
    )
    assert (
        next_state(CredState.ABANDON, manual_abandon=True) is CredState.ABANDON
    )


def test_manual_abandon_overrides_every_signal():
    """manual_abandon 压过刷新结论、过期与 streak。"""
    assert (
        next_state(
            CredState.RENEWING,
            renew_succeeded=True,
            expired=True,
            risk_streak=3,
            manual_abandon=True,
        )
        is CredState.ABANDON
    )


# ----------------------------------------------------------------------
# 刷新未完成 / 信号优先级
# ----------------------------------------------------------------------


def test_renew_succeeded_none_keeps_renewing():
    """renew_succeeded=None 表示刷新尚未结束：维持 RENEWING。"""
    assert next_state(CredState.RENEWING) is CredState.RENEWING
    assert (
        next_state(CredState.RENEWING, renew_succeeded=None, risk_streak=3)
        is CredState.RENEWING
    )


def test_expired_beats_risk_streak():
    """expired 与 risk_streak 同时出现 → 按 expired 走 DEAD。"""
    assert (
        next_state(CredState.ACTIVE, expired=True, risk_streak=3)
        is CredState.DEAD
    )
    assert (
        next_state(CredState.SUSPECT, expired=True, risk_streak=1)
        is CredState.DEAD
    )


def test_expired_from_any_state_but_renewing_and_abandon():
    """任意（非 RENEWING/ABANDON）--expired--> DEAD。"""
    for state in (CredState.ACTIVE, CredState.SUSPECT, CredState.DEAD):
        assert next_state(state, expired=True) is CredState.DEAD
    assert next_state(CredState.RENEWING, expired=True) is CredState.RENEWING
    assert next_state(CredState.ABANDON, expired=True) is CredState.ABANDON


def test_renew_conclusion_beats_expired():
    """刷新结论优先于过期：刷新成功 → ACTIVE，失败 → ABANDON。"""
    assert (
        next_state(CredState.RENEWING, expired=True, renew_succeeded=True)
        is CredState.ACTIVE
    )
    assert (
        next_state(CredState.RENEWING, expired=True, renew_succeeded=False)
        is CredState.ABANDON
    )


def test_renew_started_before_expired_reaches_renewing():
    """一拍内「过期 + 立即刷新」直接进 RENEWING（不必先落 DEAD）。"""
    assert (
        next_state(CredState.ACTIVE, expired=True, renew_started=True)
        is CredState.RENEWING
    )


# ----------------------------------------------------------------------
# 静止与终态
# ----------------------------------------------------------------------


def test_no_signal_keeps_current_state():
    """无信号时状态不变（纯函数不自己找异常）。"""
    for state in CredState:
        assert next_state(state) is state


def test_suspect_stays_below_thresholds():
    """SUSPECT 上未达阈值（risk<3 且 success<3）保持 SUSPECT。"""
    assert next_state(CredState.SUSPECT, risk_streak=2) is CredState.SUSPECT
    assert next_state(CredState.SUSPECT, success_streak=2) is CredState.SUSPECT


def test_risk_wins_over_success_on_suspect():
    """风险与恢复同时达标时风险侧优先（濒死判断宁可信其坏）。"""
    assert (
        next_state(CredState.SUSPECT, risk_streak=3, success_streak=3)
        is CredState.DEAD
    )


def test_dead_is_not_revived_by_streaks():
    """DEAD 不会被 streak 直接复活，只能经刷新回 ACTIVE。"""
    assert next_state(CredState.DEAD, success_streak=99) is CredState.DEAD
    assert next_state(CredState.DEAD, risk_streak=99) is CredState.DEAD


def test_abandon_is_terminal():
    """ABANDON 是终态：renew_started / expired / streak 都拉不回来。"""
    assert next_state(CredState.ABANDON, renew_started=True) is CredState.ABANDON
    assert next_state(CredState.ABANDON, expired=True) is CredState.ABANDON
    assert (
        next_state(CredState.ABANDON, success_streak=99) is CredState.ABANDON
    )


def test_next_state_rejects_non_state():
    """传错类型要立刻炸，而不是默默推出一个假状态。"""
    with pytest.raises(TypeError):
        next_state("active")  # type: ignore[arg-type]


# ----------------------------------------------------------------------
# speed_of：1.0 / 0.5 / 0.0 三档
# ----------------------------------------------------------------------


def test_speed_full_half_and_paused():
    """speed_of：ACTIVE=1.0 / SUSPECT=0.5 / 其余=0.0。"""
    assert speed_of(CredState.ACTIVE) == 1.0
    assert speed_of(CredState.SUSPECT) == 0.5
    assert speed_of(CredState.DEAD) == 0.0
    assert speed_of(CredState.RENEWING) == 0.0
    assert speed_of(CredState.ABANDON) == 0.0


def test_speed_multiplies_caller_interval():
    """调用方语义：interval / speed = 实际等待；speed=0 表示暂停。"""
    base = 10.0
    assert base / speed_of(CredState.ACTIVE) == 10.0
    assert base / speed_of(CredState.SUSPECT) == 20.0
    assert speed_of(CredState.DEAD) == 0.0  # 0 → 调用方不除，直接暂停


# ----------------------------------------------------------------------
# action_hint：五个状态都有非空返回
# ----------------------------------------------------------------------


def test_action_hint_non_empty_for_all_states():
    """每个状态都绑定一句「该做什么」，且五句互不相同。"""
    hints = {state: action_hint(state) for state in CredState}
    for state, hint in hints.items():
        assert isinstance(hint, str)
        assert hint.strip(), f"{state} 缺少动作提示"
    assert len(set(hints.values())) == 5


def test_action_hint_matches_blueprint():
    """蓝图里写死的动作文案。"""
    assert action_hint(CredState.ACTIVE) == "正常采集（全速）"
    assert action_hint(CredState.SUSPECT) == "降频采集（半速）+ 加密探活"
    assert action_hint(CredState.DEAD) == "暂停采集 + 触发刷新"
    assert action_hint(CredState.RENEWING) == "等待刷新完成"
    assert action_hint(CredState.ABANDON) == "人工介入"


# ----------------------------------------------------------------------
# state_from_memory：四种映射
# ----------------------------------------------------------------------


def test_state_from_memory_expired_is_dead():
    memory = AntiblockMemory()
    assert state_from_memory(memory, "k", expired=True) is CredState.DEAD


def test_state_from_memory_streak_at_threshold_is_dead():
    """penalty 已升档 + streak 仍在累计 → DEAD。

    判据修正后：AntiblockMemory 升档即清零 streak（P0-a 防抖语义），
    单看 streak 到不了 threshold；DEAD = penalty>=2 且 streak>=1。
    """

    class _Mem:
        risk_threshold = 3

        def risk_streak(self, key: str) -> int:
            return 2 if key == "k" else 0

        def get_state(self, key: str) -> dict:
            return {"penalty": 2.0} if key == "k" else {}

    assert state_from_memory(_Mem(), "k") is CredState.DEAD


def test_state_from_memory_nonzero_streak_is_suspect():
    """未达阈值的连续风险 → SUSPECT。"""
    memory = AntiblockMemory()
    memory.penalize("k")
    assert memory.risk_streak("k") == 1
    assert state_from_memory(memory, "k") is CredState.SUSPECT


def test_state_from_memory_clean_or_unknown_is_active():
    """streak=0 或 memory 里没有该 key → ACTIVE。"""
    memory = AntiblockMemory()
    assert state_from_memory(memory, "missing") is CredState.ACTIVE
    memory.reward("k")
    assert memory.risk_streak("k") == 0
    assert state_from_memory(memory, "k") is CredState.ACTIVE


def test_state_from_memory_penalty_without_streak_is_suspect():
    """升档后暂无新风险（streak=0）→ SUSPECT 而非 DEAD。

    风险已确立（penalty=2.0）但已停止发生——降频观察，不判死。
    """

    class _Mem:
        def risk_streak(self, key: str) -> int:
            return 0

        def get_state(self, key: str) -> dict:
            return {"penalty": 2.0}

    assert state_from_memory(_Mem(), "k") is CredState.SUSPECT


def test_state_from_memory_falls_back_to_get_state():
    """只提供 get_state 的 duck-typed memory 也能读（penalty/streak 组合判据）。"""

    class _Mem:
        def __init__(self, streak: int, penalty: float = 1.0):
            self._streak = streak
            self._penalty = penalty

        def get_state(self, key: str) -> dict:
            return {"risk_streak": self._streak, "penalty": self._penalty}

    assert state_from_memory(_Mem(0), "k") is CredState.ACTIVE
    assert state_from_memory(_Mem(1), "k") is CredState.SUSPECT
    # 新判据：penalty>=2 且 streak>=1 → DEAD
    assert state_from_memory(_Mem(2, penalty=2.0), "k") is CredState.DEAD
    # penalty>=2 但 streak=0 → SUSPECT（升档后暂无新风险）
    assert state_from_memory(_Mem(0, penalty=2.0), "k") is CredState.SUSPECT


# ----------------------------------------------------------------------
# 纯函数性：同输入同结果，且不改变 memory
# ----------------------------------------------------------------------


def test_next_state_is_pure():
    """同一输入调用两次结果一致。"""
    kwargs = {"risk_streak": 2, "success_streak": 1, "expired": False}
    first = next_state(CredState.SUSPECT, **kwargs)
    second = next_state(CredState.SUSPECT, **kwargs)
    assert first is second is CredState.SUSPECT


def test_state_from_memory_does_not_mutate_memory():
    """推导状态只读：不建 key、不改 streak、不推动惩罚。"""
    memory = AntiblockMemory()
    memory.penalize("k")
    before_states = memory.states()
    before_penalty = memory.get_state("k")["penalty"]

    state_from_memory(memory, "k")
    state_from_memory(memory, "never-seen")

    assert memory.states() == before_states
    assert memory.get_state("k")["penalty"] == before_penalty
    assert memory.get_state("never-seen") == {}


def test_state_from_memory_consistent_results():
    """同一 memory 状态反复推导，结果稳定。"""
    memory = AntiblockMemory()
    memory.penalize("k")
    assert state_from_memory(memory, "k") is state_from_memory(memory, "k")


# ----------------------------------------------------------------------
# 端到端：按蓝图走一遍生命周期（验收脚本的 pytest 版本）
# ----------------------------------------------------------------------


def test_lifecycle_walk():
    state = CredState.ACTIVE
    state = next_state(state, risk_streak=1)
    assert state is CredState.SUSPECT
    state = next_state(state, risk_streak=3)
    assert state is CredState.DEAD
    state = next_state(state, renew_started=True)
    assert state is CredState.RENEWING
    state = next_state(state, renew_succeeded=True)
    assert state is CredState.ACTIVE
    assert speed_of(state) == 1.0

def test_state_from_memory_dead_requires_penalty_and_streak():
    """DEAD 判据 = penalty 已升档 + streak 仍在累计。

    历史 bug：只看 risk_streak >= threshold，但 AntiblockMemory 升档时
    会清零 streak 重新累计——streak 永远到不了 threshold，DEAD 判不出来
    （连打 5 次 penalize 停在 SUSPECT）。
    """
    from briefnexus.antiblock import AntiblockMemory, CredState, state_from_memory

    mem = AntiblockMemory(path=None)
    for _ in range(5):                  # 升一档（penalty 2.0），streak=2
        mem.penalize("k")
    assert state_from_memory(mem, "k") is CredState.DEAD

    mem.reward("k")                     # streak 清零 → SUSPECT（升档后暂无新风险）
    assert state_from_memory(mem, "k") is CredState.SUSPECT

    mem2 = AntiblockMemory(path=None)
    mem2.penalize("k")                  # 首见异常 → SUSPECT
    assert state_from_memory(mem2, "k") is CredState.SUSPECT

    assert state_from_memory(AntiblockMemory(path=None), "unknown") is CredState.ACTIVE
