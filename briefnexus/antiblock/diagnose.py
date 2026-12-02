"""四层反爬诊断：从响应 / HTML / 异常判断「被哪一层拦了」。

用途：
    被拦之后的动作完全不同，判错层会浪费最贵的一步（比如请求层限速却直接上
    浏览器）。知识库 17 号的四层体系：

    ====  ==================================  ==========================
    层    看什么                              对应动作
    ====  ==================================  ==========================
    ①     请求层：UA/Headers/频率/IP 信誉      降频、换 IP、补 UA（不用上浏览器）
    ②     特征层：Canvas/WebGL/字体/时区        换渲染（requests 打不了）
    ③     行为层：鼠标轨迹/点击节奏/停留时间     加人类行为模拟
    ④     内容层：验证码/WAF/接口签名           最贵；能绕就绕，不能绕才人机对抗
    ====  ==================================  ==========================

用法::

    from briefnexus.antiblock import diagnose_response, diagnose_html, BlockLayer

    verdict = diagnose_response(resp)
    if verdict.layer is BlockLayer.FINGERPRINT:
        html = render(resp.url)          # ② 层只能换渲染
        verdict = diagnose_html(html)    # 渲染后再判一次

设计取舍：
    - ``diagnose_*`` 全部内部 try/except，**绝不抛异常**。诊断本身失败时返回
      ``UNKNOWN``，不能让「判断是不是被封」这件事成为新的故障点。
    - 关键词匹配统一 ``lower()``，大小写不敏感（``CAPTCHA`` / ``Captcha`` 都算）。
    - ``retryable`` 的语义按第一阶段 retry.py 的结论：429 是「退让信号」不是
      「故障信号」，重试会升级风控，所以 429 → False；只有 5xx 与网络层异常
      （超时/连接重置）才 True。
    - 5xx 不硬塞进四层：它和反爬无关，标 ``UNKNOWN`` + ``retryable=True``，
      避免被误判成「换 IP / 换渲染」。
    - 单次响应判不出行为层（③）：行为是跨请求累积出来的，必须靠埋点数据，
      这里只保留枚举值，不瞎猜。
"""
from __future__ import annotations

import ssl
from dataclasses import dataclass, field
from enum import Enum

import requests


class BlockLayer(str, Enum):
    """被拦在哪一层（NONE 表示没被拦）。"""

    NONE = "none"  # 没被拦
    REQUEST = "request"  # ① 请求层
    FINGERPRINT = "fingerprint"  # ② 特征层
    BEHAVIOR = "behavior"  # ③ 行为层
    CHALLENGE = "challenge"  # ④ 内容层
    UNKNOWN = "unknown"  # 判不出来


@dataclass
class Verdict:
    """一次诊断的结论。

    ``evidence`` 保留判定依据，方便事后复盘「为什么当时认为被限速」——
    没有依据的判定无法调参。
    """

    layer: BlockLayer
    reason: str  # 人话解释
    retryable: bool  # 是否值得重试（429 不退让 → False）
    suggestion: str  # slow_down | rotate_proxy | use_render | stop | none
    evidence: dict = field(default_factory=dict)


# 挑战特征词表：命中任意一个都说明站点在「主动挑战」，属于第 ④ 层。
#
# ⚠️ 这里只放**业界通用**的词（Cloudflare 质询、通用验证码、通用拒绝页）。
# 具体站点特有的风控文案（如某站的 `RGV587` / `环境存在异常`）属于**应用层的站点知识**，
# 不应该硬编码进通用库 —— 通过 extra_markers 参数传进来：
#
#     from briefnexus.antiblock import diagnose_response
#     v = diagnose_response(resp, extra_markers=["RGV587", "环境存在异常"])
#
# 理由：库一旦内置某站文案，下次那站改版就得发新版本；而且别的使用者被无关词干扰。
CHALLENGE_MARKERS = [
    # 通用验证码
    "验证码", "captcha", "滑动验证", "滑块", "人机验证", "verify you are human",
    # Cloudflare 质询
    "security check", "checking your browser", "cf-challenge", "just a moment",
    "cloudflare",
    # 通用拒绝（注意：不要放 "too many requests"/"请求过于频繁" ——
    # 那是 429 限速的标准响应文本，属于请求层退让信号，不是内容层挑战）
    "access denied", "forbidden",
]

# 指纹问题特征：页面只剩 JS 壳 / noscript，说明内容要靠浏览器执行 JS 才出来，
# 属于第 ② 层（请求层拿不到，得换渲染）。
FINGERPRINT_MARKERS = [
    "enable javascript", "需要启用 javascript",
    "javascript is required", "noscript",
    "window.__INITIAL_STATE__",  # 有状态但没渲染
]

# 内容长度低于这个值就当成「异常小」，参与壳页判定。2KB 是经验值：
# 正常详情页远大于此，纯壳页/空响应远小于此。
MIN_NORMAL_BYTES = 2048

# WAF 常留的响应头特征：403 时若带这些头，说明是 WAF 主动拒，不是普通权限问题。
_WAF_HEADER_NAMES = frozenset({
    "cf-ray", "cf-mitigated", "x-sucuri-id", "x-akamai-request-id",
    "x-akamai-transformed", "x-waf", "x-protected-by",
})
_WAF_SERVER_HINTS = (
    "cloudflare", "sucuri", "akamai", "cloudfront", "awselb", "imperva", "incapsula",
)


def _coerce_status(status) -> int | None:
    """把状态码收敛成 int；非法值返回 None（bool 是 int 子类，要排除）。"""
    if isinstance(status, bool) or status is None:
        return None
    if isinstance(status, int):
        return status
    try:
        return int(status)
    except (TypeError, ValueError):
        return None


def _find_markers(text: str, markers: list[str]) -> list[str]:
    """大小写不敏感地返回命中的关键词（保持词表顺序，便于稳定断言）。"""
    lowered = text.lower()
    return [marker for marker in markers if marker.lower() in lowered]


def _base_evidence(status, content_length: int, source: str) -> dict:
    """所有判定都带的公共依据：状态码、内容长度、命中关键词、来源。"""
    return {
        "source": source,
        "status": status,
        "content_length": content_length,
        "keyword": None,
        "markers": [],
    }


def _verdict(
    layer: BlockLayer,
    reason: str,
    retryable: bool,
    suggestion: str,
    evidence: dict,
) -> Verdict:
    return Verdict(
        layer=layer,
        reason=reason,
        retryable=retryable,
        suggestion=suggestion,
        evidence=evidence,
    )


def _unknown(reason: str, source: str = "unknown", status=None) -> Verdict:
    """判不出来时的统一出口（绝不因诊断本身失败而抛异常）。"""
    return _verdict(
        BlockLayer.UNKNOWN, reason, False, "人工排查",
        _base_evidence(status, 0, source),
    )


def _waf_features(headers) -> list[str]:
    """从响应头找 WAF 痕迹；headers 非法/缺失时返回空列表。"""
    features: list[str] = []
    if headers is None:
        return features
    try:
        items = list(headers.items())
    except (AttributeError, TypeError):
        return features
    for name, value in items:
        if not isinstance(name, str):
            continue
        lowered = name.lower()
        if lowered in _WAF_HEADER_NAMES:
            features.append(lowered)
        elif lowered == "server" and isinstance(value, str):
            server = value.lower()
            for hint in _WAF_SERVER_HINTS:
                if hint in server:
                    features.append(f"server:{hint}")
    return features


def _diagnose(status, body: str, headers, source: str, extra_markers=None) -> Verdict:
    """核心判定（诊断规则集中在这里，三个公开入口共用）。"""
    body = body if isinstance(body, str) else ""
    status = _coerce_status(status)
    content_length = len(body)
    evidence = _base_evidence(status, content_length, source)

    markers = list(CHALLENGE_MARKERS)
    if extra_markers:
        markers.extend(extra_markers)
    challenge_hits = _find_markers(body, markers)
    fingerprint_hits = _find_markers(body, FINGERPRINT_MARKERS)

    # 1. 2xx 且内容正常 → 没被拦。
    #    「正常」用长度兜底：详情页远大于 2KB；壳页/空响应远小于。
    if status is not None and 200 <= status < 300:
        if content_length >= MIN_NORMAL_BYTES:
            return _verdict(
                BlockLayer.NONE,
                "2xx 且内容完整，没有被拦",
                False,
                "none",
                evidence,
            )
        # 2xx 但内容异常小：只有带壳特征才算特征层；带挑战词算内容层；
        # 都没有则视为「精简页」，不算被拦（避免把正常短页面误报）。
        if fingerprint_hits:
            evidence["keyword"] = fingerprint_hits[0]
            evidence["markers"] = fingerprint_hits
            return _verdict(
                BlockLayer.FINGERPRINT,
                "2xx 但内容异常小，且命中 JS 壳特征：内容需要浏览器执行 JS 才渲染",
                False,
                "use_render",
                evidence,
            )
        if challenge_hits:
            evidence["keyword"] = challenge_hits[0]
            evidence["markers"] = challenge_hits
            return _verdict(
                BlockLayer.CHALLENGE,
                f"2xx 但内容异常小，且命中挑战关键词「{challenge_hits[0]}」",
                False,
                "stop",
                evidence,
            )
        if content_length == 0:
            return _verdict(
                BlockLayer.UNKNOWN,
                "2xx 但响应体为空，无法判断（可能是软封或异常）",
                False,
                "人工排查",
                evidence,
            )
        return _verdict(
            BlockLayer.NONE,
            "2xx 且无壳/挑战特征（内容较短但可读）",
            False,
            "none",
            evidence,
        )

    # 3. 内容层优先：只要命中验证码/挑战词，就是最贵的第 ④ 层。
    #    放在 429/403 之前，因为「两者同时出现」时挑战是升级后的状态。
    if challenge_hits:
        evidence["keyword"] = challenge_hits[0]
        evidence["markers"] = challenge_hits
        return _verdict(
            BlockLayer.CHALLENGE,
            f"命中验证码/挑战关键词「{challenge_hits[0]}」：站点在主动挑战",
            False,
            "stop",
            evidence,
        )

    # 4. 429 / 403（且没有挑战特征）→ 请求层。429 是退让信号，不重试。
    if status == 429:
        return _verdict(
            BlockLayer.REQUEST,
            "429：请求层限速，说明访问频率超过站点阈值",
            False,
            "slow_down",
            evidence,
        )
    if status == 403:
        waf = _waf_features(headers)
        if waf:
            evidence["waf"] = waf
            return _verdict(
                BlockLayer.CHALLENGE,
                "403 且响应头带 WAF 特征：被防火墙规则主动拒绝",
                False,
                "stop",
                evidence,
            )
        return _verdict(
            BlockLayer.REQUEST,
            "403：请求层拒绝，通常是 IP/UA/频率问题",
            False,
            "rotate_proxy",
            evidence,
        )

    # 5. 5xx → 服务端故障，与反爬无关，值得重试（不属于四层中的任何一层）。
    if status is not None and status >= 500:
        return _verdict(
            BlockLayer.UNKNOWN,
            f"{status} 服务端故障，与反爬无关",
            True,
            "重试",
            evidence,
        )

    # 6. 其它状态码（3xx/401/404/…）：信息不足以判定。
    return _verdict(
        BlockLayer.UNKNOWN,
        f"状态码 {status} 信息不足，无法判断被哪层拦",
        False,
        "人工排查",
        evidence,
    )


def _body_of(resp) -> str:
    """尽量从响应对象取文本；任何取值失败都退化为空串。"""
    try:
        text = getattr(resp, "text", None)
    except Exception:
        text = None
    if isinstance(text, str):
        return text
    try:
        content = getattr(resp, "content", None)
    except Exception:
        content = None
    if isinstance(content, (bytes, bytearray)):
        return bytes(content).decode("utf-8", errors="replace")
    if text is not None and not isinstance(text, (bytes, bytearray)):
        try:
            return str(text)
        except Exception:
            return ""
    return ""


def diagnose_response(resp, extra_markers=None) -> Verdict:
    """从 ``requests.Response`` 判定被哪层拦。

    判定顺序（按优先级）：
        1. 2xx 且内容正常 → NONE
        2. 2xx 但内容异常小且有壳特征 → FINGERPRINT
        3. 命中验证码/挑战关键词 → CHALLENGE
        4. 429 / 403（无挑战特征）→ REQUEST
        5. 403 且带 WAF 响应头 → CHALLENGE
        6. 5xx → UNKNOWN + retryable=True（服务端问题）
        7. 其它 → UNKNOWN

    传入 None、字符串或畸形对象都不会抛异常。
    """
    try:
        if resp is None:
            return _unknown("响应为 None，无法诊断", "response")
        # 允许直接传 HTML/文本，方便在渲染后复用同一入口。
        if isinstance(resp, (str, bytes, bytearray)):
            return diagnose_html(resp)
        status = _coerce_status(getattr(resp, "status_code", None))
        headers = getattr(resp, "headers", None)
        body = _body_of(resp)
        return _diagnose(status, body, headers, "response", extra_markers)
    except Exception as exc:  # 诊断不能再抛异常
        return _unknown(f"响应诊断内部异常：{type(exc).__name__}", "response")


def diagnose_html(html: str, status: int = 200, extra_markers=None) -> Verdict:
    """从 HTML 内容判定（用于渲染后检查，也可直接喂原始响应体）。

    与 :func:`diagnose_response` 共用同一套规则，只是没有响应头，
    因此 403 + WAF 头那条规则在这里退化为关键词判定。
    """
    try:
        if html is None:
            body = ""
        elif isinstance(html, (bytes, bytearray)):
            body = bytes(html).decode("utf-8", errors="replace")
        elif isinstance(html, str):
            body = html
        else:
            body = str(html)
        return _diagnose(status, body, None, "html", extra_markers)
    except Exception as exc:  # 诊断不能再抛异常
        return _unknown(f"HTML 诊断内部异常：{type(exc).__name__}", "html")


def diagnose_exception(exc: Exception) -> Verdict:
    """从异常判定（连接重置 / SSL / 超时 / 代理等）。

    网络层异常都是「请求还没到达或没拿到完整响应」，属于第 ① 层（换 IP /
    降频后重试），而不是特征层。TLS 握手失败尤其常见于代理质量问题，
    也归到请求层，但**不重试**：同样的出口重试大概率还是同一个失败。
    """
    try:
        if exc is None:
            return _unknown("异常为 None，无法诊断", "exception")

        evidence = _base_evidence(None, 0, "exception")
        evidence["exception_type"] = type(exc).__name__
        try:
            evidence["message"] = str(exc)[:200]
        except Exception:
            evidence["message"] = ""

        def verdict(reason: str, retryable: bool, suggestion: str) -> Verdict:
            return _verdict(BlockLayer.REQUEST, reason, retryable, suggestion, evidence)

        # 超时（含 requests 的 ConnectTimeout/ReadTimeout）→ 请求层，可重试。
        if isinstance(exc, (requests.exceptions.Timeout, TimeoutError)):
            return verdict("请求超时：网络慢或被限速", True, "slow_down")
        # TLS/SSL 握手失败：出口 IP 或 TLS 指纹可疑，换出口再试。
        if isinstance(exc, (requests.exceptions.SSLError, ssl.SSLError)):
            return verdict("TLS/SSL 握手失败：出口 IP 或 TLS 指纹可疑", False, "rotate_proxy")
        # 代理错误：代理不可用，换池子里的下一个。
        if isinstance(exc, requests.exceptions.ProxyError):
            return verdict("代理不可用：连不上代理出口", True, "rotate_proxy")
        # 连接被重置/中断：典型的 IP 级封禁或链路干扰。
        if isinstance(
            exc,
            (
                requests.exceptions.ConnectionError,
                ConnectionResetError,
                ConnectionAbortedError,
                BrokenPipeError,
                ConnectionError,
            ),
        ):
            return verdict("连接被重置/中断：常见于 IP 级封禁或链路干扰", True, "rotate_proxy")
        # HTTPError 自带状态码，但这里拿不到响应体，让调用方改用响应诊断。
        if isinstance(exc, requests.exceptions.HTTPError):
            return verdict("HTTP 错误（带状态码），请用 diagnose_response 看具体层", False, "人工排查")
        # 其它 requests 异常：仍属请求层，可重试。
        if isinstance(exc, requests.exceptions.RequestException):
            return verdict("请求异常（网络/协议层）", True, "rotate_proxy")

        return _unknown(
            f"未识别的异常类型 {type(exc).__name__}，无法判断被哪层拦",
            "exception",
        )
    except Exception as inner:  # 诊断不能再抛异常
        return _unknown(f"异常诊断内部异常：{type(inner).__name__}", "exception")
