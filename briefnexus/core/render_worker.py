"""
渲染 worker — 独立子进程入口(在 playwright venv 内运行)

用法: <venv-python> render_worker.py <url> [--timeout 30] [--cookies-stdin]
stdout: 单行 JSON {"ok","html","final_url","status_code","error"}

设计约束:
- playwright 延迟 import(函数内), venv 未装 playwright 时归一为 error JSON
- headless chromium, 每请求 launch → context → add_cookies(可选) → goto →
  content → browser.close(用完即关)
- cookie 经 stdin JSON 传入(--cookies-stdin 标志, 非 argv), 避免 `ps` 泄漏;
  仅显式请求才读 stdin, 避免继承 stdin 时阻塞
- goto 超时/networkidle 永不触发(长轮询页)均不阻塞: 捕获后继续取 page.content()
- add_cookies 失败 → 固定通用文案(绝不 echo 原始异常, 防 cookie 值泄漏),
  等价无 cookie 继续渲染
- 任何异常只进 error 字段, 不吐堆栈到 stdout, 进程绝不崩溃
"""
import argparse
import json
import logging
import sys

logger = logging.getLogger(__name__)


def _log_guard_failure(exc: Exception) -> None:
    """SSRF 守卫自身异常：记录但不外抛（已按阻断处理）。"""
    logger.warning("SSRF 守卫异常，已阻断该请求：%s", type(exc).__name__)


def _goto(page, url: str, timeout: float):
    """goto(domcontentloaded)。失败/超时返回 None, 不阻塞(仍尝试取部分 DOM)"""
    try:
        return page.goto(url, timeout=int(timeout * 1000), wait_until="domcontentloaded")
    except Exception:
        return None


def _wait_networkidle(page, timeout: float) -> None:
    """networkidle 等待, 钳制 min(timeout, 10)s; 长轮询页永不触发时静默返回"""
    try:
        page.wait_for_load_state("networkidle", timeout=int(min(timeout, 10.0) * 1000))
    except Exception:
        return


def _render(url: str, timeout: float, cookies: list[dict] | None = None,
            allow_private: bool = False) -> dict:
    """渲染 URL → 结果 dict。launch 失败等异常向上传播给 main 统一捕获。"""
    # 延迟 import: 仅在本 venv 具备 playwright 时可用
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            error = ""
            if cookies:
                try:
                    context.add_cookies(cookies)
                except Exception:
                    # 固定通用文案, 绝不 echo 原始异常(可能含 cookie 值) →
                    # 等价无 cookie 渲染, 由采集器反爬判定兜底
                    error = "cookie 注入失败(域/格式不匹配)"
            page = context.new_page()
            # SSRF 防护（浏览器层）：goto 会跟重定向、页面还会自行发子资源请求。
            # 只在入口校验 URL 挡不住「首跳公网 → 302 到 169.254.169.254」。
            # 这里对每个请求（含重定向链与子资源）做一次校验，不安全的直接 abort。
            _install_ssrf_guard(page, allow_private)
            # domcontentloaded 即返回; load 级等待由下方 networkidle 钳制
            resp = _goto(page, url, timeout)
            _wait_networkidle(page, timeout)
            html = page.content()
            return {
                "ok": bool(html and html.strip()),
                "html": html,
                "final_url": page.url,
                "status_code": resp.status if resp is not None else 0,
                "error": error,
            }
        finally:
            browser.close()


def _install_ssrf_guard(page, allow_private: bool) -> None:
    """在浏览器层拦住指向内网/回环/云元数据的请求。

    Playwright 的 ``page.route`` 能看到每个请求（包括重定向后的 URL 与子资源），
    这是入口处校验做不到的。校验失败一律 abort，不把内网内容交给页面。
    """
    try:
        from briefnexus.core.urlguard import is_safe_url
    except Exception as exc:      # 守卫不可用 = 防护失效，宁可拒绝渲染
        logger.warning("SSRF 守卫模块不可用，渲染已禁用：%s", type(exc).__name__)
        raise

    def _handler(route):
        try:
            target = route.request.url
            # data: / blob: / about: 等非 http(s) 不适用网络出口校验，直接放行
            if not target.startswith(("http://", "https://")):
                route.continue_()
                return
            safe, _reason = is_safe_url(target, allow_private=allow_private)
            if safe:
                route.continue_()
            else:
                route.abort()
        except Exception as exc:
            # 守卫自身出错时宁可阻断，不放行（并记日志，避免静默）
            _log_guard_failure(exc)
            try:
                route.abort()
            except Exception as abort_exc:
                logger.debug("abort 失败（不影影响阻断意图）：%s", type(abort_exc).__name__)

    try:
        page.route("**/*", _handler)
    except (AttributeError, TypeError) as exc:
        # 测试替身/旧版 playwright 无 route：跳过浏览器层守卫（不阻断渲染）
        logger.debug("浏览器层 SSRF 守卫未安装（%s）", type(exc).__name__)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="playwright 渲染 worker")
    parser.add_argument("url", help="要渲染的 URL")
    parser.add_argument("--timeout", type=float, default=30.0, help="渲染超时秒数")
    parser.add_argument("--cookies-stdin", action="store_true",
                        help='从 stdin 读取 JSON {"cookies": [...]} 注入浏览器 context')
    parser.add_argument("--allow-private", action="store_true",
                        help="允许渲染回环/私有地址（默认禁止，防 SSRF）")
    args = parser.parse_args(argv)

    cookies = None
    if args.cookies_stdin:  # 仅显式请求才读 stdin, 避免继承 stdin 时阻塞
        try:
            raw = sys.stdin.read()
            cookies = (json.loads(raw).get("cookies") or None) if raw.strip() else None
        except Exception:
            cookies = None  # 坏 stdin JSON → 忽略, 无 cookie 渲染(fail-closed)

    result = {"ok": False, "html": "", "final_url": "", "status_code": 0, "error": ""}
    try:
        result = _render(args.url, args.timeout, cookies, args.allow_private)
    except Exception as e:  # 任何异常归一为 error JSON, 不崩溃
        result = {"ok": False, "html": "", "final_url": "",
                  "status_code": 0, "error": str(e)[:500]}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
