"""BriefNexus HTTP 客户端 — 把 24 行样板代码压成一行。

    from briefnexus import Client

    bn = Client("http://localhost:9000")

    doc = bn.fetch("https://example.com/article")   # 一步到位
    for item in bn.search(source="cninfo"):         # 按源采集
        print(item.title)

内部封装：提交任务 → 轮询 → 分页拉取 → 释放。调用方看不到 task_id。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import requests

from briefnexus.core.urlguard import is_safe_url

DEFAULT_BASE = "http://127.0.0.1:9000"
DEFAULT_TIMEOUT = 30.0
URL_TIMEOUT = 90.0          # /v1/url 内部可能跑 CDP 渲染
POLL_INTERVAL = 0.3
POLL_MAX_S = 300.0


class BriefNexusError(Exception):
    """服务端返回错误或不可达。"""


class TaskTimeout(BriefNexusError):
    """任务轮询超时。"""


@dataclass
class Item:
    """一条采集结果。"""
    title: str = ""
    url: str = ""
    summary: str = ""
    date: str = ""
    source: str = ""
    domain: str = ""
    type: str = "news"
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_api(cls, d: dict) -> Item:
        return cls(
            title=d.get("title") or "", url=d.get("url") or "",
            summary=d.get("summary") or "",
            # 服务端 item_to_api 的字段名是 date_str（不是 date），必须对齐
            date=d.get("date_str") or d.get("date") or "",
            source=d.get("source") or "", domain=d.get("domain") or "",
            type=d.get("type") or "news", raw=d.get("raw_data") or {},
        )


@dataclass
class Page:
    """一次抓取结果（/v1/url 的映射）。"""
    url: str = ""
    status: str = "ok"
    title: str = ""
    text: str = ""
    method: str = ""
    extractor: str = ""
    quality: str = "good"
    text_chars: int = 0
    elapsed_s: float = 0.0
    links: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def __len__(self) -> int:
        return len(self.text)


class Client:
    """BriefNexus 服务客户端。

    Args:
        base: 服务地址，默认 http://127.0.0.1:9000
        timeout: 单次 HTTP 超时秒数
        session: 复用 requests.Session（自定义 headers/代理时用）
    """

    def __init__(self, base: str = DEFAULT_BASE, timeout: float = DEFAULT_TIMEOUT,
                 session: requests.Session | None = None):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.session = session or requests.Session()

    # ---------- 基础 ----------

    def health(self) -> dict:
        """服务健康状态。"""
        return self._get("/healthz")

    def capabilities(self) -> dict:
        """能力自描述（v2 端点；旧服务上会回退到 sources）。"""
        try:
            return self._get("/v1/capabilities")
        except BriefNexusError:
            return {"sources": self.sources(), "version": "1.x"}

    def sources(self) -> list[dict]:
        """可用源清单。"""
        return self._get("/v1/sources") or []

    # ---------- 一步到位 ----------

    def fetch(self, url: str, *, force_render: bool = False,
              max_chars: int | None = None,
              allow_private: bool = False) -> Page:
        """给网址，直接拿正文。不需要管 task_id。

        allow_private: 允许回环/私有地址。Client 默认 base= 本机 :9000，
            自托管场景要抓本服务内部页面时需显式传 True。
        """
        # 与进程内 fetch 同源防护：不让调用方借服务端去探内网/云元数据。
        safe, reason = is_safe_url(url, allow_private=allow_private)
        if not safe:
            return Page(url=url, status="failed", error=f"URL 不安全：{reason}")
        body: dict = {"url": url, "force_render": bool(force_render)}
        if allow_private:
            body["allow_private"] = True
        if max_chars:
            body["max_chars"] = int(max_chars)
        d = self._post("/v1/url", body, timeout=URL_TIMEOUT)
        return Page(
            url=d.get("url") or url, status=d.get("status") or "failed",
            title=d.get("title") or "", text=d.get("text") or "",
            method=d.get("method") or "", extractor=d.get("extractor") or "",
            quality=d.get("quality") or "good",
            text_chars=d.get("text_chars") or 0,
            elapsed_s=d.get("elapsed_s") or 0.0,
            links=d.get("links") or [], images=d.get("images") or [],
            error=d.get("error") or "",
        )

    # ---------- 按源采集 ----------

    def search(self, source: str, params: dict | None = None,
               limit: int = 30, poll_max_s: float = POLL_MAX_S) -> list[Item]:
        """按预置源采集，返回 items。内部完成提交→轮询→分页→释放。"""
        body: dict = {"source": source}
        if params:
            body["params"] = params
        task_id = self._submit(body)
        self._wait(task_id, poll_max_s)
        items = self._items(task_id, 0, limit)
        self._cancel_quiet(task_id)
        return items

    def collect(self, module: str, params: dict | None = None,
                limit: int = 30, poll_max_s: float = POLL_MAX_S) -> list[Item]:
        """按采集器 module 引用采集（module:ClassName 格式）。"""
        body: dict = {"collector": {"module": module}}
        if params:
            body["params"] = params
        task_id = self._submit(body)
        self._wait(task_id, poll_max_s)
        items = self._items(task_id, 0, limit)
        self._cancel_quiet(task_id)
        return items

    # ---------- 内部 ----------

    def _submit(self, body: dict) -> str:
        d = self._post("/v1/collect", body, timeout=self.timeout, expect=201)
        tid = d.get("task_id")
        if not tid:
            raise BriefNexusError(f"提交任务未返回 task_id: {d}")
        return tid

    def _wait(self, task_id: str, poll_max_s: float) -> dict:
        waited = 0.0
        interval = POLL_INTERVAL
        while waited < poll_max_s:
            t = self._get(f"/v1/tasks/{task_id}")
            if t.get("status") in ("done", "failed", "cancelled"):
                if t["status"] != "done":
                    raise BriefNexusError(
                        f"任务 {task_id} {t['status']}: {t.get('error') or ''}")
                return t
            time.sleep(interval)
            waited += interval
            interval = min(interval * 1.5, 2.0)
        raise TaskTimeout(f"任务 {task_id} 轮询超时(>{poll_max_s}s)")

    def _items(self, task_id: str, offset: int, limit: int) -> list[Item]:
        raw = self._get(f"/v1/tasks/{task_id}/items",
                        params={"offset": offset, "limit": limit}) or []
        rows = raw.get("items") if isinstance(raw, dict) else raw
        return [Item.from_api(r) for r in (rows or [])]

    def _cancel_quiet(self, task_id: str) -> None:
        """交付即清：释放服务端 items（失败不影响调用方）。"""
        try:
            self.session.post(f"{self.base}/v1/tasks/{task_id}/cancel",
                              timeout=5)
        except requests.RequestException:
            pass

    def _get(self, path: str, params: dict | None = None):
        try:
            r = self.session.get(f"{self.base}{path}", params=params,
                                 timeout=self.timeout)
        except requests.RequestException as e:
            raise BriefNexusError(f"服务不可达 {self.base}: {e}") from e
        return self._parse(r)

    def _post(self, path: str, body: dict, timeout: float | None = None,
              expect: int = 200):
        try:
            r = self.session.post(f"{self.base}{path}", json=body,
                                  timeout=timeout or self.timeout)
        except requests.RequestException as e:
            raise BriefNexusError(f"服务不可达 {self.base}: {e}") from e
        if r.status_code != expect and not r.ok:
            return self._parse(r)
        return self._parse(r)

    @staticmethod
    def _parse(r: requests.Response):
        if not r.ok:
            detail = ""
            try:
                detail = (r.json() or {}).get("detail") or (r.json() or {}).get("error") or ""
            except ValueError:
                detail = r.text[:200]
            raise BriefNexusError(f"HTTP {r.status_code}: {detail}")
        try:
            return r.json()
        except ValueError as e:
            raise BriefNexusError(f"响应不是 JSON: {r.text[:200]}") from e