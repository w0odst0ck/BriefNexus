"""代理池：轮换 + 失败剔除 + 冷却恢复。

用途：
    多个代理时轮流用；连续失败到阈值的代理先「关小黑屋」，冷却期过后自动放回
    池子。空池不报错——``pick()`` 返回 None 表示直连，调用方不需要区分
    「没配代理」和「暂不可用」。

用法::

    from briefnexus.antiblock import ProxyPool

    pool = ProxyPool(proxies=["http://127.0.0.1:7890"], cooldown=300)
    proxy = pool.pick()                       # 冷却中都不可用时返回 None
    r = sess.get(url, proxies=pool.requests_proxies(proxy))
    pool.report_ok(proxy) / pool.report_fail(proxy)

设计取舍：
    - 状态用 ``time.time()`` 记冷却截止点：这是给外部观测/持久化用的绝对值，
      不是节流用的间隔，跨进程也说得清。
    - 冷却结束只重置「连续失败计数」，不清零历史 ok/fail 统计——统计是事实，
      恢复可用是策略。
    - ``requests_proxies`` 给缺 scheme 的代理补 ``http://``：requests 要求带
      scheme，而运维同学填环境变量时经常省略。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any


class ProxyPool:
    """代理池：轮换 + 失败剔除 + 冷却恢复。"""

    def __init__(
        self,
        proxies: list[str] | None = None,
        cooldown: float = 300.0,
        fail_threshold: int = 3,
    ):
        if cooldown < 0:
            raise ValueError("cooldown 不能为负")
        if fail_threshold < 1:
            raise ValueError("fail_threshold 至少为 1")

        self.cooldown = float(cooldown)
        self.fail_threshold = int(fail_threshold)

        self._lock = threading.Lock()
        self._proxies: list[str] = []
        self._state: dict[str, dict[str, Any]] = {}
        self._index = 0

        for proxy in proxies or []:
            self._register_locked(proxy)

    def _register_locked(self, proxy: str) -> None:
        """登记代理；调用方必须已持有 _lock（构造期除外）。"""
        key = str(proxy).strip()
        if not key or key in self._state:
            return
        self._proxies.append(key)
        self._state[key] = {
            "ok": 0,
            "fail": 0,
            "consecutive": 0,
            "cooldown_until": None,
        }

    def _refresh_locked(self, state: dict[str, Any], now: float) -> None:
        """冷却到期就恢复可用，并重置连续失败计数；调用方必须持有 _lock。"""
        until = state["cooldown_until"]
        if until is not None and now >= until:
            state["cooldown_until"] = None
            state["consecutive"] = 0

    def _available_locked(self, proxy: str, now: float) -> bool:
        state = self._state[proxy]
        self._refresh_locked(state, now)
        return state["cooldown_until"] is None

    def pick(self) -> str | None:
        """取一个可用代理；无可用（或池为空）返回 None，表示直连。"""
        with self._lock:
            if not self._proxies:
                return None
            now = time.time()
            count = len(self._proxies)
            for offset in range(count):
                proxy = self._proxies[(self._index + offset) % count]
                if self._available_locked(proxy, now):
                    # 下次从它后面一个开始，尽量轮换而不是死磕同一个。
                    self._index = (self._index + offset + 1) % count
                    return proxy
            return None

    def report_ok(self, proxy: str) -> None:
        """报告成功：重置失败计数，撤销冷却。"""
        with self._lock:
            state = self._state.get(proxy)
            if state is None:
                return
            state["ok"] += 1
            state["consecutive"] = 0
            state["cooldown_until"] = None

    def report_fail(self, proxy: str) -> None:
        """报告失败：累计到阈值则进入冷却。"""
        with self._lock:
            state = self._state.get(proxy)
            if state is None:
                return
            state["fail"] += 1
            state["consecutive"] += 1
            if state["consecutive"] >= self.fail_threshold:
                state["cooldown_until"] = time.time() + self.cooldown
                # 归零，避免冷却结束后一次失败就再次触发；给恢复后的代理
                # 完整的 fail_threshold 次机会。
                state["consecutive"] = 0

    def stats(self) -> dict[str, dict[str, Any]]:
        """``{proxy: {"ok": n, "fail": n, "cooldown_until": ts|None, "available": bool}}``"""
        with self._lock:
            now = time.time()
            result: dict[str, dict[str, Any]] = {}
            for proxy in self._proxies:
                state = self._state[proxy]
                self._refresh_locked(state, now)
                result[proxy] = {
                    "ok": state["ok"],
                    "fail": state["fail"],
                    "cooldown_until": state["cooldown_until"],
                    "available": state["cooldown_until"] is None,
                }
            return result

    @classmethod
    def from_env(cls) -> ProxyPool:
        """从 ``HTTPS_PROXY`` / ``HTTP_PROXY`` 环境变量构造（大小写都认）。"""
        raw: list[str] = []
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            value = os.environ.get(name)
            if value and value.strip():
                raw.append(value.strip())
        # 去重保序：HTTPS_PROXY 通常优先。
        seen: set[str] = set()
        proxies: list[str] = []
        for proxy in raw:
            if proxy not in seen:
                seen.add(proxy)
                proxies.append(proxy)
        return cls(proxies=proxies)

    def requests_proxies(self, proxy: str | None = None) -> dict[str, str] | None:
        """转成 requests 的 ``proxies`` 参数格式；没有代理返回 None。

        不传 ``proxy`` 时自动 ``pick()``。缺 scheme 的代理补 ``http://``，
        否则 requests 会直接抛 InvalidURL。
        """
        target = proxy if proxy is not None else self.pick()
        if not target:
            return None
        target = str(target).strip()
        if "://" not in target:
            target = f"http://{target}"
        return {"http": target, "https": target}
