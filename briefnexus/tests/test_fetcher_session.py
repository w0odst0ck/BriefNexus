"""fetch() 默认会话接线与 SSRF 拦截测试（不依赖网络）。"""
import pytest
import requests

from briefnexus import fetcher
from briefnexus.antiblock import ThrottledSession
from briefnexus.collectors.generic_url import GenericUrlCollector


@pytest.fixture
def clean_shared_session(monkeypatch):
    """隔离模块级共享会话，避免用例间串状态。"""
    monkeypatch.setattr(fetcher, "_shared_session", None)
    yield


def test_default_session_is_throttled_and_singleton(clean_shared_session):
    """默认会话必须是 antiblock 的 ThrottledSession，且只创建一次。"""
    s1 = fetcher._default_session()
    s2 = fetcher._default_session()

    assert s1 is s2
    assert isinstance(s1, ThrottledSession)
    assert s1.throttle is not None
    # 保守参数：最多多等 0.5s，且有抖动，避免同域请求整齐划一。
    assert s1.throttle.min_interval <= 0.5
    assert s1.throttle.jitter > 0


def test_fetch_uses_shared_session_when_not_given(monkeypatch):
    """未显式传 session 时，采集器拿到模块级共享会话。"""
    sentinel = requests.Session()
    monkeypatch.setattr(fetcher, "_default_session", lambda: sentinel)
    seen = {}

    def fake_crawl(self, sess):
        seen["sess"] = sess
        return []

    monkeypatch.setattr(GenericUrlCollector, "crawl", fake_crawl)

    doc = fetcher.fetch("https://93.184.216.34/")
    assert doc.status == "failed"
    assert seen["sess"] is sentinel


def test_explicit_session_is_used_as_is(monkeypatch):
    """显式传 session 时原样使用，不包装、不换成默认会话。"""
    sentinel = requests.Session()
    seen = {}

    def _unexpected_default():
        raise AssertionError("显式传 session 时不应创建默认会话")

    def fake_crawl(self, sess):
        seen["sess"] = sess
        return []

    monkeypatch.setattr(fetcher, "_default_session", _unexpected_default)
    monkeypatch.setattr(GenericUrlCollector, "crawl", fake_crawl)

    doc = fetcher.fetch("https://93.184.216.34/", session=sentinel)
    assert doc.status == "failed"
    assert seen["sess"] is sentinel


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9000/v1/tasks/x",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1/",
    "http://192.168.1.1/",
    "http://[::1]/",
    "file:///etc/passwd",
    "ftp://example.com/file",
    "http:///path",
])
def test_fetch_blocks_unsafe_url_before_any_session(monkeypatch, url):
    """SSRF 必须在建会话/发请求之前被拒，且不抛异常。"""
    def _unexpected_default():
        raise AssertionError("不安全 URL 不应创建会话")

    monkeypatch.setattr(fetcher, "_default_session", _unexpected_default)

    doc = fetcher.fetch(url)
    assert doc.status == "failed"
    assert doc.error
    assert doc.text == ""
