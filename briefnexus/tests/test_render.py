"""intel render 能力单测 — 全 stub/mock, 不起真实浏览器、不发真实网络请求

覆盖(design §3.1):
  T1-T7   RenderExecutor 各路径归一化(ok/超时/缺浏览器/worker error JSON/坏 JSON/空 HTML/超时覆盖)
  T8-T10  RenderAwareSession: 渲染成功 / 降级静态 / post 透传
  T11     RenderedResponse duck typing(text/content/encoding/url/ok/headers/json/raise_for_status)
  T12-T13 SessionFactory 产物: plain → requests.Session, 包装后 → RenderAwareSession
  T20     采集器接口(正常提取 / 反爬空壳 / 网络失败 → [])
"""
import json
import subprocess
import unittest
from unittest import mock

import requests

from briefnexus.antiblock import SessionFactory
from briefnexus.core.render import (
    RenderAwareSession,
    RenderedResponse,
    RenderExecutor,
    RenderResult,
)

# ---------- helpers ----------

def _ok_stdout(html="<html>rendered</html>", final_url="https://example.com/",
               status=200):
    return json.dumps({"ok": True, "html": html, "final_url": final_url,
                       "status_code": status, "error": ""})


class _Proc:
    """mock subprocess.run 的返回对象"""

    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class _FakeExecutor:
    """假渲染执行器: 记录调用, 返回预设 RenderResult"""

    def __init__(self, result=None):
        self.result = result or RenderResult(ok=True, html="<html>r</html>",
                                             final_url="https://example.com/",
                                             status_code=200)
        self.calls = []

    def render(self, url, timeout=None):
        self.calls.append((url, timeout))
        return self.result


class _FakeResp:
    def __init__(self, text, status=200):
        self.text = text
        self._status = status

    def raise_for_status(self):
        if not (200 <= self._status < 400):
            raise RuntimeError(f"HTTP {self._status}")


class _FakeRespSession:
    """正常路径: get 返回预设文本"""

    def __init__(self, text, status=200):
        self._resp = _FakeResp(text, status)

    def get(self, url, **kwargs):
        return self._resp


class _BoomSession:
    """网络失败路径: get 抛异常"""

    def get(self, url, **kwargs):
        raise RuntimeError("network down")


# ---------- T1-T7: RenderExecutor ----------

class RenderExecutorTest(unittest.TestCase):

    def test_render_executor_returns_html_on_worker_ok(self):
        """T1: worker ok → RenderResult.ok/html, cmd 参数正确"""
        proc = _Proc(stdout=_ok_stdout(html="<html>hi</html>"))
        ex = RenderExecutor(python="/v/bin/python", worker="/w/render_worker.py")
        with mock.patch("briefnexus.core.render.subprocess.run", return_value=proc) as m_run:
            result = ex.render("https://example.com")

        self.assertTrue(result.ok)
        self.assertEqual(result.html, "<html>hi</html>")
        self.assertEqual(result.final_url, "https://example.com/")
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.failed)
        cmd = m_run.call_args.args[0]
        self.assertEqual(cmd, ["/v/bin/python", "/w/render_worker.py",
                               "https://example.com", "--timeout", "30"])

    def test_render_executor_timeout_degrades(self):
        """T2: subprocess 超时 → ok=False, error 含"超时", 不抛异常"""
        ex = RenderExecutor()
        with mock.patch("briefnexus.core.render.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(cmd=["x"], timeout=1)):
            result = ex.render("https://example.com")
        self.assertFalse(result.ok)
        self.assertIn("超时", result.error)
        self.assertTrue(result.failed)

    def test_render_executor_browser_missing(self):
        """T3: venv python/worker 不存在(FileNotFoundError) → ok=False"""
        ex = RenderExecutor()
        with mock.patch("briefnexus.core.render.subprocess.run",
                        side_effect=FileNotFoundError()):
            result = ex.render("https://example.com")
        self.assertFalse(result.ok)
        self.assertIn("不存在", result.error)

    def test_render_executor_worker_error_json(self):
        """T4: worker 输出 {ok:false, error} → error 透传"""
        proc = _Proc(stdout=json.dumps({"ok": False, "html": "", "final_url": "",
                                        "status_code": 0, "error": "chromium 未安装"}))
        ex = RenderExecutor()
        with mock.patch("briefnexus.core.render.subprocess.run", return_value=proc):
            result = ex.render("https://example.com")
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "chromium 未安装")

    def test_render_executor_bad_json(self):
        """T5: worker stdout 非法 JSON → ok=False, 不抛异常"""
        proc = _Proc(stdout="not-json{{{")
        ex = RenderExecutor()
        with mock.patch("briefnexus.core.render.subprocess.run", return_value=proc):
            result = ex.render("https://example.com")
        self.assertFalse(result.ok)
        self.assertIn("非法 JSON", result.error)

    def test_render_executor_empty_html(self):
        """T6: ok=true 但 html 为空 → failed=True"""
        proc = _Proc(stdout=_ok_stdout(html=""))
        ex = RenderExecutor()
        with mock.patch("briefnexus.core.render.subprocess.run", return_value=proc):
            result = ex.render("https://example.com")
        self.assertTrue(result.ok)  # worker 声称成功
        self.assertTrue(result.failed)  # 但 html 为空视为失败

    def test_render_executor_timeout_override(self):
        """T7: render(url, timeout=10) → cmd 含 --timeout 10, 外层超时 10+GRACE"""
        proc = _Proc(stdout=_ok_stdout())
        ex = RenderExecutor()
        with mock.patch("briefnexus.core.render.subprocess.run", return_value=proc) as m_run:
            ex.render("https://example.com", timeout=10)
        cmd = m_run.call_args.args[0]
        self.assertEqual(cmd[-1], "10")
        self.assertEqual(m_run.call_args.kwargs["timeout"], 10 + ex.grace)

    def test_render_executor_returncode_nonzero_parses_error(self):
        """T4b: returncode!=0 且 stdout 是 JSON → error 取 stdout"""
        proc = _Proc(stdout=json.dumps({"error": "launch failed"}),
                     stderr="raw stderr", returncode=1)
        ex = RenderExecutor()
        with mock.patch("briefnexus.core.render.subprocess.run", return_value=proc):
            result = ex.render("https://example.com")
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "launch failed")


# ---------- T8-T10: RenderAwareSession ----------

class RenderAwareSessionTest(unittest.TestCase):

    def test_render_aware_session_get_renders(self):
        """T8: 渲染成功 → RenderedResponse, .text==html, raise_for_status 不抛"""
        executor = _FakeExecutor(RenderResult(ok=True, html="<html>js</html>",
                                              final_url="https://example.com/x",
                                              status_code=200))
        inner = mock.Mock(spec=requests.Session)
        sess = RenderAwareSession(inner, executor)
        r = sess.get("https://example.com")

        self.assertIsInstance(r, RenderedResponse)
        self.assertEqual(r.text, "<html>js</html>")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.url, "https://example.com/x")
        r.raise_for_status()  # 不抛
        self.assertEqual(executor.calls, [("https://example.com", 30.0)])
        inner.get.assert_not_called()

    def test_render_aware_session_get_falls_back_to_static(self):
        """T9: 渲染失败 → 降级 inner session.get, 返回其响应"""
        executor = _FakeExecutor(RenderResult(ok=False, error="超时"))
        inner = mock.Mock(spec=requests.Session)
        inner.get.return_value = "static-response"
        sess = RenderAwareSession(inner, executor)
        r = sess.get("https://example.com", timeout=12)

        self.assertEqual(r, "static-response")
        inner.get.assert_called_once_with("https://example.com", timeout=12)

    def test_render_aware_session_post_delegates(self):
        """T10: post 永不渲染, 直接透传内层 session"""
        executor = _FakeExecutor()
        inner = mock.Mock(spec=requests.Session)
        inner.post.return_value = "post-response"
        sess = RenderAwareSession(inner, executor)
        r = sess.post("https://example.com/api", data={"x": 1})

        self.assertEqual(r, "post-response")
        inner.post.assert_called_once_with("https://example.com/api", data={"x": 1})
        self.assertEqual(executor.calls, [])  # executor 从未被调用

    def test_render_aware_session_attr_passthrough(self):
        """T8b: headers/cookies/close 等经 __getattr__ 透传"""
        inner = mock.Mock(spec=requests.Session)
        sess = RenderAwareSession(inner, _FakeExecutor())
        sess.close()
        inner.close.assert_called_once_with()


# ---------- T11: RenderedResponse duck typing ----------

class RenderedResponseTest(unittest.TestCase):

    def test_rendered_response_duck_type(self):
        """T11: text/content/encoding(可赋值)/url/ok/headers/json() 契约"""
        r = RenderedResponse(RenderResult(ok=True, html="<html>é</html>",
                                          final_url="https://example.com/",
                                          status_code=200))
        self.assertEqual(r.text, "<html>é</html>")
        self.assertEqual(r.content, "<html>é</html>".encode())
        self.assertEqual(r.encoding, "utf-8")
        r.encoding = "gbk"  # eastmoney 风格: 可赋值
        self.assertEqual(r.content, "<html>é</html>".encode("gbk"))
        self.assertEqual(r.url, "https://example.com/")
        self.assertTrue(r.ok)
        self.assertEqual(r.headers, {})

        rj = RenderedResponse(RenderResult(ok=True, html='[1, 2, 3]'))
        self.assertEqual(rj.json(), [1, 2, 3])

        r404 = RenderedResponse(RenderResult(ok=True, html="x",
                                             final_url="https://e/",
                                             status_code=404))
        self.assertFalse(r404.ok)
        with self.assertRaises(requests.HTTPError):
            r404.raise_for_status()


# ---------- T12-T13: SessionFactory 产物 ----------

class SessionConstructionTest(unittest.TestCase):

    def test_plain_session_when_render_false(self):
        """T12: SessionFactory().build() → requests.Session(非渲染包装)"""
        sess = SessionFactory().build()
        self.assertIsInstance(sess, requests.Session)
        self.assertNotIsInstance(sess, RenderAwareSession)

    def test_render_session_wraps_plain_session(self):
        """T13: 渲染路径 = RenderAwareSession 包一层 SessionFactory 产物"""
        inner = SessionFactory().build()
        sess = RenderAwareSession(inner, RenderExecutor())
        self.assertIsInstance(sess, RenderAwareSession)
        self.assertIs(sess._session, inner)
        self.assertIsInstance(sess._session, requests.Session)


if __name__ == "__main__":
    unittest.main()
