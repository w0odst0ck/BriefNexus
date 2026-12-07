"""通用反爬工具集（BF 层）。

只放站点无关的机制：节流、重试、UA 池、代理池、会话工厂、指纹伪装、
四层诊断。签名算法、API 端点、响应字段、凭证存储属于应用层（RC），
不要往这里加。

快速开始::

    from briefnexus.antiblock import SessionFactory, Throttle

    sf = SessionFactory(throttle=Throttle(min_interval=1.5, jitter=0.5))
    sess = sf.build()
    resp = sess.get("https://example.com")

被拦之后先诊断，再决定要不要上浏览器::

    from briefnexus.antiblock import diagnose_response, BlockLayer

    verdict = diagnose_response(resp)
    if verdict.layer is BlockLayer.FINGERPRINT:
        ...  # 换渲染 + StealthProfile 指纹伪装
"""
from briefnexus.antiblock.browser import (
    PageResult,
    PersistentBrowser,
    ensure_display,
    launch_args_default,
)
from briefnexus.antiblock.cdp import CDPDriver, CDPResult, find_chrome
from briefnexus.antiblock.clearance import (
    Clearance,
    looks_challenged,
)
from briefnexus.antiblock.clearance import (
    ensure as ensure_clearance,
)
from briefnexus.antiblock.clearance import (
    obtain as obtain_clearance,
)
from briefnexus.antiblock.clearance import (
    probe as probe_clearance,
)
from briefnexus.antiblock.clearance import (
    store_path as clearance_store_path,
)
from briefnexus.antiblock.credpool import CredentialPool
from briefnexus.antiblock.credstate import (
    CredState,
    action_hint,
    next_state,
    speed_of,
    state_from_memory,
)
from briefnexus.antiblock.diagnose import (
    CHALLENGE_MARKERS,
    FINGERPRINT_MARKERS,
    BlockLayer,
    Verdict,
    diagnose_exception,
    diagnose_html,
    diagnose_response,
)
from briefnexus.antiblock.download import (
    DownloadResult,
)
from briefnexus.antiblock.download import (
    download as browser_download,
)
from briefnexus.antiblock.download import (
    download_all as browser_download_all,
)
from briefnexus.antiblock.memory import AntiblockMemory, attach_memory
from briefnexus.antiblock.probe import (
    PROBE_KEY_PREFIX,
    DebounceResult,
    ProbeDebounce,
    ProbeVerdict,
    attach_probe_throttle,
    classify_probe_response,
    due_probes,
    probe_key,
    probe_schedule,
    run_due_probes,
)
from briefnexus.antiblock.proxy import ProxyPool
from briefnexus.antiblock.retry import RetryableError, RetryPolicy, with_retry
from briefnexus.antiblock.session import SessionFactory, ThrottledSession
from briefnexus.antiblock.session_pool import (
    BrowserSessionPool,
    ManagedSession,
    SessionHealth,
    keepalive_schedule,
)
from briefnexus.antiblock.spread import (
    SpreadSlot,
    SpreadTask,
    plan_spread,
    slots_for_hour,
)
from briefnexus.antiblock.stealth import (
    STEALTH_JS,
    StealthProfile,
    apply_context_options,
    apply_launch_args,
    apply_stealth,
    build_stealth_js,
)
from briefnexus.antiblock.throttle import Throttle
from briefnexus.antiblock.useragent import DEFAULT_AGENTS, UserAgentPool

__all__ = [
    "CHALLENGE_MARKERS",
    "DEFAULT_AGENTS",
    "FINGERPRINT_MARKERS",
    "PROBE_KEY_PREFIX",
    "STEALTH_JS",
    "AntiblockMemory",
    "BlockLayer",
    "BrowserSessionPool",
    "CDPDriver",
    "CDPResult",
    "Clearance",
    "CredState",
    "CredentialPool",
    "DebounceResult",
    "DownloadResult",
    "ManagedSession",
    "PageResult",
    "PersistentBrowser",
    "ProbeDebounce",
    "ProbeVerdict",
    "ProxyPool",
    "RetryPolicy",
    "RetryableError",
    "SessionFactory",
    "SessionHealth",
    "SpreadSlot",
    "SpreadTask",
    "StealthProfile",
    "Throttle",
    "ThrottledSession",
    "UserAgentPool",
    "Verdict",
    "action_hint",
    "apply_context_options",
    "apply_launch_args",
    "apply_stealth",
    "attach_memory",
    "attach_probe_throttle",
    "browser_download",
    "browser_download_all",
    "build_stealth_js",
    "classify_probe_response",
    "clearance_store_path",
    "diagnose_exception",
    "diagnose_html",
    "diagnose_response",
    "due_probes",
    "ensure_clearance",
    "ensure_display",
    "find_chrome",
    "keepalive_schedule",
    "launch_args_default",
    "looks_challenged",
    "next_state",
    "obtain_clearance",
    "plan_spread",
    "probe_clearance",
    "probe_key",
    "probe_schedule",
    "run_due_probes",
    "slots_for_hour",
    "speed_of",
    "state_from_memory",
    "with_retry",
]
