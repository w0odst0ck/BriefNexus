"""BriefNexus — 采集能力核心库。

一个可复用的网页/数据采集能力包：抓网页、抽正文、跑 CDP 渲染、写采集器。

快速开始（进程内，不需要起服务）:

    from briefnexus import fetch

    doc = fetch("https://example.com/article")
    print(doc.title, len(doc.text), doc.method)

写自己的采集器:

    from briefnexus import APICollector, NewsItem

    class MySource(APICollector):
        source_name = "my_source"
        API_SPEC = {
            "url": "https://api.example.com/items",
            "list_path": "data.items",
            "fields": {"title": "name", "url": "link"},
        }

调服务（需 BriefNexus 在跑）:

    from briefnexus import Client

    bn = Client("http://localhost:9000")
    print(bn.health())
"""

from briefnexus.core.base import CST, BaseCollector, NewsItem
from briefnexus.core.render import RenderExecutor, RenderResult

__version__ = "2.2.0"

# 公开接口清单（唯一权威）。
#
# 规则（破坏性变更 = 升 major，见 CHANGELOG.md）：
#   - 这个列表里的符号 = 承诺稳定；改名/删除/改签名必须走 major + 弃用过渡
#   - 出现在这里的一切都可以从 briefnexus 顶层直接 import，消费者不需要知道子模块路径
#   - 不在列表里的都是内部实现，随时可能变
#   - 新增符号 = minor；tests/test_public_api.py 会拦住「没走流程就改接口」
__all__ = [  # noqa: RUF022 — 刻意按功能分组（基座/渲染/客户端/反爬），
              # 不按字母排：消费者读这个列表是为了「能拿到哪几类能力」
    # ---- 采集器基座 ----
    "APICollector",
    "BaseCollector",
    "CST",
    "NewsItem",
    "get_collector_classes",
    "instantiate_collectors",
    "register",
    # ---- 抓取 / 渲染 ----
    "RenderExecutor",
    "RenderResult",
    "fetch",
    # ---- 服务客户端 ----
    "Client",
    # ---- 反爬原语（节流 / 凭证池 / 会话池 / 探活 / 四层诊断）----
    "AntiblockMemory",
    "BlockLayer",
    "CredState",
    "CredentialPool",
    "PageResult",
    "PersistentBrowser",
    "SpreadSlot",
    "SpreadTask",
    "StealthProfile",
    "Throttle",
    "apply_stealth",
    "attach_memory",
    "attach_probe_throttle",
    "diagnose_exception",
    "diagnose_html",
    "diagnose_response",
    "ensure_display",
    "next_state",
    "plan_spread",
    "probe_key",
    "slots_for_hour",
    "speed_of",
    "state_from_memory",
]


# 导入所有内置采集器，触发模块级 @register（CLI / registry 依赖这个副作用）。
# 放在 __getattr__ 之后：包根 import 时必然执行，保证 get_collector_classes() 有内容。
from briefnexus import collectors as _collectors  # noqa: F401

_ANTIBLOCK_EXPORTS = frozenset({
    "AntiblockMemory", "BlockLayer", "CredState", "CredentialPool", "PageResult",
    "PersistentBrowser", "SpreadSlot", "SpreadTask", "StealthProfile", "Throttle",
    "apply_stealth", "attach_memory", "attach_probe_throttle",
    "diagnose_exception", "diagnose_html", "diagnose_response", "ensure_display",
    "next_state", "plan_spread", "probe_key", "slots_for_hour", "speed_of",
    "state_from_memory",
})


def __getattr__(name: str):
    """惰性导出：避免 import briefnexus 时就拉起 requests/render 等重依赖。"""
    if name == "APICollector":
        from briefnexus.core.api import APICollector
        return APICollector
    if name in ("register", "get_collector_classes", "instantiate_collectors"):
        from briefnexus.core import registry
        return getattr(registry, name)
    if name in _ANTIBLOCK_EXPORTS:
        # 惰性导出：antiblock 会拉起 playwright 可选依赖，装不上也不该让 import briefnexus 失败
        from briefnexus import antiblock
        return getattr(antiblock, name)
    if name == "fetch":
        from briefnexus.fetcher import fetch
        return fetch
    if name == "Client":
        from briefnexus.client import Client
        return Client
    raise AttributeError(f"module 'briefnexus' has no attribute {name!r}")