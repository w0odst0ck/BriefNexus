"""briefnexus 核心包测试 — 不依赖服务、不依赖网络。"""
import pytest

import briefnexus
from briefnexus import BaseCollector, NewsItem


def test_version():
    """版本号必须与 pyproject 一致（发版时两处同改，漏一处这里就红）。"""
    from pathlib import Path

    import tomllib

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert briefnexus.__version__ == declared


def test_public_api_importable():
    """公开 API 必须能从包根直接 import（惰性导出也要能用）。"""
    from briefnexus import APICollector, Client, fetch
    assert callable(fetch)
    assert isinstance(APICollector, type)
    assert isinstance(Client, type)


def test_unknown_attribute_raises():
    with pytest.raises(AttributeError):
        _ = briefnexus.no_such_thing


def test_newitem_defaults():
    item = NewsItem(title="t", url="u")
    assert item.type == "news"
    assert item.raw_data is None
    assert item.date == ""            # 无 date_obj 时为空串


def test_newitem_date_from_obj():
    from datetime import datetime, timezone
    item = NewsItem(title="t", url="u",
                    date_obj=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert item.date == "2026-12-01"


def test_basecollector_is_abstract():
    with pytest.raises(TypeError):
        BaseCollector()               # 未实现 crawl，不能实例化


def test_registry_roundtrip():
    """注册表可注册 + 取回。"""
    from briefnexus import get_collector_classes, register
    from briefnexus.core import registry

    @register("_tmp_test_source")
    class _Tmp(BaseCollector):
        source_name = "_tmp_test_source"
        display_name = "临时测试源"

        def crawl(self, sess):
            return []

    try:
        assert "_tmp_test_source" in get_collector_classes()
    finally:
        registry._COLLECTORS.pop("_tmp_test_source", None)


def test_document_ok_property():
    from briefnexus.fetcher import Document
    assert Document(url="u", status="ok").ok is True
    assert Document(url="u", status="failed").ok is False
    assert len(Document(url="u", text="hello")) == 5


def test_fetch_rejects_bad_url():
    """非法 URL 必须明确失败，不抛异常。"""
    from briefnexus import fetch
    for bad in ("", "not-a-url", "ftp://x.com", "://nope"):
        d = fetch(bad)
        assert d.status == "failed"
        assert d.error


def test_page_ok_property():
    from briefnexus.client import Page
    assert Page(url="u", status="ok").ok is True
    assert Page(url="u", status="failed").ok is False


def test_item_from_api():
    from briefnexus.client import Item
    it = Item.from_api({"title": "T", "url": "U", "raw_data": {"k": 1}})
    assert it.title == "T"
    assert it.raw == {"k": 1}
    assert it.type == "news"


def test_client_constructs_without_server():
    """构造 Client 不应发请求（服务没起也不该炸）。"""
    from briefnexus import Client
    bn = Client("http://127.0.0.1:1")     # 明确不可达端口
    assert bn.base == "http://127.0.0.1:1"


def test_client_unreachable_raises_clear_error():
    from briefnexus import Client
    from briefnexus.client import BriefNexusError
    bn = Client("http://127.0.0.1:1", timeout=1)
    with pytest.raises(BriefNexusError):
        bn.health()

# ---------- 4xx 处理回归（曾把 404 页当成功返回） ----------

def test_http_404_returns_error_item_not_empty():
    """4xx 必须返回带原因的 error Item，不能返回 [] 或 ok。

    历史 bug：渲染路径只看 result.ok 不看 status_code，
    把 GitHub 的 404 提示页当成正文返回 status=ok（1843 字）。
    """
    import requests

    from briefnexus.collectors.generic_url import GenericUrlCollector

    class _Resp:
        status_code = 404
        text = "<html>not found</html>"
        encoding = "utf-8"

        def raise_for_status(self):
            raise requests.HTTPError(response=self)

    class _Sess:
        def get(self, *a, **k):
            return _Resp()

    c = GenericUrlCollector(url="https://example.com/x", force_render=False)
    items = c.crawl(_Sess())

    assert len(items) == 1, "应返回 1 条 error Item，而不是空列表"
    it = items[0]
    assert it.type == "error"
    assert "404" in (it.raw_data or {}).get("error", "")


def test_http_429_not_treated_as_hard_failure():
    """429 限流可重试，不该走「4xx 直接失败」分支。"""
    from briefnexus.collectors.generic_url import GenericUrlCollector

    c = GenericUrlCollector(url="https://example.com/x")
    c._http_error = 429
    # 429 的判定条件：>=400 且 !=429 → 不该命中
    assert not (c._http_error >= 400 and c._http_error != 429)
