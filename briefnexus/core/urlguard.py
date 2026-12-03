"""URL 安全护栏 — 拦截指向回环/内网/链路本地的请求（SSRF 防护）。

BF 是会被别人部署的工具库，防护必须做在库里，不能指望调用方每次都记得
校验。本模块只依赖标准库（``ipaddress`` / ``socket`` / ``urllib.parse``）。

拦截类别：
  1. 回环：``127.0.0.0/8``、``::1``、``localhost``、``0.0.0.0``
  2. 私有：``10.0.0.0/8``、``172.16.0.0/12``、``192.168.0.0/16``、``fc00::/7``
  3. 链路本地：``169.254.0.0/16``（含云元数据 ``169.254.169.254``）、``fe80::/10``
  4. 非 HTTP(S)：``file://``、``ftp://``、``gopher://``、``dict://`` 等
  5. 无主机名：``http:///path``、相对 URL

设计取舍：
  - 域名先 ``getaddrinfo`` 解析、再逐个判断 IP，防止 DNS 重绑定到内网；
    只要有一个解析结果是受限地址就拒绝（轮询 DNS 不能当绕过手段）。
  - 解析失败（域名不存在 / DNS 临时故障）→ **拒绝**（fail-closed）。
    早期版本是 fail-open（交给后续请求自然失败），但那给了 DNS rebinding 口子：
    先回解析失败、再在真实建连时回内网 IP。宁可误杀不存在的域名，也不放行。
  - 错误原因只描述类别，不回显解析出的 IP，避免把内网拓扑泄露给调用方。
  - 解析与真正建连之间仍有 TOCTOU 窗口；彻底消除需要在连接层固定已校验
    的 IP，那属于部署策略，本库只提供「快速拒绝」这一层。
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

_HTTP_SCHEMES = frozenset({"http", "https"})

IPvAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class UnsafeURLError(ValueError):
    """URL 指向受限地址（回环/私有/链路本地/非 HTTP）时抛出。"""


def is_safe_url(url: str, *, allow_private: bool = False) -> tuple[bool, str]:
    """判断 URL 是否可安全请求，返回 ``(是否安全, 原因)``。

    原因仅在不安全时非空。``allow_private=True`` 放行所有 IP 限制（自建内网
    采集场景），但「仅 HTTP(S)」与「必须有主机名」两条仍然生效。
    """
    if not isinstance(url, str) or not url.strip():
        return False, "URL 为空或不是字符串"

    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False, "URL 无法解析"

    scheme = (parsed.scheme or "").lower()
    if scheme not in _HTTP_SCHEMES:
        return False, "仅支持 http/https 协议"

    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return False, "URL 缺少主机名"

    if allow_private:
        return True, ""

    if host == "localhost" or host.endswith(".localhost"):
        return False, "目标地址指向回环地址"

    # 字面量 IP 无需解析；域名交给 DNS（防止域名解析到内网）。
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    if literal is not None:
        return _verdict(literal)
    return _verdict_hostname(host)


def ensure_safe_url(url: str, *, allow_private: bool = False) -> None:
    """不安全时抛 :class:`UnsafeURLError`，安全则静默返回。"""
    safe, reason = is_safe_url(url, allow_private=allow_private)
    if not safe:
        raise UnsafeURLError(reason or "URL 不安全")


def _verdict_hostname(host: str) -> tuple[bool, str]:
    """解析域名并逐个判断 IP。

    DNS 解析失败 → 拒绝（fail-closed）。之前「解析失败视为安全」在库层可以理解
    （让请求自然失败），但在**安全边界**上是错的：一个能控制 DNS 的调用方
    可以先返回解析失败再在真实建连时返回内网 IP（DNS rebinding）。
    调用方拿到「错误：域名无法解析」比拿到一个可能穿透的放行更安全。
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return False, "域名无法解析"

    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]  # 去掉 IPv6 zone id
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        safe, reason = _verdict(ip)
        if not safe:
            return False, reason
    return True, ""


# 模块级常量：_verdict 对每个解析出的 IP 都要跑一遍，反复构造 Network 对象是纯浪费
_NAT64_NET = ipaddress.IPv6Network("64:ff9b::/96")
_SIX_TO_FOUR_NET = ipaddress.IPv6Network("2002::/16")
_TEREDO_NET = ipaddress.IPv6Network("2001::/32")

# IPv4 特殊用途网段（is_private 不覆盖但同样不该被外部抓取方直达）
_IPV4_SPECIAL = (
    ipaddress.IPv4Network("240.0.0.0/4"),    # 保留（含 255.255.255.255 广播）
    ipaddress.IPv4Network("192.0.0.0/24"),    # IETF 协议分配
    ipaddress.IPv4Network("198.18.0.0/15"),   # 基准测试用
    ipaddress.IPv4Network("192.88.99.0/24"),  # 6to4 中继（废弃）
)


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """取出 IPv6 里包裹的 IPv4 地址（各种过渡机制都要覆盖）。

    只处理 ipv4_mapped 会漏掉这几种可用来绕过黑名单的写法：
      - NAT64          64:ff9b::/96   → 低 32 位是 IPv4
      - 6to4           2002::/16      → 第 3-4 段是 IPv4
      - IPv4-compatible ::a.b.c.d     （已废弃，但解析器仍接受）
      - ISATAP         ...:5efe:a.b.c.d / ...:0:5efe:w.x.y.z
    返回 None = 不是已知的内嵌形式。
    """
    packed = ip.packed                       # 16 bytes
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped

    # NAT64 64:ff9b::/96 与 IPv4-compatible ::/96（最后 4 字节即 IPv4）
    # ⚠️ 只认「前 96 位全 0 且低 32 位不为 0/1」的 compatible 形式：
    #    ::  (全 0) 是 unspecified，::1 是 loopback，两者都由标准库属性判定，
    #    不能当作内嵌 IPv4 重映射（否则 ::1 会被当成 0.0.0.1）。
    if ip in _NAT64_NET:
        return ipaddress.IPv4Address(packed[12:16])
    if packed[:12] == b"\x00" * 12:
        last = packed[12:16]
        if last not in (b"\x00\x00\x00\x00", b"\x00\x00\x00\x01"):
            return ipaddress.IPv4Address(last)

    # 6to4 2002::/16：第 3-4 字节即 IPv4
    if ip in _SIX_TO_FOUR_NET:
        return ipaddress.IPv4Address(packed[2:6])

    # ISATAP：接口标识以 0000:5efe 或 0200:5efe 结尾，其后是 IPv4
    if packed[8:12] in (b"\x00\x00\x5e\xfe", b"\x02\x00\x5e\xfe"):
        return ipaddress.IPv4Address(packed[12:16])

    # Teredo 2001::/32：客户端公网 IPv4 在最后 4 字节（按位取反存储）
    if ip in _TEREDO_NET:
        return ipaddress.IPv4Address(bytes(b ^ 0xFF for b in packed[12:16]))

    return None


def _verdict(ip: IPvAddress) -> tuple[bool, str]:
    """单个 IP 的判定；错误原因不包含 IP 本身。"""
    # IPv6 里包裹的 IPv4（mapped / NAT64 / 6to4 / ISATAP / compatible）
    # 一律按内嵌 IPv4 判定，否则 127.0.0.1 换个写法就能绕过。
    if isinstance(ip, ipaddress.IPv6Address):
        inner = _embedded_ipv4(ip)
        if inner is not None:
            ip = inner

    if ip.is_loopback:
        return False, "目标地址指向回环地址"
    if ip.is_unspecified:
        return False, "目标地址未指定（0.0.0.0 或 ::）"
    if ip.is_link_local:
        return False, "目标地址属于链路本地网段（含云元数据端点）"
    if ip.is_private:
        return False, "目标地址属于私有网段"
    # is_private 不覆盖的保留/特殊用途网段（部分云厂商在这里放元数据）
    if isinstance(ip, ipaddress.IPv4Address):
        for net in _IPV4_SPECIAL:
            if ip in net:
                return False, "目标地址属于保留/特殊用途网段"
    return True, ""
