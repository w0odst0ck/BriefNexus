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

__version__ = "2.0.0"

__all__ = [
    "CST",
    "APICollector",
    "BaseCollector",
    "Client",
    "NewsItem",
    "RenderExecutor",
    "RenderResult",
    "fetch",
    "get_collector_classes",
    "instantiate_collectors",
    "register",
]


# 导入所有内置采集器，触发模块级 @register（CLI / registry 依赖这个副作用）。
# 放在 __getattr__ 之后：包根 import 时必然执行，保证 get_collector_classes() 有内容。
from briefnexus import collectors as _collectors  # noqa: F401


def __getattr__(name: str):
    """惰性导出：避免 import briefnexus 时就拉起 requests/render 等重依赖。"""
    if name == "APICollector":
        from briefnexus.core.api import APICollector
        return APICollector
    if name in ("register", "get_collector_classes", "instantiate_collectors"):
        from briefnexus.core import registry
        return getattr(registry, name)
    if name == "fetch":
        from briefnexus.fetcher import fetch
        return fetch
    if name == "Client":
        from briefnexus.client import Client
        return Client
    raise AttributeError(f"module 'briefnexus' has no attribute {name!r}")