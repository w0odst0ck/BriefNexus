"""URL 安全护栏测试 — 覆盖 5 类拦截、合法 URL 放行与 DNS 重绑定。"""
import socket

import pytest

from briefnexus.core import urlguard
from briefnexus.core.urlguard import UnsafeURLError, ensure_safe_url, is_safe_url

# 各返回一个公网 IP，模拟正常 DNS。
_PUBLIC_ADDRINFO = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


def _raise_gaierror(*_args, **_kwargs):
    raise socket.gaierror("name resolution failed")


# ---------- 第 1 类：回环 ----------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9000/v1/tasks/x",
    "http://127.10.20.30/",
    "http://0.0.0.0/",
    "http://[::1]/",
    "http://localhost:9000/",
    "http://LOCALHOST/",
    "http://api.localhost/",
])
def test_blocks_loopback(url):
    safe, reason = is_safe_url(url)
    assert safe is False
    assert reason


# ---------- 第 2 类：私有网段 ----------

@pytest.mark.parametrize("url", [
    "http://10.0.0.1/",
    "http://10.255.255.255/",
    "http://172.16.0.1/",
    "http://172.31.255.254/",
    "http://192.168.1.1/",
    "http://[fc00::1]/",
    "http://[fd12:3456:789a::1]/",
])
def test_blocks_private(url):
    assert is_safe_url(url)[0] is False


# ---------- 第 3 类：链路本地 / 云元数据 ----------

@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",
    "http://169.254.1.1/",
    "http://[fe80::1]/",
])
def test_blocks_link_local(url):
    assert is_safe_url(url)[0] is False


# ---------- 第 4 类：非 HTTP(S) ----------

@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://example.com/file",
    "gopher://example.com/_x",
    "dict://example.com:11211/",
    "javascript:alert(1)",
])
def test_blocks_non_http(url):
    assert is_safe_url(url)[0] is False


# ---------- 第 5 类：无主机名 / 相对 URL ----------

@pytest.mark.parametrize("url", [
    "http:///path",
    "https://",
    "/relative/path",
    "not-a-url",
    "",
])
def test_blocks_missing_host(url):
    assert is_safe_url(url)[0] is False


# ---------- 合法 URL 放行 ----------

def test_allows_public_ip_literal():
    assert is_safe_url("https://93.184.216.34/article") == (True, "")


def test_allows_public_domain(monkeypatch):
    monkeypatch.setattr(urlguard.socket, "getaddrinfo", lambda *a, **k: _PUBLIC_ADDRINFO)
    assert is_safe_url("https://example.com/article") == (True, "")


def test_dns_resolution_failure_is_blocked(monkeypatch):
    """解析失败 → 拒绝（fail-closed）。

    原行为是 fail-open（交给请求自然失败），但安全边界上这是 DNS rebinding 的口子：
    先返回解析失败、再在真实建连时返回内网 IP。宁可误杀不存在域名，也不放行。
    """
    monkeypatch.setattr(urlguard.socket, "getaddrinfo", _raise_gaierror)
    safe, reason = is_safe_url("https://does-not-resolve.invalid/")
    assert safe is False
    assert "无法解析" in reason


# ---------- DNS 重绑定 ----------

def test_blocks_dns_rebinding_to_loopback(monkeypatch):
    monkeypatch.setattr(
        urlguard.socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))],
    )
    safe, reason = is_safe_url("https://rebind.example.com/")
    assert safe is False
    assert reason


def test_blocks_when_any_resolved_ip_is_private(monkeypatch):
    """轮询 DNS 返回多个地址时，只要有一个受限就拒绝。"""
    monkeypatch.setattr(
        urlguard.socket, "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 0)),
        ],
    )
    assert is_safe_url("https://mixed.example.com/")[0] is False


def test_blocks_ipv4_mapped_ipv6():
    assert is_safe_url("http://[::ffff:127.0.0.1]/")[0] is False


# ---------- allow_private ----------

def test_allow_private_releases_ip_checks():
    assert is_safe_url("http://127.0.0.1/", allow_private=True) == (True, "")
    assert is_safe_url("http://169.254.169.254/", allow_private=True) == (True, "")
    assert is_safe_url("http://[fc00::1]/", allow_private=True) == (True, "")


def test_allow_private_still_blocks_protocol_and_host():
    assert is_safe_url("file:///etc/passwd", allow_private=True)[0] is False
    assert is_safe_url("http:///path", allow_private=True)[0] is False


# ---------- 错误信息不泄露解析细节 ----------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://192.168.1.1/",
])
def test_reason_never_echoes_ip(url):
    safe, reason = is_safe_url(url)
    assert safe is False
    assert "127.0.0.1" not in reason
    assert "169.254" not in reason
    assert "192.168" not in reason


# ---------- ensure_safe_url ----------

def test_ensure_safe_url_raises_on_unsafe():
    with pytest.raises(UnsafeURLError):
        ensure_safe_url("http://127.0.0.1/")


def test_ensure_safe_url_silent_on_public():
    ensure_safe_url("https://93.184.216.34/")


def test_cookie_never_follows_cross_host_redirect(monkeypatch):
    """self.cookies 是入口主机的凭证，跨域后绝不能再发给第三方。

    A → B → B2：A→B 跨域不带 cookie（正确）；
    B→B2 虽同站，但 cookie 属于 A，仍不能带——所以判定基准恒为入口主机。
    """
    from briefnexus.collectors.generic_url import GenericUrlCollector

    # 三个域名都是虚构的，统一映射到公网 IP，避免被 DNS 失败规则拦下
    monkeypatch.setattr(urlguard.socket, "getaddrinfo",
                        lambda *a, **k: _PUBLIC_ADDRINFO)

    hops = []

    class _Resp:
        def __init__(self, url, code, location=None):
            self.url = url
            self.status_code = code
            self.headers = {"Location": location} if location else {}
            self.encoding = "utf-8"
            self.apparent_encoding = "utf-8"
            self.text = "<html><body>" + "x" * 600 + "</body></html>"

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _Sess:
        def get(self, url, **kw):
            hops.append((url, kw.get("cookies")))
            if url == "https://a.com/start":
                return _Resp(url, 302, "https://b.com/mid")
            if url == "https://b.com/mid":
                return _Resp(url, 302, "https://b.com/final")
            return _Resp(url, 200)

    c = GenericUrlCollector(url="https://a.com/start")
    c.cookies = {"sid": "secret"}
    c._fetch_static(_Sess())

    assert hops[1][1] is None, "跨域首跳不应带原站 cookie"
    assert hops[2][1] is None, "跨域后续即使同站，也不得回填入口站 cookie"


def test_cookie_follows_same_host_redirect(monkeypatch):
    """同一主机内的重定向，cookie 应继续跟随。"""
    from briefnexus.collectors.generic_url import GenericUrlCollector

    monkeypatch.setattr(urlguard.socket, "getaddrinfo",
                        lambda *a, **k: _PUBLIC_ADDRINFO)

    hops = []

    class _Resp:
        def __init__(self, url, code, location=None):
            self.url = url
            self.status_code = code
            self.headers = {"Location": location} if location else {}
            self.encoding = "utf-8"
            self.apparent_encoding = "utf-8"
            self.text = "<html><body>" + "x" * 600 + "</body></html>"

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _Sess:
        def get(self, url, **kw):
            hops.append((url, kw.get("cookies")))
            if url == "https://a.com/start":
                return _Resp(url, 302, "https://a.com/mid")
            return _Resp(url, 200)

    c = GenericUrlCollector(url="https://a.com/start")
    c.cookies = {"sid": "secret"}
    c._fetch_static(_Sess())

    assert hops[1][1] == {"sid": "secret"}, "同站重定向应继续带 cookie"
