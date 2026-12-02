"""diagnose 四层诊断测试 —— 不联网，全用响应桩与异常对象。

覆盖任务书验收点：每层判定、retryable 语义、None/空串不抛异常、evidence 完整。
"""
from __future__ import annotations

import requests

from briefnexus.antiblock import (
    BlockLayer,
    diagnose_exception,
    diagnose_html,
    diagnose_response,
)

_EVIDENCE_KEYS = {"source", "status", "content_length", "keyword", "markers"}

_NORMAL_HTML = "<html><body>" + ("正常内容 " * 700) + "</body></html>"


class _FakeResponse:
    """最小 requests.Response 桩：只看 status_code / text / headers。"""

    def __init__(self, status_code: int = 200, text: str = "", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


def _assert_evidence(verdict):
    assert isinstance(verdict.evidence, dict)
    assert _EVIDENCE_KEYS <= set(verdict.evidence)
    assert isinstance(verdict.reason, str) and verdict.reason
    assert isinstance(verdict.suggestion, str) and verdict.suggestion


# ---------------------------------------------------------------------------
# ① 请求层 / 没被拦
# ---------------------------------------------------------------------------


def test_200_normal_content_is_none():
    text = _NORMAL_HTML
    verdict = diagnose_response(_FakeResponse(200, text))

    assert verdict.layer is BlockLayer.NONE
    assert verdict.retryable is False
    assert verdict.evidence["status"] == 200
    assert verdict.evidence["content_length"] == len(text)
    assert verdict.evidence["keyword"] is None
    assert verdict.evidence["markers"] == []
    _assert_evidence(verdict)


def test_429_is_request_layer_and_not_retryable():
    verdict = diagnose_response(_FakeResponse(429, "Too Many Requests"))

    assert verdict.layer is BlockLayer.REQUEST
    assert verdict.retryable is False, "429 要退让，不能重试（否则升级成验证码）"
    assert verdict.suggestion == "slow_down"
    assert verdict.evidence["status"] == 429
    _assert_evidence(verdict)


def test_forbidden_keyword_is_challenge():
    """关键字 forbidden 本身就在挑战词表里，纯 403 分支用别的正文验证。"""
    verdict = diagnose_response(_FakeResponse(403, "Forbidden by rule"))

    assert verdict.layer is BlockLayer.CHALLENGE


def test_403_plain_body_is_request_layer():
    verdict = diagnose_response(_FakeResponse(403, "Request blocked by server policy"))

    assert verdict.layer is BlockLayer.REQUEST
    assert verdict.retryable is False
    assert verdict.suggestion == "rotate_proxy"
    _assert_evidence(verdict)


def test_403_with_waf_header_is_challenge():
    resp = _FakeResponse(
        403, "Request blocked", headers={"cf-ray": "8a1b2c3d", "server": "cloudflare"}
    )
    verdict = diagnose_response(resp)

    assert verdict.layer is BlockLayer.CHALLENGE
    assert verdict.retryable is False
    assert "cf-ray" in verdict.evidence["waf"]
    _assert_evidence(verdict)


# ---------------------------------------------------------------------------
# ② 特征层
# ---------------------------------------------------------------------------


def test_small_page_with_js_shell_is_fingerprint():
    verdict = diagnose_response(
        _FakeResponse(200, "<html><body>Enable JavaScript and cookies to continue</body></html>")
    )

    assert verdict.layer is BlockLayer.FINGERPRINT
    assert verdict.retryable is False
    assert verdict.suggestion == "use_render"
    assert verdict.evidence["keyword"] == "enable javascript"
    assert verdict.evidence["content_length"] < 2048
    _assert_evidence(verdict)


def test_fingerprint_markers_are_case_insensitive():
    verdict = diagnose_html("<html>JAVASCRIPT IS REQUIRED</html>")

    assert verdict.layer is BlockLayer.FINGERPRINT
    assert verdict.evidence["keyword"] == "javascript is required"


def test_noscript_shell_is_fingerprint():
    verdict = diagnose_html("<noscript>请开启 JavaScript</noscript>")

    assert verdict.layer is BlockLayer.FINGERPRINT


def test_short_2xx_without_shell_markers_is_not_blocked():
    """短但可读的 2xx 不应误报成壳页。"""
    verdict = diagnose_html("<html><body>hello</body></html>")

    assert verdict.layer is BlockLayer.NONE


# ---------------------------------------------------------------------------
# ④ 内容层
# ---------------------------------------------------------------------------


def test_captcha_keyword_is_challenge():
    verdict = diagnose_html("<html><body>请输入验证码</body></html>")

    assert verdict.layer is BlockLayer.CHALLENGE
    assert verdict.retryable is False
    assert verdict.suggestion == "stop"
    assert verdict.evidence["keyword"] == "验证码"
    _assert_evidence(verdict)


def test_site_specific_marker_via_extra_markers():
    """站点特有风控词不属于通用库，必须由调用方通过 extra_markers 传入。

    BF 只内置业界通用词（Cloudflare/验证码），站点文案是应用层知识
    —— 否则库要为保证某站改版而频繁发版，其他使用者也被无关词干扰。
    """
    html = "<html>RGV587 哎哟喂，被挤爆啦</html>"

    # 不传 → 不识别（通用词表里没有 RGV587）
    plain = diagnose_html(html)
    assert plain.layer is not BlockLayer.CHALLENGE or \
        "RGV587" not in plain.evidence.get("markers", [])

    # 传了就识别
    verdict = diagnose_html(html, extra_markers=["RGV587", "被挤爆"])
    assert verdict.layer is BlockLayer.CHALLENGE
    assert "RGV587" in verdict.evidence["markers"]


def test_generic_library_has_no_site_markers():
    """通用库的挑战词表里不能出现具体站点的文案（纯净性约束）。"""
    from briefnexus.antiblock.diagnose import CHALLENGE_MARKERS

    joined = " ".join(CHALLENGE_MARKERS).lower()
    for site_word in ("rgv587", "zhipin", "goofish", "xianyu", "boss"):
        assert site_word not in joined, f"通用词表不该含站点词：{site_word}"


def test_extra_markers_accepts_site_specific():
    """应用层可注入站点文案，命中后正确判为内容层。"""
    verdict = diagnose_html(
        '<html><body>{"code":37,"message":"环境存在异常"}</body></html>',
        extra_markers=["环境存在异常", 'code":37'],
    )
    assert verdict.layer is BlockLayer.CHALLENGE
    assert "环境存在异常" in verdict.evidence["markers"]


def test_challenge_markers_are_case_insensitive():
    verdict = diagnose_html("<html>CAPTCHA required</html>")

    assert verdict.layer is BlockLayer.CHALLENGE
    assert verdict.evidence["keyword"] == "captcha"


def test_challenge_wins_over_429_on_same_body():
    """429 同时带挑战特征时，按升级后的状态判为内容层。"""
    verdict = diagnose_response(_FakeResponse(429, "请完成验证码后继续"))

    assert verdict.layer is BlockLayer.CHALLENGE


def test_normal_2xx_page_mentioning_captcha_stays_none():
    """正常大小页面里出现「验证码」字样不能误杀（规则 1 优先）。"""
    verdict = diagnose_html(_NORMAL_HTML + "<p>本文介绍验证码原理</p>")

    assert verdict.layer is BlockLayer.NONE


# ---------------------------------------------------------------------------
# 5xx / 未知
# ---------------------------------------------------------------------------


def test_503_is_retryable_server_error():
    verdict = diagnose_response(_FakeResponse(503, "Service Unavailable"))

    assert verdict.retryable is True
    assert verdict.layer is BlockLayer.UNKNOWN
    assert verdict.evidence["status"] == 503
    _assert_evidence(verdict)


def test_500_after_retries_is_still_retryable():
    verdict = diagnose_html("<html>Internal Server Error</html>", status=500)

    assert verdict.layer is BlockLayer.UNKNOWN
    assert verdict.retryable is True


def test_unknown_status_is_unknown():
    verdict = diagnose_response(_FakeResponse(404, "not found"))

    assert verdict.layer is BlockLayer.UNKNOWN
    assert verdict.retryable is False


# ---------------------------------------------------------------------------
# 异常判定
# ---------------------------------------------------------------------------


def test_connection_reset_is_request_layer():
    exc = requests.exceptions.ConnectionError(ConnectionResetError(104, "Connection reset by peer"))
    verdict = diagnose_exception(exc)

    assert verdict.layer is BlockLayer.REQUEST
    assert verdict.retryable is True
    assert verdict.evidence["exception_type"] == "ConnectionError"
    _assert_evidence(verdict)


def test_builtin_connection_reset_is_request_layer():
    verdict = diagnose_exception(ConnectionResetError(104, "reset"))

    assert verdict.layer is BlockLayer.REQUEST
    assert verdict.evidence["exception_type"] == "ConnectionResetError"


def test_timeout_is_retryable_request_layer():
    verdict = diagnose_exception(requests.exceptions.ReadTimeout("read timed out"))

    assert verdict.layer is BlockLayer.REQUEST
    assert verdict.retryable is True
    assert verdict.suggestion == "slow_down"


def test_ssl_error_is_not_retryable():
    verdict = diagnose_exception(requests.exceptions.SSLError("handshake failure"))

    assert verdict.layer is BlockLayer.REQUEST
    assert verdict.retryable is False
    assert verdict.suggestion == "rotate_proxy"


def test_unknown_exception_is_unknown():
    verdict = diagnose_exception(ValueError("boom"))

    assert verdict.layer is BlockLayer.UNKNOWN
    assert verdict.retryable is False
    _assert_evidence(verdict)


# ---------------------------------------------------------------------------
# 绝不抛异常
# ---------------------------------------------------------------------------


def test_none_and_empty_inputs_do_not_raise():
    cases = [
        diagnose_response(None),
        diagnose_html(None),
        diagnose_html(""),
        diagnose_exception(None),
        diagnose_response(object()),
        diagnose_response(_FakeResponse(200, "")),
    ]

    for verdict in cases:
        assert isinstance(verdict.layer, BlockLayer)
        _assert_evidence(verdict)


def test_malformed_response_does_not_raise():
    class _BrokenText:
        status_code = 200

        @property
        def text(self):
            raise RuntimeError("decoding exploded")

    verdict = diagnose_response(_BrokenText())

    assert isinstance(verdict.layer, BlockLayer)
    _assert_evidence(verdict)


def test_diagnose_response_accepts_plain_html():
    verdict = diagnose_response(_NORMAL_HTML)

    assert verdict.layer is BlockLayer.NONE
