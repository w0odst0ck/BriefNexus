"""采集器健康巡检（库级能力）。

只负责「跑一遍、拿结果」，不负责打印/写文件/退出码——那是调用方的事。

用法::

    from briefnexus.healthcheck import check_collectors

    results = check_collectors(domain="finance", timeout=20)
    for r in results:
        print(r.source, r.status, r.items)

设计取舍：
    - 会话由 ``briefnexus.antiblock.SessionFactory`` 构造（复用节流/UA/代理），
      需要渲染时再用 ``RenderAwareSession`` 包一层；是否渲染由调用方整体指定，
      不再逐源读取 sources.yaml 的结构。
    - 每源独立捕获异常 + daemon 线程外层硬超时：单源挂死/抛错不串扰其它源。
    - 纯函数：不 print、不写文件、不 sys.exit。
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass

from briefnexus.antiblock import SessionFactory
from briefnexus.core.registry import get_collector_classes, instantiate_collectors

# 库自带的默认可选源配置（不是业务目录）
DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "config", "sources.yaml"
)


@dataclass
class CheckResult:
    """单个采集器的巡检结果。"""

    source: str
    display_name: str = ""
    domains: str = ""
    status: str = "ok"          # ok | failed
    items: int = 0
    duration: float = 0.0
    error: str | None = None


def _load_default_config() -> dict:
    """读取库自带的 sources.yaml；缺失或解析失败时退化为空配置。"""
    if not os.path.exists(DEFAULT_CONFIG_PATH):
        return {}
    try:
        import yaml
        with open(DEFAULT_CONFIG_PATH, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except ImportError:  # pragma: no cover - pyyaml 是硬依赖
        return {}
    except Exception:     # 配置坏了不该让巡检整体失败
        return {}


def _error_summary(exc: BaseException) -> str:
    """异常摘要：类名 + 消息截断，避免超长消息撑爆调用方的展示。"""
    msg = str(exc).strip() or type(exc).__name__
    return f"{type(exc).__name__}: {msg[:200]}"


def _crawl_once(collector, sess, timeout: float):
    """在 daemon 线程中调用 crawl，外层硬超时兜底。

    返回 ``(items, None)`` 正常；超时返回 ``(None, "TimeoutError: ...")``；
    crawl 抛任意异常则返回 ``(None, 异常摘要)``。daemon 线程不阻止进程退出，
    单源超时后即放弃，不串扰后续巡检。
    """
    box = {}

    def _target():
        try:
            box["items"] = collector.crawl(sess)
        except Exception as e:   # 采集器抛任何普通异常都记 failed；
            # 不用 BaseException：那会吞掉 KeyboardInterrupt/SystemExit，
            # 用户按 Ctrl-C 就停不下来了。
            box["error"] = _error_summary(e)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return None, f"TimeoutError: crawl 超过 {timeout}s"
    return box.get("items"), box.get("error")


def _make_session(*, render: bool, allow_private: bool, factory: SessionFactory,
                  render_timeout: float = 30.0):
    """构造单源会话；render=True 时用 RenderAwareSession 包一层。"""
    sess = factory.build()
    if not render:
        return sess
    # 延迟 import：不渲染的调用方零开销，render 模块不可用时也不影响静态源
    from briefnexus.core.render import RenderAwareSession, RenderExecutor

    return RenderAwareSession(
        sess, RenderExecutor(default_timeout=render_timeout),
        timeout=render_timeout, allow_private=allow_private,
    )


def check_collectors(
    *,
    domain: str | None = None,
    timeout: float = 20.0,
    interval: float = 2.0,
    config: dict | None = None,
    render: bool = False,
    allow_private: bool = False,
    on_progress=None,
) -> list[CheckResult]:
    """逐个启用采集器实测，返回结果列表。

    Args:
        domain: 按领域过滤（逗号组合）。
        timeout: 单源外层硬超时秒数（必须 > 0）。
        interval: 源之间间隔秒数（>= 0）；最后一个源之后不再等待。
        config: 配置字典；``None`` 时加载库自带的 sources.yaml。
        render: 是否用渲染会话（调用方整体指定）。
        allow_private: 是否允许访问回环/私网（仅渲染路径生效）。
        on_progress: 每测完一个回调一次 ``callable(CheckResult) -> None``。

    Raises:
        ValueError: timeout <= 0 或 interval < 0。

    Returns:
        按注册顺序排列的 ``CheckResult`` 列表；无可用采集器时为空列表。
    """
    if timeout <= 0:
        raise ValueError(f"timeout 必须 > 0（收到 {timeout}）")
    if interval < 0:
        raise ValueError(f"interval 必须 >= 0（收到 {interval}）")

    cfg = _load_default_config() if config is None else config
    classes = get_collector_classes(cfg, domains=domain)
    collectors = instantiate_collectors(cfg, domains=domain)
    factory = SessionFactory()

    results: list[CheckResult] = []
    for i, collector in enumerate(collectors):
        name = collector.source_name or type(collector).__name__
        display = collector.display_name or name
        cls = classes.get(name) or type(collector)
        domains = ",".join(getattr(cls, "domains", []) or [])

        start = time.monotonic()
        try:
            sess = _make_session(render=render, allow_private=allow_private,
                                 factory=factory)
        except Exception as e:  # 会话构造失败也只算该源失败
            items, error = None, _error_summary(e)
        else:
            items, error = _crawl_once(collector, sess, timeout)
        duration = time.monotonic() - start

        if error:
            result = CheckResult(
                source=name, display_name=display, domains=domains,
                status="failed", items=0, duration=round(duration, 3), error=error,
            )
        else:
            result = CheckResult(
                source=name, display_name=display, domains=domains,
                status="ok", items=len(items or []), duration=round(duration, 3),
            )

        results.append(result)
        if on_progress is not None:
            on_progress(result)

        if interval > 0 and i < len(collectors) - 1:
            time.sleep(interval)

    return results
