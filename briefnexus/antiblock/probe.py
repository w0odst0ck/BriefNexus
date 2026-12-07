"""探活通道隔离（库级原语）。

设计依据（蓝图 H1）：探活与业务请求分道——不同 key、不同频段、
带抖动。探活低频（分钟~小时级）且独立计数，不污染业务的惩罚状态。

纯函数 + 轻量构造：不发请求、不内置「探活发什么」（那是站点知识，
应用层决定）；本模块只负责 key 的分道和时刻表的生成。

用法::

    from briefnexus.antiblock import Throttle, attach_probe_throttle, probe_schedule

    throttle = Throttle(min_interval=5.0)
    key = attach_probe_throttle("zhipin.com", throttle)
    schedule = probe_schedule(count=24, interval_s=1800, jitter_s=180, seed=7)
    ...  # 应用层按 schedule 的到期点用 key 发探活请求

设计取舍：
    - 探活 key 只是「前缀 + host」，没有新状态类：``Throttle`` 本来就按
      key 隔离（``_KeyState``），换 key 即换通道，业务与探活各自累计惩罚。
    - 时刻表是相对秒数，不读墙上时钟、不睡、不起线程；什么时候唤醒由
      应用层调度器决定。
    - 抖动用独立随机源（传 ``seed`` 时），不扰动调用方的全局 ``random``
      状态，便于测试复现。
"""

from __future__ import annotations

import enum
import logging
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from briefnexus.antiblock.credstate import CredState, next_state

logger = logging.getLogger("briefnexus.probe")

if TYPE_CHECKING:
    from briefnexus.antiblock.throttle import Throttle

# 探活 key 前缀：与业务 key（域名本身）天然隔离——同一个 host，
# 探活与业务各自累计、各自退让，互不拖累。
PROBE_KEY_PREFIX = "probe:"


def probe_key(host: str) -> str:
    """业务 key（host）→ 探活 key（"probe:" + host）。

    示例：probe_key("zhipin.com") → "probe:zhipin.com"
    同一 host 的业务请求用 "zhipin.com" 做节流 key、探活用
    "probe:zhipin.com"——两套状态互不影响。
    """
    if not isinstance(host, str):
        raise TypeError(f"host 必须是字符串，收到: {host!r}")
    if not host.strip():
        raise ValueError("host 不能为空")
    return PROBE_KEY_PREFIX + host


def probe_schedule(
    *,
    count: int = 24,
    interval_s: float = 1800.0,
    jitter_s: float = 180.0,
    seed: int | None = None,
) -> list[float]:
    """生成探活时刻表（纯函数）：count 个相对偏移秒数，升序。

    蓝图 H1「降频 + 抖动」：基础间隔 interval_s ± 均匀抖动 jitter_s，
    破坏机械节拍（风控异常检测多靠周期性——整点打卡本身就是信号）。

    参数约束（违反 → ValueError）：
      count >= 1；interval_s > 0；0 <= jitter_s <= interval_s / 2
      （jitter 太大失去节奏意义：抖动是让信号模糊，不是让探活乱跳）

    seed=None 用全局 random；传 seed 可复现（测试用）。

    返回：[t1, t2, ...] 升序相对秒数。第 i 个 ≈ i * interval_s ± jitter。
    不执行、不睡——调度（何时真的发请求）是应用层的事。
    """
    if not isinstance(count, int) or isinstance(count, bool):
        raise TypeError(f"count 必须是整数，收到: {count!r}")
    if count < 1:
        raise ValueError(f"count 必须 >= 1，收到: {count!r}")
    if not isinstance(interval_s, (int, float)) or isinstance(interval_s, bool):
        raise TypeError(f"interval_s 必须是数字，收到: {interval_s!r}")
    if interval_s <= 0:
        raise ValueError(f"interval_s 必须 > 0，收到: {interval_s!r}")
    if not isinstance(jitter_s, (int, float)) or isinstance(jitter_s, bool):
        raise TypeError(f"jitter_s 必须是数字，收到: {jitter_s!r}")
    if jitter_s < 0:
        raise ValueError(f"jitter_s 不能为负，收到: {jitter_s!r}")
    if jitter_s > interval_s / 2:
        raise ValueError(
            f"jitter_s 不能超过 interval_s / 2（收到 jitter={jitter_s!r}, "
            f"interval={interval_s!r}）"
        )

    # 独立随机源：传 seed 时不碰全局 random；seed=None 时按约定用全局。
    rng = random if seed is None else random.Random(seed)

    # 每个探活点围绕「第 i 个基础节拍」独立抖动，而不是把抖动累积到
    # 随机游走里：长期看时刻不会漂离 i * interval_s，且相邻间隔落在
    # [interval - 2*jitter, interval + 2*jitter] 内（jitter <= interval/2
    # 保证非负）。
    times = [
        index * interval_s + rng.uniform(-jitter_s, jitter_s)
        for index in range(1, count + 1)
    ]
    # 理论上已升序；排序是契约兜底（也消除浮点边界上的并列风险）。
    return sorted(times)


def due_probes(schedule: list[float], elapsed_s: float) -> list[float]:
    """查询：从时刻表里取已到期的探活时刻（elapsed 已过）。

    应用层每次被唤醒时调用：拿到到期的探活点，逐个执行后自行
    从 schedule 移除（或用返回值过滤）。纯函数。
    """
    return [offset for offset in schedule if offset <= elapsed_s]


def attach_probe_throttle(
    host: str,
    throttle: Throttle,
    *,
    interval_s: float = 1800.0,
) -> str:
    """把探活 key 挂到现有 Throttle 上（预置低频间隔），返回 probe key。

    实现提示：Throttle 是按 key 独立状态的（_KeyState），所以探活 key
    天然有自己的间隔/惩罚——不需要新机制，只是确保 key 不同。
    本函数的存在意义是：给「首次探活间隔」一个显式落点，避免调用方
    直接拿业务 min_interval 当探活间隔（那是 5s 级，探活要 30min 级）。

    只走公开 API（``stats`` / ``penalize``），不改 Throttle 源码：

    - 倍率 = ``interval_s / throttle.min_interval``，等价于把该 key 的
      节流间隔放大到探活频段；
    - Throttle 的倍率有上限（16x），所以当探活间隔远超
      ``16 * min_interval`` 时，真正的分钟/小时节拍由
      :func:`probe_schedule` 的时刻表保证，本函数只负责把探活通道
      从业务的 5s 频段里摘出来；
    - 重复调用幂等：该 key 已登记时不再叠加倍率。
    """
    if (
        not isinstance(interval_s, (int, float))
        or isinstance(interval_s, bool)
        or interval_s <= 0
    ):
        raise ValueError(f"interval_s 必须 > 0，收到: {interval_s!r}")

    key = probe_key(host)
    base = getattr(throttle, "min_interval", 0.0)
    if (
        isinstance(base, (int, float))
        and not isinstance(base, bool)
        and base > 0
        and key not in throttle.stats()
    ):
        factor = interval_s / float(base)
        if factor > 1.0:
            throttle.penalize(key, factor)
    return key


class ProbeVerdict(enum.Enum):
    """一次探活请求的判读结果（响应特征，不是状态码）。"""

    OK = "ok"                        # 正常页：凭证有效
    LOGIN_REQUIRED = "login"         # 跳登录页 / 未登录 JSON：凭证失效
    CAPTCHA = "captcha"              # 验证码 / 滑块：被要求人机校验
    BLOCKED = "blocked"              # 403 / 429 / 风控页：被拦
    NETWORK_ERROR = "network"        # 连不上 / 超时：与凭证无关，不参与判死


# 默认 marker（通用特征，站点特定词由调用方 extra_markers 传）
LOGIN_MARKERS = ("/login", "登录/注册", "请先登录", "未登录", "not login", "need_login")
CAPTCHA_MARKERS = ("captcha", "验证码", "滑块", "geetest", "verify-slider", "人机验证")


def classify_probe_response(*, status: int | None = None, body: str = "",
                            final_url: str = "", error: Exception | None = None,
                            login_markers: tuple[str, ...] = (),
                            captcha_markers: tuple[str, ...] = ()) -> ProbeVerdict:
    """把一次探活响应归到一个 ProbeVerdict。

    判据顺序（先排除，再确认）：
      1. 传输层异常           → NETWORK_ERROR（与凭证无关，不计入判死）
      2. 403/429              → BLOCKED
      3. 跳登录（URL 或 3xx） → LOGIN_REQUIRED
      4. 验证码特征           → CAPTCHA
      5. 响应体含登录特征     → LOGIN_REQUIRED
      6. 其余且 2xx           → OK
      7. 其它状态码           → BLOCKED（保守：不当成有效）
    """
    if error is not None:
        return ProbeVerdict.NETWORK_ERROR

    low_body = (body or "").lower()
    low_url = (final_url or "").lower()

    if status in (401, 403, 429):
        return ProbeVerdict.BLOCKED

    login_all = LOGIN_MARKERS + tuple(login_markers)
    captcha_all = CAPTCHA_MARKERS + tuple(captcha_markers)

    if any(m.lower() in low_url for m in login_all):
        return ProbeVerdict.LOGIN_REQUIRED
    if 300 <= (status or 0) < 400:
        return ProbeVerdict.LOGIN_REQUIRED
    if any(m.lower() in low_body for m in captcha_all):
        return ProbeVerdict.CAPTCHA
    if any(m.lower() in low_body for m in login_all):
        return ProbeVerdict.LOGIN_REQUIRED
    if status is not None and 200 <= status < 300:
        return ProbeVerdict.OK
    return ProbeVerdict.BLOCKED


@dataclass
class DebounceResult:
    """一次探活喂进防抖器后的结论。"""

    verdict: ProbeVerdict
    state: CredState
    changed: bool                    # 状态是否发生转移
    fail_streak: int
    ok_streak: int
    reason: str = ""


@dataclass
class ProbeDebounce:
    """双边防抖：连续 N 次异常才判死，连续 N 次正常才回活。

    为什么必须双边：
        单次抖动（网络抖一下、偶发验证码）不该判死——判死的代价是暂停采集；
        同理刚恢复一次就回全速，等于「重登 + 高频」双风控信号。
        N 的默认值取设计文档的 3。

    状态转移委托给 credstate.next_state，本类只负责累计 streak。
    """

    fail_threshold: int = 3
    ok_threshold: int = 3
    state: CredState = CredState.ACTIVE
    fail_streak: int = 0
    ok_streak: int = 0
    history: list[ProbeVerdict] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.fail_threshold < 1 or self.ok_threshold < 1:
            raise ValueError("阈值必须 >= 1")

    def record(self, verdict: ProbeVerdict) -> DebounceResult:
        """喂一次探活结论，返回本次是否触发状态转移。"""
        self.history.append(verdict)
        if len(self.history) > 100:          # 只留最近的，避免长期运行涨内存
            self.history = self.history[-100:]

        prev = self.state
        if verdict is ProbeVerdict.NETWORK_ERROR:
            # 网络问题不是凭证问题：不累计、不判死，只记录
            return DebounceResult(verdict, self.state, False,
                                  self.fail_streak, self.ok_streak,
                                  "网络异常，不计入判死")

        if verdict is ProbeVerdict.OK:
            self.ok_streak += 1
            self.fail_streak = 0
            if self.ok_streak >= self.ok_threshold:
                self.state = next_state(self.state, success_streak=self.ok_streak)
                self.ok_streak = 0
            changed = self.state is not prev
            return DebounceResult(verdict, self.state, changed,
                                  self.fail_streak, self.ok_streak,
                                  "恢复正常" if changed else "")

        self.fail_streak += 1
        self.ok_streak = 0
        if self.fail_streak >= self.fail_threshold:
            self.state = next_state(self.state, risk_streak=self.fail_streak)
            self.fail_streak = 0
        elif self.state is CredState.ACTIVE:
            # 首见异常立刻降级半速（SUSPECT 是最值钱的中间态），但还不判死
            self.state = next_state(self.state, risk_streak=1)
        changed = self.state is not prev
        return DebounceResult(verdict, self.state, changed,
                              self.fail_streak, self.ok_streak,
                              f"{verdict.value}（累计 {self.fail_streak}）")

    def reset(self, state: CredState | None = None) -> None:
        self.fail_streak = 0
        self.ok_streak = 0
        self.history.clear()
        if state is not None:
            self.state = state


def run_due_probes(schedule: list[float], elapsed_s: float,
                   probe_fn) -> list[tuple[float, object]]:
    """执行到期的探活点：schedule 里 <= elapsed 的每个时刻调一次 probe_fn。

    返回 [(到期时刻, probe_fn 的返回值)]，顺序按时刻升序。
    probe_fn 抛异常不算崩溃——记一条 NETWORK_ERROR 语义的异常结果，
    让上层按「网络问题」处理（不判死）。

    为什么在这里做而不在应用层：应用层只需提供「怎么发探活」，
    何时发、发几次、失败怎么归类，属于机制。
    """
    out: list[tuple[float, object]] = []
    for offset in sorted(t for t in schedule if t <= elapsed_s):
        try:
            out.append((offset, probe_fn()))
        except Exception as exc:
            logger.warning("探活执行异常（offset=%.0fs）：%s", offset, exc)
            out.append((offset, exc))
    return out
