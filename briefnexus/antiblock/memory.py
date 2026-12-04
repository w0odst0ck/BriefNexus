"""跨运行的反爬经验存储。

用途：
    「今天被 429 拦过，明天重启又从激进参数开始」的解法：把每个 key（通常是
    域名）的学习状态写进 JSON 文件，进程重启后还能读回来。本模块只负责存取，
    不判断「该给哪个 key 多长间隔」——那是调用方的策略。

用法::

    from briefnexus.antiblock import AntiblockMemory, Throttle, attach_memory

    memory = AntiblockMemory("/var/lib/app/antiblock.json")
    throttle = Throttle(min_interval=1.5)
    attach_memory(throttle, memory)

    throttle.penalize("example.com")      # 倍率会同步进 memory 并落盘
    throttle.reward("example.com")
    # record_risk 只记证据（进 risk_events 供复盘），不推动惩罚——
    # 惩罚信号已经由上面的 penalize 表达，同一事件别两条路径都调。
    memory.record_risk("example.com", {"layer": "request", "status": 429,
                                       "note": "已被 throttle.penalize 处理"})

设计取舍：
    - 站点无关：key 由调用方传入，本模块不知道它是域名还是别的什么。
    - 原子写：先写同目录临时文件再 ``os.replace``，进程半路挂掉不会留下半截
      JSON；损坏/缺失文件按空状态处理，绝不因为「记忆文件坏了」让采集起不来。
    - ``path=None`` 是纯内存模式，一个字节也不写，方便测试和一次性任务。
    - ``auto_save=True`` 时每次变更后自动落盘；自动落盘失败只吞 I/O 错误
      （记忆是增强不是命脉），显式 ``save()`` 则会把异常抛给调用方。
    - 双边防抖：默认连续 ``risk_threshold`` 次风险才升一档惩罚，连续
      ``recover_threshold`` 次成功才降一档；``single_strike_mode=True`` 退回
      「一次即罚」的旧语义（一次风险就 ×factor）。
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from briefnexus.antiblock.throttle import Throttle

# 存储格式版本：写入时带上，读到时只做宽松校验（未来可以按版本迁移）。
_STORAGE_VERSION = 1
# 与 Throttle 的默认惩罚上限保持一致，避免两处各有一套「天花板」。
# 惩罚上限与 Throttle._PENALTY_CAP 对齐（单一语义：不要两处各写一个数）
from briefnexus.antiblock.throttle import Throttle as _Throttle

_MAX_PENALTY = _Throttle._PENALTY_CAP


def _now_iso() -> str:
    """当前带时区的 ISO 时间（本地时区，精确到秒）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _empty_state() -> dict[str, Any]:
    """新建一个 key 的默认学习状态。"""
    return {
        "penalty": 1.0,
        "success_streak": 0,
        # 风险侧连续计数（旧文件没有这个字段 → 读成 0）。
        "risk_streak": 0,
        "learned_interval": None,
        "last_risk_at": None,
        "risk_events": [],
    }


def _is_number(value: Any) -> bool:
    """是否是可用的数字（排除 bool：``True`` 不是倍率）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _streak_value(raw: Any) -> int:
    """把读到的 streak 规整成非负整数；非法值（含 bool）回落到 0。"""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return 0


def _threshold_value(name: str, value: Any) -> int:
    """校验 threshold：必须是 >= 1 的整数，否则 ``ValueError``。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必须是 >= 1 的整数")
    return value


def _coerce_state(raw: dict[str, Any]) -> dict[str, Any]:
    """把文件里读到的状态规整成合法结构；非法字段回落到默认值。"""
    state = _empty_state()
    penalty = raw.get("penalty")
    if _is_number(penalty):
        state["penalty"] = min(max(float(penalty), 1.0), _MAX_PENALTY)
    state["success_streak"] = _streak_value(raw.get("success_streak"))
    state["risk_streak"] = _streak_value(raw.get("risk_streak"))
    learned = raw.get("learned_interval")
    if _is_number(learned):
        state["learned_interval"] = float(learned)
    last = raw.get("last_risk_at")
    if isinstance(last, str):
        state["last_risk_at"] = last
    events = raw.get("risk_events")
    if isinstance(events, list):
        state["risk_events"] = [
            copy.deepcopy(event) for event in events if isinstance(event, dict)
        ]
    return state


class AntiblockMemory:
    """跨运行的反爬经验存储。

    存储粒度是「节流 key」（通常是域名），值是该 key 的学习状态。
    站点无关：key 由调用方传入，本模块不知道也不猜测 key 的含义。
    """

    def __init__(
        self,
        path: str | None = None,
        max_events_per_key: int = 200,
        auto_save: bool = True,
        risk_threshold: int = 3,
        recover_threshold: int = 3,
        single_strike_mode: bool = False,
    ):
        """``path=None`` → 纯内存模式（不读写任何文件）。

        ``path`` 非空时构造期会自动 ``load()``（模拟重启只需重新构造）；
        父目录不存在会在首次落盘时创建。

        ``risk_threshold``：连续多少次风险信号才升一档惩罚（默认 3）。
        ``recover_threshold``：连续多少次成功才降一档惩罚（默认 3）。
        ``single_strike_mode=True``：退回旧行为——一次风险立即 ×factor，
        一次成功立即 ×factor，不经过连续计数门槛（默认 False 走双边防抖）。
        """
        if max_events_per_key < 0:
            raise ValueError("max_events_per_key 不能为负")
        risk_threshold = _threshold_value("risk_threshold", risk_threshold)
        recover_threshold = _threshold_value("recover_threshold", recover_threshold)

        self.path = path
        self.max_events_per_key = int(max_events_per_key)
        self.auto_save = bool(auto_save)
        self.risk_threshold = risk_threshold
        self.recover_threshold = recover_threshold
        self.single_strike_mode = bool(single_strike_mode)

        # RLock：变更方法持锁后会调用 save()，save() 还要再拿一次锁。
        self._lock = threading.RLock()
        self._keys: dict[str, dict[str, Any]] = {}

        if path is not None:
            self.load()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    # 防抖中间态字段：对外 API（get_state）不暴露，落盘保留（重启后
    # 继续累计要用）。
    _INTERNAL_FIELDS = frozenset({"pending_risk_factor"})

    def forget(self, key: str) -> bool:
        """删除该 key 的学习状态（人工确认「它其实没问题」时用）。

        没有记忆的 key 视为已忘记，返回 ``False``；删除成功后按
        ``auto_save`` 设置决定是否落盘。
        """
        with self._lock:
            if self._keys.pop(key, None) is None:
                return False
            if self.auto_save:
                self._save_locked()
            return True

    def forget_many(self, keys: list[str]) -> int:
        """批量删除：**一次**删除、**一次**落盘，返回实际删除条数。

        比循环调用 ``forget()`` 好：后者每次都 save，I/O 放大且中途失败会
        留下半清除状态。
        """
        with self._lock:
            removed = 0
            for key in keys:
                if self._keys.pop(key, None) is not None:
                    removed += 1
            if removed and self.auto_save:
                self._save_locked()
            return removed

    def get_state(self, key: str) -> dict:
        """读该 key 的学习状态。不存在返回 ``{}``（返回的是深拷贝）。

        防抖中间态（如 pending factor）不出现在返回里——那是实现细节。
        """
        with self._lock:
            state = self._keys.get(key)
            if state is None:
                return {}
            public = {k: v for k, v in state.items() if k not in self._INTERNAL_FIELDS}
            return copy.deepcopy(public)

    def keys(self) -> list[str]:
        """当前有记录的 key 列表（快照，按插入顺序）。"""
        with self._lock:
            return list(self._keys)

    def risk_streak(self, key: str) -> int:
        """当前连续风险次数（未记录 / 旧文件缺字段 → 0）。"""
        with self._lock:
            state = self._keys.get(key)
            return 0 if state is None else _streak_value(state.get("risk_streak"))

    def success_streak(self, key: str) -> int:
        """当前连续成功次数（未记录 → 0）。"""
        with self._lock:
            state = self._keys.get(key)
            return 0 if state is None else _streak_value(state.get("success_streak"))

    def states(self) -> dict[str, dict]:
        """所有 key 的状态快照（深拷贝），方便批量同步。"""
        with self._lock:
            return {key: copy.deepcopy(state) for key, state in self._keys.items()}

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def record_risk(self, key: str, event: dict) -> None:
        """记录一次风控事件（追加）。event 由调用方构造，本模块原样存。

        事件里若带数值字段 ``interval``，会顺手作为该 key 的最新
        ``learned_interval`` 记下；事件本身不做任何改写。

        默认（双边防抖）模式下这也是一次风险信号：``risk_streak`` 累计到
        ``risk_threshold`` 才升一档惩罚（×2），随后 streak 清零重新累计。
        ``single_strike_mode=True`` 时与旧版一致：只记证据，不动惩罚和两个
        streak（事件是证据，不是惩罚）。

        注意：``record_risk`` 与 ``penalize`` 都算风险信号、共享同一个
        ``risk_streak``。同一次异常只应走其中一条路径，两条都调会把它记两次。
        """
        if not isinstance(event, dict):
            raise TypeError("event 必须是 dict")
        # 先验可序列化：不可 JSON 化的 event（datetime/set/任意对象）拒收，
        # 否则会在 save 时炸 TypeError 拖死采集主流程。
        try:
            json.dumps(event, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"event 不可 JSON 序列化：{exc}") from exc

        with self._lock:
            state = self._record_locked(key)
            events = state["risk_events"]
            events.append(copy.deepcopy(event))
            limit = self.max_events_per_key
            if limit <= 0:
                events.clear()
            elif len(events) > limit:
                # 丢弃最旧的，防止无限膨胀。
                del events[: len(events) - limit]

            state["last_risk_at"] = _now_iso()
            interval = event.get("interval")
            if _is_number(interval):
                state["learned_interval"] = float(interval)
            # record_risk 只记证据（事件日志），**不推动风险 streak**：
            # 惩罚信号走 penalize（Throttle 挂载后自动同步）。若这里也累计，
            # 同一次 429 被 penalize + record_risk 各记一次，惩罚升级快一倍。
            self._autosave_locked()

    def penalize(self, key: str, factor: float = 2.0) -> float:
        """通知 memory：该 key 被惩罚。返回新的惩罚倍率。

        ``single_strike_mode=True``：一次即乘（旧行为）。
        默认：风险侧防抖，连续 ``risk_threshold`` 次风险信号才升一档。
        防抖模式下 ``factor`` 被**记入待生效值**：达到阈值那一档用最新
        传入的 factor（而非默默回退到 2.0）。
        """
        if factor <= 0:
            raise ValueError("factor 必须为正")
        with self._lock:
            state = self._record_locked(key)
            if self.single_strike_mode:
                state["penalty"] = min(float(state["penalty"]) * factor, _MAX_PENALTY)
                state["success_streak"] = 0
            else:
                self._push_risk_locked(state, factor)
            state["last_risk_at"] = _now_iso()
            self._autosave_locked()
            return state["penalty"]

    def reward(self, key: str, factor: float = 0.5) -> float:
        """通知 memory：该 key 连续成功。返回新的惩罚倍率。

        ``single_strike_mode=True``：一次即乘（旧行为）。
        默认：恢复侧防抖，连续 ``recover_threshold`` 次成功才降一档
        （下限 1.0）。
        """
        if factor <= 0:
            raise ValueError("factor 必须为正")
        with self._lock:
            state = self._record_locked(key)
            if self.single_strike_mode:
                state["penalty"] = max(float(state["penalty"]) * factor, 1.0)
                state["success_streak"] = int(state["success_streak"]) + 1
            else:
                self._push_reward_locked(state, factor)
            self._autosave_locked()
            return state["penalty"]

    # ------------------------------------------------------------------
    # 落盘 / 恢复
    # ------------------------------------------------------------------

    def save(self) -> None:
        """落盘（原子写：临时文件 + ``os.replace``）。"""
        with self._lock:
            self._save_locked()

    def _save_locked(self) -> None:
        """落盘的实现体；调用方必须已持有 ``_lock``。

        存在的理由：save() 会拿锁，而持锁路径（如 forget）再调
        save() 会死锁（普通 Lock 不可重入）——这些路径改用本方法。
        """
        if self.path is None:
            return
        payload = {
            "version": _STORAGE_VERSION,
            "keys": copy.deepcopy(self._keys),
        }
        self._write_atomic(payload)

    def load(self) -> None:
        """从文件恢复（文件不存在/损坏 → 空状态，不抛异常）。"""
        with self._lock:
            if self.path is None:
                return
            try:
                with open(self.path, encoding="utf-8") as handle:
                    payload = json.load(handle)
            except (OSError, ValueError, TypeError):
                self._keys = {}
                return

            raw_keys = payload.get("keys") if isinstance(payload, dict) else None
            if not isinstance(raw_keys, dict):
                self._keys = {}
                return

            restored: dict[str, dict[str, Any]] = {}
            for key, value in raw_keys.items():
                if isinstance(key, str) and isinstance(value, dict):
                    restored[key] = _coerce_state(value)
            self._keys = restored

    # ------------------------------------------------------------------
    # 内部工具（调用方必须持有 _lock）
    # ------------------------------------------------------------------

    def _record_locked(self, key: str) -> dict[str, Any]:
        """取（或创建）key 的状态；调用方必须已持有 _lock。"""
        state = self._keys.get(key)
        if state is None:
            state = _empty_state()
            self._keys[key] = state
        return state

    def _push_risk_locked(
        self, state: dict[str, Any], factor: float = 2.0
    ) -> float:
        """风险信号：累计 ``risk_streak``，达到阈值才升一档。调用方持锁。

        任何风险信号都会打断成功连续性（``success_streak`` 清零），这样两侧
        streak 各自独立、互不干扰。返回当前惩罚倍率。
        """
        state["success_streak"] = 0
        streak = _streak_value(state.get("risk_streak")) + 1
        if streak >= self.risk_threshold:
            # 升档用调用方最新传入的 factor（存 pending，避免前几次的
            # factor 被默默丢弃）：防抖模式下 factor 只在升档那一次生效。
            effective = float(state.get("pending_risk_factor") or factor)
            state["penalty"] = min(float(state["penalty"]) * effective, _MAX_PENALTY)
            # 清零后重新累计：下一个 threshold 次风险才会再升一档。
            streak = 0
            state.pop("pending_risk_factor", None)
        else:
            state["pending_risk_factor"] = factor
        state["risk_streak"] = streak
        return float(state["penalty"])

    def _push_reward_locked(
        self, state: dict[str, Any], factor: float = 0.5
    ) -> float:
        """成功信号：累计 ``success_streak``，达到阈值才降一档。调用方持锁。

        任何成功信号都会打断风险连续性（``risk_streak`` 清零）。返回当前
        惩罚倍率。
        """
        state["risk_streak"] = 0
        streak = _streak_value(state.get("success_streak")) + 1
        if streak >= self.recover_threshold:
            state["penalty"] = max(float(state["penalty"]) * factor, 1.0)
            # 清零后重新累计：下一个 recover_threshold 次成功才会再降一档。
            streak = 0
        state["success_streak"] = streak
        return float(state["penalty"])

    def _set_penalty(self, key: str, value: float) -> float:
        """直接设置惩罚倍率（供 Throttle 同步上限用）。返回最终值。"""
        with self._lock:
            state = self._record_locked(key)
            state["penalty"] = min(max(float(value), 1.0), _MAX_PENALTY)
            self._autosave_locked()
            return state["penalty"]

    def _autosave_locked(self) -> None:
        """自动落盘；I/O 与序列化失败都不打断调用方（显式 save 才抛异常）。

        只接 OSError 是不够的：event 里混入不可 JSON 化的值（datetime/set/
        任意对象）时 save() 抛 TypeError，会把采集主流程炸掉——违反
        「坏记忆不能拖死采集」的底线。
        """
        if not self.auto_save:
            return
        try:
            self.save()
        except (OSError, TypeError, ValueError):
            pass

    def _write_atomic(self, payload: dict[str, Any]) -> None:
        """同目录临时文件 + fsync + ``os.replace``；调用方已持有 _lock。"""
        target = os.path.abspath(self.path or "")
        directory = os.path.dirname(target) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".antiblock-", suffix=".tmp", dir=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise


def attach_memory(throttle: Throttle, memory: AntiblockMemory) -> None:
    """把 memory 挂到 throttle 上：penalize/reward 时自动同步。

    挂载时会把 memory 里已学习到的惩罚倍率播种到 throttle，所以重启后第一次
    ``wait()`` 就按上次的退让程度节流，而不是从头再来。
    """
    throttle._attach_memory(memory)
