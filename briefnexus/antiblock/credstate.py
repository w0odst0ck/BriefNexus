"""凭证状态机原语（纯函数）。

设计依据：凭证不是有无，是状态机。中间态 SUSPECT 最值钱——濒死
就降频，避免突然死的整批损失。每个状态绑定该做什么（动作）。

纯函数：不存状态、不持久化、不发请求——状态存取在应用层（RC 的
credentials 体系）。什么叫「异常」也由调用方用 streak 表达，本模块
不含站点知识。

用法::

    from briefnexus.antiblock import CredState, next_state, speed_of

    state = CredState.ACTIVE
    state = next_state(state, risk_streak=1)      # → SUSPECT（半速）
    state = next_state(state, risk_streak=3)      # → DEAD（暂停）
    state = next_state(state, renew_started=True)  # → RENEWING
    state = next_state(state, renew_succeeded=True)  # → ACTIVE
    wait = base_interval / speed_of(state)
"""
from __future__ import annotations

import enum
from typing import Any

# 蓝图阈值：连续多少次成功才回到 ACTIVE；连续多少次风险判死。
_RECOVER_STREAK = 3
_DEAD_STREAK = 3

# ``AntiblockMemory`` 的默认 risk_threshold：duck-typed 对象缺该属性时兜底
# （与 memory.py 的默认值保持一致，不要在这里另立语义）。
_DEFAULT_RISK_THRESHOLD = 3


class CredState(enum.Enum):
    """凭证的五种状态（对应设计蓝图状态表）。"""

    ACTIVE = "active"        # 正常采集（全速）
    SUSPECT = "suspect"      # 濒死：降频采集（半速）
    DEAD = "dead"            # 失效：暂停采集
    RENEWING = "renewing"    # 刷新中
    ABANDON = "abandon"      # 放弃：退出轮换池


def next_state(
    current: CredState,
    *,
    risk_streak: int = 0,
    success_streak: int = 0,
    expired: bool = False,
    renew_started: bool = False,
    renew_succeeded: bool | None = None,
    manual_abandon: bool = False,
) -> CredState:
    """根据观察信号推导下一个状态。纯函数、无副作用。

    转移规则（对应设计蓝图状态表）：

      ACTIVE  --risk_streak>=1-->     SUSPECT（首见异常即降级半速）
      SUSPECT --success_streak>=3-->  ACTIVE
      SUSPECT --risk_streak>=3-->     DEAD
      ACTIVE  --expired-->            DEAD
      任意    --expired 且不是 RENEWING/ABANDON--> DEAD
      DEAD    --renew_started-->      RENEWING
      RENEWING --renew_succeeded=True-->  ACTIVE
      RENEWING --renew_succeeded=False--> ABANDON
      任意    --manual_abandon-->     ABANDON

    注意：
    - expired 判定（时间比较）由调用方做，这里只收布尔
    - renew_succeeded=None 表示刷新尚未结束（维持 RENEWING）
    - 信号同时出现时的优先级：manual_abandon > renew 结论 > expired > streak 转移

    补充约定（上表未覆盖的边界，按「保守优先」定）：

    - ``renew_started`` 先于 ``expired``：同一拍里「检测到过期 + 立刻发起
      刷新」直接进 RENEWING，不必先落一次 DEAD（DEAD 只是可观测的中间态，
      不是必经之路）。
    - ``renew_succeeded`` 只在 ``current is RENEWING`` 时有意义；其它状态
      传来刷新结论会被忽略（刷新中才有结论）。
    - ``ABANDON`` 是终态：不接受 ``renew_started`` 复活，也不被 streak /
      expired 拉回；只有 ``manual_abandon`` 之外的显式流程（应用层新建
      凭证）能重新开始。
    - ``SUSPECT`` 上风险与恢复信号同时达标时风险侧优先——濒死判断宁可
      信其坏；``DEAD`` / ``RENEWING`` 不会被 streak 直接复活（DEAD 只能
      经刷新回到 ACTIVE）。
    """
    if not isinstance(current, CredState):
        raise TypeError("current 必须是 CredState")

    # 1. 人工放弃压过一切（包括刷新结论与终态）。
    if manual_abandon:
        return CredState.ABANDON

    # 2. 刷新结论：只在「刷新中」才有意义。
    if current is CredState.RENEWING and renew_succeeded is not None:
        return CredState.ACTIVE if renew_succeeded else CredState.ABANDON

    # 3. 开始刷新：ABANDON 是终态，不接受复活。
    if renew_started and current is not CredState.ABANDON:
        return CredState.RENEWING

    # 4. 过期：RENEWING（正在刷新）/ ABANDON（已离场）之外一律判死。
    if expired and current not in (CredState.RENEWING, CredState.ABANDON):
        return CredState.DEAD

    # 5. streak 转移：只对 ACTIVE / SUSPECT 有意义。
    if current is CredState.ACTIVE:
        # 首见异常即降级：哪怕 streak 已经很大，也先落半速观察。
        return CredState.SUSPECT if risk_streak >= 1 else CredState.ACTIVE

    if current is CredState.SUSPECT:
        # 风险侧优先：风险与恢复同时达标时按坏消息走。
        if risk_streak >= _DEAD_STREAK:
            return CredState.DEAD
        if success_streak >= _RECOVER_STREAK:
            return CredState.ACTIVE
        return CredState.SUSPECT

    # DEAD / RENEWING / ABANDON：streak 不能直接改变状态。
    return current


_SPEED_BY_STATE: dict[CredState, float] = {
    CredState.ACTIVE: 1.0,
    CredState.SUSPECT: 0.5,
    CredState.DEAD: 0.0,
    CredState.RENEWING: 0.0,
    CredState.ABANDON: 0.0,
}


def speed_of(state: CredState) -> float:
    """状态对应采集速度系数：ACTIVE=1.0 / SUSPECT=0.5 / 其余=0.0。

    调用方拿它乘自己的基础间隔（interval / speed = 实际等待）。
    speed=0 表示「暂停」——DEAD/RENEWING/ABANDON 不该发请求。
    """
    return _SPEED_BY_STATE.get(state, 0.0)


_ACTION_BY_STATE: dict[CredState, str] = {
    CredState.ACTIVE: "正常采集（全速）",
    CredState.SUSPECT: "降频采集（半速）+ 加密探活",
    CredState.DEAD: "暂停采集 + 触发刷新",
    CredState.RENEWING: "等待刷新完成",
    CredState.ABANDON: "人工介入",
}


def action_hint(state: CredState) -> str:
    """该状态下调用方该做什么（人话，供日志/UI 展示）：

    ACTIVE → 正常采集（全速）
    SUSPECT → 降频采集（半速）+ 加密探活
    DEAD → 暂停采集 + 触发刷新
    RENEWING → 等待刷新完成
    ABANDON → 人工介入
    """
    return _ACTION_BY_STATE.get(state, "未知状态：暂停采集（人工确认）")


def state_from_memory(
    mem: Any,
    key: str,
    *,
    expired: bool = False,
) -> CredState:
    """从 AntiblockMemory 的 streak 推导该 key 的凭证状态。

    用 P0-a 的阈值语义：risk_streak 达到 memory.risk_threshold →
    SUSPECT 已累计、DEAD 在望。具体映射：

      expired=True                          → DEAD
      penalty >= 2 且 risk_streak >= 1      → DEAD（风险已升档且仍在发生）
      penalty >= 2 或 risk_streak >= 1      → SUSPECT
      其余（含 memory 里没有该 key）        → ACTIVE

    ``mem`` 只读不写：优先调它的 ``risk_streak(key)``，没有该方法时退到
    ``get_state(key)["risk_streak"]``；缺 ``risk_threshold`` 时按
    ``AntiblockMemory`` 的默认值（3）处理。
    """
    if expired:
        return CredState.DEAD

    # 注意与 P0-a 防抖语义对齐：AntiblockMemory 的 risk_streak 在升档
    # （达到 risk_threshold）时会被清零重新累计，所以单看 streak 永远
    # 到不了 threshold——DEAD 判不出来（真实事故：连打 5 次 penalize
    # 后 streak 只有 2，状态机停在 SUSPECT）。
    # 正确判据 = streak（正在累计的风险）+ penalty（已升过的档）：
    #   penalty >= 2.0 且 streak >= 1 → 风险已确立且仍在发生 → DEAD
    #   penalty >= 2.0 且 streak == 0 → 升档后暂无新风险 → SUSPECT
    #   streak >= 1                   → 首见异常 → SUSPECT
    streak = _risk_streak_of(mem, key)
    penalty = _penalty_of(mem, key)
    if penalty >= 2.0:
        return CredState.DEAD if streak >= 1 else CredState.SUSPECT
    if streak >= 1:
        return CredState.SUSPECT
    return CredState.ACTIVE


def _as_streak(value: Any) -> int:
    """把读到的 streak 规整成非负整数；非法值（含 bool）回落到 0。"""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


def _risk_streak_of(mem: Any, key: str) -> int:
    """读 memory 里该 key 的连续风险次数（只读，不创建记录）。"""
    reader = getattr(mem, "risk_streak", None)
    if callable(reader):
        return _as_streak(reader(key))
    getter = getattr(mem, "get_state", None)
    if callable(getter):
        state = getter(key)
        if isinstance(state, dict):
            return _as_streak(state.get("risk_streak"))
    return 0


def _risk_threshold_of(mem: Any) -> int:
    """读 memory 的风险阈值；非法或缺失时用默认值兜底。"""
    threshold = getattr(mem, "risk_threshold", None)
    if (
        isinstance(threshold, int)
        and not isinstance(threshold, bool)
        and threshold >= 1
    ):
        return threshold
    return _DEFAULT_RISK_THRESHOLD

def _penalty_of(mem: Any, key: str) -> float:
    """从 memory 读该 key 的当前惩罚倍率（缺状态/key → 1.0）。"""
    getter = getattr(mem, "get_state", None)
    if not callable(getter):
        return 1.0
    try:
        state = getter(key)
    except Exception:
        return 1.0
    if not isinstance(state, dict):
        return 1.0
    raw = state.get("penalty")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return 1.0
