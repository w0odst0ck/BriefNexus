"""Clearance（浏览器通行证）单测——全 mock，不发真实请求、不开真实浏览器。"""
from __future__ import annotations

import json
import time

from briefnexus.antiblock import clearance as cl


class _FakeBrowser:
    """替身：按脚本依次给出 cookie 与页面内容，模拟挑战从拦到放行。"""

    def __init__(self, cookies_seq, html_seq, ua="UA/1.0"):
        self.cookies_seq = list(cookies_seq)
        self.html_seq = list(html_seq)
        self.user_agent = ua
        self.closed = False
        self._ci = 0      # cookie 采样序号
        self._hi = 0      # html 读取序号（两者独立，否则互相推进导致断言错位）

    def start(self):
        return self

    def visit(self, url, wait_s=0.0):
        class R:
            error = ""
            status = 200
        return R()

    def export_cookies(self, domain_filter=None):
        i = min(self._ci, len(self.cookies_seq) - 1)
        self._ci += 1
        return self.cookies_seq[i]

    def evaluate(self, js):
        if "outerHTML" in js:
            i = min(self._hi, len(self.html_seq) - 1)
            self._hi += 1
            return self.html_seq[i]
        return self.user_agent

    def close(self):
        self.closed = True


def _patch_browser(monkeypatch, fake):
    monkeypatch.setattr(cl, "PersistentBrowser", lambda *a, **k: fake)


# ---------------------------------------------------------------- 判定 --


def test_looks_challenged_detects_cf_text():
    assert cl.looks_challenged("<html>This server is in maintenance mode</html>")


def test_looks_challenged_detects_js_challenge_marker():
    assert cl.looks_challenged("<html><script>cf_chl_opt</script></html>")


def test_looks_challenged_normal_page_is_false():
    assert not cl.looks_challenged("<html><body>Resident Evil 6 download links</body></html>")


def test_looks_challenged_extra_markers():
    assert cl.looks_challenged("check it later", extra_markers=("check it later",))


# ---------------------------------------------------------------- 凭证 --


def _clearance(**kw):
    base = {"domain": "example.com",
              "cookies": [{"name": "cf_clearance", "value": "abc", "expires": time.time() + 3600}],
              "user_agent": "UA/1.0", "obtained_at": time.time(), "expires_at": time.time() + 3600}
    base.update(kw)
    return cl.Clearance(**base)


def test_headers_contains_ua_and_cookie():
    h = _clearance().headers()
    assert h["User-Agent"] == "UA/1.0"
    assert h["Cookie"] == "cf_clearance=abc"


def test_is_valid_respects_expiry():
    assert _clearance().is_valid()
    expired = _clearance(expires_at=time.time() - 10)
    assert not expired.is_valid()


def test_is_valid_requires_cookies():
    assert not _clearance(cookies=[]).is_valid()


def test_is_valid_without_expiry_is_session_cookie():
    assert _clearance(expires_at=None).is_valid()


def test_save_and_load_roundtrip(tmp_path):
    c = _clearance()
    p = c.save(tmp_path / "x.json")
    assert oct(p.stat().st_mode)[-3:] == "600"      # 凭证文件必须 0600
    back = cl.Clearance.load(p)
    assert back is not None
    assert back.cookie_map() == {"cf_clearance": "abc"}
    assert back.source == "cache"


def test_load_missing_or_corrupt(tmp_path):
    assert cl.Clearance.load(tmp_path / "nope.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert cl.Clearance.load(bad) is None


def test_store_path_sanitizes_domain(tmp_path):
    p = cl.store_path("a b/c:d", tmp_path)
    assert p.name == "a_b_c_d.json"


# ---------------------------------------------------------------- obtain --


def test_obtain_waits_until_challenge_cleared(monkeypatch):
    challenge = "<html>Just a moment...</html>"
    ok = "<html><body>file listing</body></html>"
    fake = _FakeBrowser(
        cookies_seq=[[], [{"name": "cf_clearance", "value": "v", "expires": time.time() + 600}]],
        html_seq=[challenge, ok],
    )
    _patch_browser(monkeypatch, fake)
    c = cl.obtain("example.com", "https://example.com/x", wait_s=0, max_wait_s=0)
    assert c.cookie_map() == {"cf_clearance": "v"}
    assert fake.closed


def test_obtain_without_challenge_cookie_returns_empty(monkeypatch):
    fake = _FakeBrowser(cookies_seq=[[]], html_seq=["<html>Just a moment</html>"])
    _patch_browser(monkeypatch, fake)
    c = cl.obtain("example.com", wait_s=0, max_wait_s=0)
    assert c.cookies == []
    assert not c.is_valid()


# ---------------------------------------------------------------- probe --


class _Resp:
    def __init__(self, status=200, text="ok"):
        self.status_code = status
        self.text = text


class _Session:
    def __init__(self, resp=None):
        self.resp = resp or _Resp()
        self.calls = []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return self.resp

    def close(self):
        pass


def test_probe_true_on_normal_page():
    s = _Session(_Resp(200, "<html>listing</html>"))
    assert cl.probe(_clearance(), "https://example.com/x", session=s)
    assert s.calls[0][1]["headers"]["Cookie"] == "cf_clearance=abc"


def test_probe_false_on_challenge_page():
    s = _Session(_Resp(200, "<html>maintenance mode</html>"))
    assert not cl.probe(_clearance(), "https://example.com/x", session=s)


def test_probe_false_on_non_2xx():
    assert not cl.probe(_clearance(), "https://example.com/x", session=_Session(_Resp(403)))


def test_probe_false_without_valid_clearance():
    assert not cl.probe(_clearance(cookies=[]), "https://example.com/x", session=_Session())


# ---------------------------------------------------------------- ensure --


def test_ensure_reuses_cache_when_probe_passes(monkeypatch, tmp_path):
    c = _clearance()
    c.save(cl.store_path("example.com", tmp_path))

    def boom(*a, **k):
        raise AssertionError("缓存有效时不该开浏览器")

    monkeypatch.setattr(cl, "PersistentBrowser", boom)
    monkeypatch.setattr(cl, "probe", lambda *a, **k: True)
    got = cl.ensure("example.com", "https://example.com/x", store_dir=tmp_path)
    assert got.source == "cache"


def test_ensure_obtains_new_when_probe_fails(monkeypatch, tmp_path):
    old = _clearance()
    old.save(cl.store_path("example.com", tmp_path))
    monkeypatch.setattr(cl, "probe", lambda *a, **k: False)

    fresh = _clearance(cookies=[{"name": "cf_clearance", "value": "new", "expires": time.time() + 600}])
    monkeypatch.setattr(cl, "obtain", lambda *a, **k: fresh)

    got = cl.ensure("example.com", "https://example.com/x", store_dir=tmp_path)
    assert got.cookie_map() == {"cf_clearance": "new"}
    # 新凭证必须落盘，下次才能走缓存
    saved = json.loads(cl.store_path("example.com", tmp_path).read_text(encoding="utf-8"))
    assert saved["cookies"][0]["value"] == "new"


def test_ensure_skips_probe_and_goes_straight_to_obtain(monkeypatch, tmp_path):
    monkeypatch.setattr(cl, "probe", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该探活")))
    fresh = _clearance()
    monkeypatch.setattr(cl, "obtain", lambda *a, **k: fresh)
    got = cl.ensure("example.com", "https://example.com/x", store_dir=tmp_path, probe_first=False)
    assert got is fresh
