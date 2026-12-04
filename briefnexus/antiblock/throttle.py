"""按 key 隔离的请求节流器。

用途：
    把「同一站点两次请求之间至少隔多久」从各采集器里抽出来，做成可复用机制。
    key 通常取域名——BOSS 和闲鱼同时跑时，各自计时互不影响。

用法::

    from briefnexus.antiblock import Throttle

    throttle = Throttle(min_interval=1.5, jitter=0.8)
    throttle.wait("example.com")
    sess.get(url)
    throttle.wait("example.com")   # 距上一次至少 1.5s，另加 0~0.8s 抖动

设计取舍：
    - 时间用 ``time.monotonic()``：墙上时钟被 NTP 回拨时，monotonic 不会让节流
      窗口突然变长或失效。
    - ``wait()`` 先在锁内「预订时间槽」再睡眠，而不是「睡完再记录」。否则并发
      线程会算出相同的等待时间、同时醒来、同时打过去，节流在并发下形同虚设。
    - 每个 key 的首次请求不等待（没有历史可参照），第二次起才严格按间隔。
"""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from briefnexus.antiblock.memory import AntiblockMemory


@dataclass
class _KeyState:
    """单个 key 的节流状态。只在持有 Throttle._lock 时读写。"""

    calls: int = 0
    # 下一次允许请求的时间基准（monotonic）；wait() 会把它预订到未来。
    last_mono: float | None = None
    # 最近一次请求的墙上时间，仅用于 stats() 对外报告。
    last_wall: float | None = None
    total_wait: float = 0.0
    # 429 惩罚倍率：命中限流后翻倍，成功请求后逐步回落
    penalty: float = 1.0


class Throttle:
    # 惩罚倍率上限（与 AntiblockMemory 的 _MAX_PENALTY 对齐；
    # getattr(self, "_max_penalty", ...) 在本类从未设置该属性，恒取 16.0，
    # 以前靠巧合一致，现在显式声明）
    _PENALTY_CAP = 16.0

    """按 key 隔离的节流器（key 通常是域名）。"""

    def __init__(
        self,
        min_interval: float = 1.0,
        jitter: float = 0.0,
        max_interval: float | None = None,
        memory: AntiblockMemory | None = None,
    ):
        if min_interval < 0:
            raise ValueError("min_interval 不能为负")
        if jitter < 0:
            raise ValueError("jitter 不能为负")
        if max_interval is not None and max_interval < min_interval:
            raise ValueError("max_interval 不能小于 min_interval")

        self.min_interval = float(min_interval)
        self.jitter = float(jitter)
        self.max_interval = None if max_interval is None else float(max_interval)

        self._lock = threading.Lock()
        self._states: dict[str, _KeyState] = {}
        # 独立的随机源：避免和调用方全局 random 状态互相干扰（也便于测试复现）。
        self._rng = random.Random()
        # 可选的持久化记忆：None 时行为与旧版完全一致。
        self._memory: AntiblockMemory | None = None
        if memory is not None:
            self._attach_memory(memory)

    def _attach_memory(self, memory: AntiblockMemory) -> None:
        """挂载记忆并播种已有惩罚倍率；由 ``memory.attach_memory`` 调用。

        播种时以 Throttle 自己的上限为淮：memory 里的旧值可能超过本实例
        的 `_max_penalty`（比如换了更保守的上限后重启），不钳制会让历史
        记忆绕过当前约束，直接把间隔拉到天上去。
        """
        with self._lock:
            self._memory = memory
            capped = self._PENALTY_CAP
            for key, learned_state in memory.states().items():
                learned = learned_state.get("penalty")
                if isinstance(learned, (int, float)) and not isinstance(learned, bool):
                    state = self._state_locked(key)
                    state.penalty = min(max(1.0, float(learned)), capped)

    def _state_locked(self, key: str) -> _KeyState:
        """取（或创建）key 的状态；调用方必须已持有 _lock。"""
        state = self._states.get(key)
        if state is None:
            state = _KeyState()
            self._states[key] = state
        return state

    def _sample_interval_locked(self) -> float:
        """采样本次的节流间隔；调用方必须已持有 _lock。"""
        interval = self.min_interval + self._rng.uniform(0.0, self.jitter)
        if self.max_interval is not None:
            interval = min(interval, self.max_interval)
        return interval

    def wait(self, key: str = "default") -> float:
        """阻塞到允许下一次请求，返回实际睡了多久（秒）。

        返回的是「本次调用真正 sleep 的时长」，不是完整间隔；调用方可以拿它做
        日志/观测，不要拿它反推下一次的间隔。
        """
        with self._lock:
            now = time.monotonic()
            state = self._state_locked(key)
            interval = self._sample_interval_locked() * state.penalty
            if state.last_mono is None:
                delay = 0.0
            else:
                delay = state.last_mono + interval - now
                delay = max(delay, 0.0)
            # 预订时间槽：把基准推到「本次真正发车」的时刻，后续线程排队。
            state.last_mono = now + delay
            state.last_wall = time.time()
            state.calls += 1

        if delay > 0.0:
            time.sleep(delay)
            with self._lock:
                state.total_wait += delay
        return delay

    def penalize(self, key: str, factor: float = 2.0) -> float:
        """429 退让：把该 key 的节流间隔乘以 factor（有上限），返回新倍率。

        为什么不重试：重试 = 告诉风控「我是脚本」，会把限速升级成验证码。
        降频（退让）才能让风控降级。见 RetryPolicy 的同类说明。
        """
        with self._lock:
            state = self._state_locked(key)
            capped = self._PENALTY_CAP
            if self._memory is not None:
                # memory 挂载后以它为准：跨运行学到的倍率直接生效，不重复相乘。
                state.penalty = self._memory.penalize(key, factor)
                if state.penalty > capped:
                    state.penalty = self._memory._set_penalty(key, capped)
            else:
                state.penalty = min(state.penalty * factor, capped)
            return state.penalty

    def reward(self, key: str, factor: float = 0.5) -> float:
        """成功请求：惩罚倍率向下回落（不低于 1.0），返回新倍率。"""
        with self._lock:
            state = self._state_locked(key)
            if self._memory is not None:
                state.penalty = self._memory.reward(key, factor)
            else:
                state.penalty = max(state.penalty * factor, 1.0)
            return state.penalty

    def penalty_of(self, key: str) -> float:
        """当前惩罚倍率（1.0 = 未受罚）。"""
        with self._lock:
            state = self._states.get(key)
            return state.penalty if state else 1.0

    def next_delay(self, key: str) -> float:
        """不睡眠，只算「下一次 wait 大概还要等多久」（秒）。

        用于测试和观测。没有历史请求的 key 返回 0.0。
        """
        with self._lock:
            state = self._states.get(key)
            if state is None or state.last_mono is None:
                return 0.0
            interval = self._sample_interval_locked()
            return max(0.0, state.last_mono + interval - time.monotonic())

    def record(self, key: str) -> None:
        """记录一次请求发生（不睡眠）。

        适合「请求由别的库发出、只想让节流器知道」的场景，例如复用 ``requests``
        之外的 HTTP 客户端。
        """
        with self._lock:
            state = self._state_locked(key)
            state.last_mono = time.monotonic()
            state.last_wall = time.time()
            state.calls += 1

    def stats(self) -> dict[str, dict[str, Any]]:
        """返回每个 key 的观测数据。

        结构：``{key: {"calls": n, "last_at": ts, "total_wait": secs}}``。
        ``last_at`` 用 ``time.time()``，方便和日志里的墙上时间对齐。
        """
        with self._lock:
            return {
                key: {
                    "calls": state.calls,
                    "last_at": state.last_wall,
                    "total_wait": state.total_wait,
                }
                for key, state in self._states.items()
            }

    def reset(self, key: str | None = None) -> None:
        """清空状态（测试用）；``key=None`` 时清空全部。"""
        with self._lock:
            if key is None:
                self._states.clear()
            else:
                self._states.pop(key, None)
