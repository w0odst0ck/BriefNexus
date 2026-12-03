"""
FastAPI 入口 — BriefNexus 通用采集平台 HTTP API

启动:
  uvicorn platform.app:app          # 默认 host/port 来自 platform_config.yaml
  python -m platform.app

接口(严格按选型书 3.1;路由加 /v1 前缀,旧无前缀路径保留兼容,同 handler 并存):
  POST   /v1/collect            提交异步任务 → 201 {task_id}(旧路径 /collect 兼容)
  POST   /v1/collect/sync       同步执行小任务(<30s)
  GET    /v1/tasks/{id}         任务状态(不含 items)
  GET    /v1/tasks/{id}/items   分页拉取结果(?offset=&limit=&consume=)
  POST   /v1/tasks/{id}/cancel  取消(pending/running)
  POST   /v1/tasks/{id}/retry   失败任务重跑 → pending
  GET    /v1/sources            列出启用源
  GET    /v1/healthz            健康检查(db + worker 心跳)
"""
import hashlib
import inspect
import json
import logging
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager

# 兼容 `python platform/app.py` 直接运行: 将项目根加入 sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 与 briefnexus CLI 保持环境变量兼容(采集器 import 时可能需要 .env)
from scripts._dotenv import load_project_env

load_project_env()

from platform import config, delivery, scheduler
from platform import memory_store as store
from platform.scheduler import Scheduler

from briefnexus.core.urlguard import is_safe_url
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

logger = logging.getLogger("platform.api")

SYNC_TIMEOUT_S = 30  # /collect/sync 最大阻塞时长
ITEM_PAGE_MAX = 500  # items 分页 limit 上限
URL_FETCH_TIMEOUT_S = 90  # /v1/url 上限（渲染降级可能跑 60s+）


class CollectorSpec(BaseModel):
    """随请求传入的源本体: module 引用 或 code 内联,二选一"""
    module: str | None = None   # "module.path:ClassName" 模块引用
    code: str | None = Field(None, max_length=65536)  # 内联源码上限 64KB(防 DB/内存滥用)


class CollectRequest(BaseModel):
    """提交采集任务请求体"""
    source: str | None = None       # 可选别名: 查配置,查不到 422
    collector: CollectorSpec | None = None  # 源本体(module 或 code 二选一)
    params: dict | None = None
    domain: str | None = None
    callback_url: str | None = None


# ---------- PARAM_SCHEMA 校验 ----------

def validate_params(cls, params: dict) -> str | None:
    """按采集器类声明的 PARAM_SCHEMA 校验参数;未声明 → 宽松模式(返回 None)。

    PARAM_SCHEMA 形如: {"max_age": {"type": "int", "min": 1, "max": 90}}
    不通过返回错误消息(HTTP 422 detail),通过返回 None。
    """
    schema = getattr(cls, "PARAM_SCHEMA", None)
    if not schema:
        return None  # 宽松模式: 现有 8 源未声明 schema,不校验
    for key, rule in schema.items():
        if key not in params:
            continue  # 可选参数,缺省不校验
        value = params[key]
        typ = rule.get("type", "int")
        if typ == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                return f"param {key}: must be int"
            if "min" in rule and value < rule["min"]:
                return f"param {key}: must be >= {rule['min']}"
            if "max" in rule and value > rule["max"]:
                return f"param {key}: must be <= {rule['max']}"
        elif typ == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return f"param {key}: must be float"
            if "min" in rule and value < rule["min"]:
                return f"param {key}: must be >= {rule['min']}"
            if "max" in rule and value > rule["max"]:
                return f"param {key}: must be <= {rule['max']}"
        elif typ == "str":
            if not isinstance(value, str):
                return f"param {key}: must be str"
        elif typ == "bool":
            if not isinstance(value, bool):
                return f"param {key}: must be bool"
    return None


# ---------- 响应转换 ----------

def _source_health(src: dict) -> dict:
    """源健康态：由近 30 天任务记录推导，不额外发请求。

    四态：
      unknown  —— 从未跑过（新源 / 只配不用）
      healthy  —— 最近一次成功，且失败率 < 30%
      degraded —— 最近一次失败，或失败率 >= 30%
      idle     —— 有记录但无终态（跑过但都被取消）
    """
    total = int(src.get("total_count") or 0)
    ok = int(src.get("success_count") or 0)
    fail = int(src.get("fail_count") or 0)
    last = src.get("last_status")

    if total == 0:
        return {"state": "unknown", "runs": 0, "success": 0, "failed": 0,
                "fail_rate": None, "last_status": None, "last_error": None}

    settled = ok + fail
    rate = round(fail / settled, 3) if settled else None

    if settled == 0:
        state = "idle"
    elif last == "failed" or (rate is not None and rate >= 0.3):
        state = "degraded"
    else:
        state = "healthy"

    return {"state": state, "runs": total, "success": ok, "failed": fail,
            "fail_rate": rate, "last_status": last,
            "last_error": src.get("last_error")}


def _module_available(name: str) -> bool:
    """依赖是否已安装(用于能力自描述，不 import 具体符号)。"""
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _render_available() -> bool:
    """CDP 渲染是否可用。

    渲染走**独立 venv 的子进程**（BN_RENDER_PYTHON），playwright 不装在本服务 venv 里，
    所以不能用 _module_available("playwright") 判断——必须去子进程解释器里验。
    只看解释器存在是不够的：playwright 包缺失时渲染照样失败。
    """
    try:
        from briefnexus.core.render import _default_render_python
        py = _default_render_python()
    except Exception:
        return False
    if not os.path.exists(py):
        return False
    try:
        r = subprocess.run([py, "-c", "import playwright"], capture_output=True,
                           timeout=10, check=False)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def item_to_api(row: dict) -> dict:
    """DB items 行 → API 响应(NewsItem 协议泛化版,透传 raw_data)"""
    raw = row.get("raw_data")
    try:
        raw = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, TypeError):
        raw = {}
    return {
        "title": row["title"],
        "url": row["url"],
        "summary": row["summary"],
        "source": row["source"],
        "domain": row["domain"],
        "sector": row["sector"],
        "type": row["type"],
        "date_str": row["date_str"],
        "raw_data": raw,
    }


def task_to_api(task: dict) -> dict:
    """tasks 行 → API 响应(不含 items;archived=1 表示已归档,结果已被清理)

    traceback/collector_log 非空时才透出(避免污染无失败任务的响应形状)。
    """
    body = {
        "task_id": task["id"],
        "status": task["status"],
        "source": task["source"],
        "created_at": task["created_at"],
        "finished_at": task["finished_at"],
        "error": task["error"],
        "items_count": task["items_count"],
        "archived": bool(task.get("archived", 0)),
    }
    if task.get("traceback"):
        body["traceback"] = task["traceback"]
    if task.get("collector_log"):
        body["collector_log"] = task["collector_log"]
    if task.get("items_truncated"):
        body["items_truncated"] = True
    if task.get("callback_status"):
        body["callback_status"] = task["callback_status"]
    return body


# ---------- 应用工厂 ----------

def create_app(cfg: dict | None = None, scheduler_opts: dict | None = None) -> FastAPI:
    """创建应用。

    Args:
        cfg: 配置 dict;None 时从 platform_config.yaml 加载(生产)
        scheduler_opts: Scheduler 构造覆盖(测试用,如 retry_delays/poll_interval)
    """
    if cfg is not None:
        config.set_config(cfg)
    else:
        config.load_config()
    server = config.get_server_config()
    callback_cfg = config.get_callback_config()

    opts = dict(scheduler_opts or {})
    opts.setdefault("max_workers", server["max_workers"])
    opts.setdefault("task_timeout_s", server["task_timeout_s"])
    opts.setdefault("callback_timeout_s", callback_cfg["timeout_s"])
    opts.setdefault("callback_retry_delays", callback_cfg["retry_delays"])
    sched = Scheduler(**opts)

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        storage = config.get_storage_config()
        store.init_store(ttl_seconds=storage["ttl_seconds"],
                         max_tasks=storage["max_tasks"],
                         max_items_per_task=storage["max_items_per_task"],
                         free_on_full_consume=storage["free_on_full_consume"])
        sched.start()
        try:
            yield
        finally:
            sched.stop()

    app = FastAPI(title="BriefNexus 通用采集平台", version="0.1.0", lifespan=_lifespan)
    app.state.scheduler = sched

    # 路由统一挂到 router: 每个端点同时注册 /v1/* 与旧无前缀路径(同 handler 并存)
    router = APIRouter()

    def _submit_task(req: CollectRequest) -> str:
        """校验 source/collector + params → 创建 pending 任务,返回 task_id

        校验链:
          - collector 有值 → module/code 二选一(都空/都填 422);
            code 需 ALLOW_INLINE_CODE=true 且通过 AST 安全检查(exec 前)
          - source 有值 → 查配置(命中则用,查不到 422「源未注册」)
          - 都空 → 422
        任务存储: collector_spec JSON(module/code/version)写入 tasks 列。
        """
        collector_spec = None
        if req.collector is not None:
            spec = req.collector
            if (spec.module is None) == (spec.code is None):
                raise HTTPException(status_code=422,
                                    detail="collector.module 与 collector.code 必须二选一")
            if spec.code is not None:
                if not config.is_inline_code_enabled():
                    raise HTTPException(
                        status_code=422,
                        detail="代码内联未启用（ALLOW_INLINE_CODE=true 开启，仅限本机）")
                try:
                    cls_or_fn, source_name = scheduler.resolve_inline_collector(spec.code)
                except scheduler.InlineCodeBlocked as e:
                    raise HTTPException(status_code=422,
                                        detail=f"collector.code 含禁止操作: {e}") from e
                except ValueError as e:
                    raise HTTPException(status_code=422, detail=str(e)) from e
                code_hash = hashlib.sha256(spec.code.encode("utf-8")).hexdigest()
                collector_spec = json.dumps(
                    {"code": spec.code, "version": code_hash}, ensure_ascii=False)
                # 类式内联同样支持 PARAM_SCHEMA 校验
                if inspect.isclass(cls_or_fn):
                    err = validate_params(cls_or_fn, req.params or {})
                    if err:
                        raise HTTPException(status_code=422, detail=err)
            else:
                # collector.module 引用: 调用方代码已部署到平台可访问路径
                # (collectors_extra_dirs / sys.path)——受信部署前提,import 时执行模块
                # 顶层代码。安全模型: 平台绑定 127.0.0.1 + 受信调用方,与内联同风险等级。
                try:
                    cls = config.resolve_collector_class(spec.module)
                except Exception as e:
                    logger.error("collector.module 解析失败 %s: %s", spec.module, e)
                    raise HTTPException(status_code=422,
                                        detail=f"collector.module 解析失败: {spec.module}") from e
                source_name = getattr(cls, "source_name", "") or spec.module
                collector_spec = json.dumps({"module": spec.module}, ensure_ascii=False)
                err = validate_params(cls, req.params or {})
                if err:
                    raise HTTPException(status_code=422, detail=err)
        elif req.source is not None:
            info = config.get_source_info(req.source)
            if info is None:
                raise HTTPException(status_code=422,
                                    detail=f"源未注册: {req.source}，请用 collector 字段传入")
            try:
                cls = config.resolve_collector_class(info["module"])
            except Exception as e:
                logger.error("源 %s 类解析失败: %s", req.source, e)
                raise HTTPException(status_code=500, detail=f"source module error: {req.source}") from e
            err = validate_params(cls, req.params or {})
            if err:
                raise HTTPException(status_code=422, detail=err)
            source_name = req.source
        else:
            raise HTTPException(status_code=422, detail="必须提供 source 或 collector")
        if req.callback_url is not None:
            err = delivery.validate_callback_url(req.callback_url)
            if err:
                raise HTTPException(status_code=422, detail=err)
        try:
            return store.create_task(source_name, req.params or {}, req.domain,
                                     req.callback_url, collector_spec=collector_spec)
        except store.CapacityError:
            raise HTTPException(status_code=429,
                                detail="内存任务表已满，请稍后重试") from None

    @router.post("/collect", status_code=201)
    @router.post("/v1/collect", status_code=201)
    def collect(req: CollectRequest):
        """提交异步采集任务"""
        task_id = _submit_task(req)
        return {"task_id": task_id}

    @router.post("/collect/sync")
    @router.post("/v1/collect/sync")
    def collect_sync(req: CollectRequest):
        """同步执行小任务(<30s): 阻塞等待终态后直接返回结果"""
        task_id = _submit_task(req)
        deadline = time.time() + SYNC_TIMEOUT_S
        while True:
            task = store.get_task(task_id)
            items = []
            if task["status"] == store.STATUS_DONE:
                rows = store.get_items(task_id, 0, ITEM_PAGE_MAX)
                items = [item_to_api(r) for r in rows]
            if task["status"] in store.TERMINAL_STATUSES or time.time() >= deadline:
                store.free_items(task_id)  # 交付即清: 响应体返回后立即释放 items
                return {"task_id": task_id, "status": task["status"],
                        "items": items, "items_count": task["items_count"]}
            time.sleep(0.2)

    @router.post("/v1/url")
    def fetch_url(payload: dict):
        """傻瓜式：给一个网址，直接返回抽取结果。

        不需要知道 collector/module/task_id；内部提交任务 + 等待 + 拉结果 + 释放。

        Body: {"url": "https://...", "force_render": false, "max_chars": 50000}
        返回: {url, title, method, extractor, elapsed_s, text, links, images, status}
        """
        url = (payload.get("url") or "").strip()
        if not url:
            raise HTTPException(status_code=422, detail="缺必填字段 url")
        # SSRF 防护：与库层同源，回环/私有/链路本地/非 HTTP(S)/无主机名一律 400。
        # allow_private 需显式开启（默认 False）：自托管部署要抓本机/内网时才传。
        allow_private = bool(payload.get("allow_private", False))
        safe, reason = is_safe_url(url, allow_private=allow_private)
        if not safe:
            raise HTTPException(status_code=400, detail=f"URL 不安全：{reason}")

        params = {
            "url": url,
            "force_render": bool(payload.get("force_render", False)),
            "include_links": bool(payload.get("include_links", True)),
            "include_images": bool(payload.get("include_images", True)),
            "allow_private": allow_private,
        }
        if payload.get("max_chars"):
            params["max_chars"] = int(payload["max_chars"])

        req = CollectRequest(
            collector=CollectorSpec(
                module="briefnexus.collectors.generic_url:GenericUrlCollector"),
            params=params,
        )
        task_id = _submit_task(req)

        # 渲染降级可能跑到 60s，给比 sync 接口更宽的上限
        deadline = time.time() + URL_FETCH_TIMEOUT_S
        while True:
            task = store.get_task(task_id)
            if task["status"] == store.STATUS_DONE:
                rows = store.get_items(task_id, 0, 1)
                store.free_items(task_id)
                if not rows:
                    return {"url": url, "status": "empty", "error": "未抽到内容"}
                item = item_to_api(rows[0])
                raw = item.get("raw_data") or {}
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except ValueError:
                        raw = {}
                # 采集器用 type=error 的 Item 传递明确失败原因（如 HTTP 404），
                # 不能把这类结果当 status=ok 返回，否则调用方会拿到错误页当正文
                if item.get("type") == "error":
                    return {"url": url, "status": "failed",
                            "error": raw.get("error") or "抓取失败",
                            "method": raw.get("method"), "text_chars": 0}
                return {
                    "url": url,
                    "status": "ok",
                    "title": item.get("title", ""),
                    "method": raw.get("method"),
                    "extractor": raw.get("extractor"),
                    "elapsed_s": raw.get("elapsed_s"),
                    "quality": raw.get("quality", "good"),
                    "text": raw.get("text", ""),
                    "text_chars": raw.get("text_chars", 0),
                    # 正文超过 max_chars 时告知调用方：拿到的是截断版而非全文
                    "truncated": bool(raw.get("truncated")),
                    "full_chars": raw.get("full_chars"),
                    "links": raw.get("links", []),
                    "images": raw.get("images", []),
                }
            if task["status"] in store.TERMINAL_STATUSES or time.time() >= deadline:
                store.free_items(task_id)
                return {"url": url, "status": task["status"],
                        "error": task.get("error") or "抓取失败或超时"}
            time.sleep(0.3)

    @router.get("/v1/quick")
    def quick_fetch(source: str, params: str | None = None):
        """傻瓜式：按预置源名直接拿数据（跳过 task_id 轮询）。

        例: GET /v1/quick?source=cninfo
            GET /v1/quick?source=cninfo&params={\"max_age\":3}
        仅适用于短任务（<30s）；长任务请用 /v1/collect。
        """
        p = {}
        if params:
            try:
                p = json.loads(params)
            except ValueError:
                raise HTTPException(status_code=422, detail="params 必须是合法 JSON") from None
        req = CollectRequest(source=source, params=p or None)
        task_id = _submit_task(req)
        deadline = time.time() + SYNC_TIMEOUT_S
        while True:
            task = store.get_task(task_id)
            if task["status"] in store.TERMINAL_STATUSES or time.time() >= deadline:
                rows = store.get_items(task_id, 0, ITEM_PAGE_MAX)
                store.free_items(task_id)
                return {"source": source, "status": task["status"],
                        "items": [item_to_api(r) for r in rows],
                        "items_count": task["items_count"],
                        "error": task.get("error")}
            time.sleep(0.2)

    @router.get("/tasks/{task_id}")
    @router.get("/v1/tasks/{task_id}")
    def get_task(task_id: str):
        """任务状态(不含 items,结果走 /items 分页)"""
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
        return task_to_api(task)

    @router.get("/tasks/{task_id}/items")
    @router.get("/v1/tasks/{task_id}/items")
    def get_task_items(task_id: str, offset: int = 0, limit: int = 50, consume: int = 0):
        """分页拉取结果;consume=1 时返回后标记 consumed,下次拉取跳过"""
        if not store.get_task(task_id):
            raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
        offset = max(0, offset)
        limit = max(1, min(limit, ITEM_PAGE_MAX))
        rows = store.get_items(task_id, offset, limit)
        total = store.count_items(task_id, unconsumed_only=True)
        if consume:
            store.mark_consumed(task_id, [r["id"] for r in rows])
        return {
            "items": [item_to_api(r) for r in rows],
            "total": total,
            "has_more": offset + len(rows) < total,
        }

    @router.post("/tasks/{task_id}/cancel")
    @router.post("/v1/tasks/{task_id}/cancel")
    def cancel_task(task_id: str):
        """取消任务(pending/running 可取消)"""
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
        if not sched.cancel_task(task_id):
            raise HTTPException(status_code=409,
                                detail=f"task not cancellable in status: {task['status']}")
        return {"status": store.STATUS_CANCELLED}

    @router.post("/tasks/{task_id}/retry")
    @router.post("/v1/tasks/{task_id}/retry")
    def retry_task(task_id: str):
        """失败任务重跑 → 重置 pending"""
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
        if not sched.retry_task(task_id):
            raise HTTPException(status_code=409,
                                detail=f"only failed task can be retried, current: {task['status']}")
        return {"status": store.STATUS_PENDING}

    @router.get("/v1/capabilities")
    @router.get("/capabilities")
    def capabilities():
        """能力自描述(v2): 让 SDK 与新产品自省，不必翻文档。

        返回: 版本 / 源清单(含参数规格) / 正文抽取器 / 渲染能力 / 配额限制
        """
        srcs = list_sources()
        enriched = []
        for s in srcs:
            cls = None
            try:
                if s.get("module"):
                    cls = config.resolve_collector_class(s["module"])
            except Exception:                       # 解析失败不影响整体自描述
                cls = None
            schema = getattr(cls, "PARAM_SCHEMA", None) or {}
            enriched.append({
                "name": s["name"],
                "display": s.get("display_name") or s["name"],
                "module": s.get("module"),
                "domains": s.get("domains", []),
                # 注意与 /sources 的 params 区分：那里是**配置值**，这里是**参数规格**
                # （类型/默认值/说明）。同名会让两处语义混淆，故用 param_schema。
                "param_schema": schema,
                "config": s.get("params") or {},     # 当前生效的配置值
                "active": s.get("active", True),
                "last_used": s.get("last_used"),
                "success_count": s.get("success_count", 0),
                # 健康态：让调用方在选用源之前就知道它靠不靠得住
                "health": _source_health(s),
            })

        extractors = []
        for name, prio, note in (
            ("trafilatura", 1, "学术级抽取，保留段落结构"),
            ("readabilipy", 2, "Mozilla readability 移植，覆盖 trafilatura 失败场景"),
            ("bs4", 3, "BeautifulSoup 去噪兜底，零依赖"),
        ):
            extractors.append({"name": name, "priority": prio, "note": note,
                               "installed": _module_available(name if name != "bs4" else "bs4")})

        storage = os.environ.get("BN_STORAGE", "memory")
        return {
            "version": "2.0",
            "sources": enriched,
            "extractors": extractors,
            "render": {
                "available": _render_available(),
                "note": "CDP 渲染，需 playwright + chromium；未装则自动降级静态",
            },
            "limits": {
                "storage": storage,
                "ttl_seconds": int(os.environ.get("BN_TTL_S", "3600")),
                "max_items": int(os.environ.get("BN_ITEM_PAGE_MAX", "500")),
            },
        }

    @router.get("/sources")
    @router.get("/v1/sources")
    def list_sources():
        """列出启用源(动态发现): 配置挂载源(静态)+ 最近 30 天活跃的动态源

        动态源从 tasks 聚合 last_used/success_count(collector_spec 非空的任务);
        平台内置 8 源已退役(sources: {}),本端点不再返回内置源。
        """
        activity = {r["source"]: r for r in store.get_source_activity(days=30)}
        static_names = set()
        result = []
        # 静态: config.d 挂载 / 配置启用的源
        for name, cfg_item in config.get_enabled_sources().items():
            static_names.add(name)
            cls = None
            try:
                cls = config.resolve_collector_class(cfg_item["module"])
            except Exception as e:
                logger.warning("源 %s 类解析失败: %s", name, e)
            act = activity.get(name, {})
            result.append({
                "name": name,
                "display_name": getattr(cls, "display_name", None)
                                or cfg_item.get("display_name") or name,
                "domains": list(getattr(cls, "domains", []) or cfg_item.get("domains", [])),
                "params": cfg_item.get("params") or {},
                "module": cfg_item.get("module"),
                "active": True,
                "last_used": act.get("last_used"),
                "success_count": act.get("success_count") or 0,
                "fail_count": act.get("fail_count") or 0,
                "total_count": act.get("total_count") or 0,
                "last_status": act.get("last_status"),
                "last_error": act.get("last_error"),
            })
        # 动态: 最近 30 天 tasks 里有 collector_spec 的活跃源(不在静态名单)
        for source, act in activity.items():
            if source in static_names:
                continue
            spec = scheduler.parse_collector_spec(act.get("collector_spec"))
            if not spec:
                continue  # 纯配置源任务(无 collector_spec)已由静态分支覆盖
            entry = {
                "name": source,
                "active": (act.get("success_count") or 0) > 0,
                "last_used": act.get("last_used"),
                "success_count": act.get("success_count") or 0,
            }
            if "code" in spec:
                entry["code_hash"] = spec.get("version")
            else:
                entry["module"] = spec.get("module")
            result.append(entry)
        return result

    @router.get("/template")
    @router.get("/v1/template")
    def get_template(lang: str = "python"):
        """采集器骨架模板: 纯静态文本返回,无逻辑"""
        if lang != "python":
            raise HTTPException(status_code=422, detail=f"不支持的模板语言: {lang}")
        tpl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "templates", "collector.py")
        try:
            with open(tpl_path, encoding="utf-8") as f:
                content = f.read()
        except OSError as e:
            logger.error("模板文件缺失: %s", tpl_path)
            raise HTTPException(status_code=500, detail="模板文件缺失") from e
        return Response(content=content, media_type="text/plain; charset=utf-8")

    @router.get("/healthz")
    @router.get("/v1/healthz")
    def healthz():
        """健康检查: 内存存储 + worker 心跳(<60s)"""
        db_ok = store.ping()
        worker_alive = scheduler.is_worker_alive()
        body = {
            "status": "ok" if (db_ok and worker_alive) else "error",
            "db": "ok" if db_ok else "error",
            "storage": "memory",
            "worker": "alive" if worker_alive else "dead",
        }
        if not (db_ok and worker_alive):
            raise HTTPException(status_code=503, detail=body)
        return body

    app.include_router(router)  # 含 /v1/* 与旧无前缀路径
    return app


# 模块级应用实例(uvicorn platform.app:app)
app = create_app()


if __name__ == "__main__":
    import uvicorn
    server = config.get_server_config()
    uvicorn.run(app, host=server["host"], port=server["port"])
