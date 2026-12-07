"""最小 CDP 驱动 —— 不 enable 任何域，只发命令，绕开「CDP 域被启用」这类检测。

为什么需要它：
    Playwright 一 attach 就会 enable Runtime/Network/Log/DOM 等域（它要靠事件同步状态）。
    部分站点（实测 BOSS 直聘）能检测到这些域被启用，随即把页面导航到 about:blank，
    表现为「浏览器打开是白屏」。同样的浏览器、同样的 IP，换成只发命令、不 enable 域的
    最小客户端，页面就正常渲染——所以问题在驱动方式，不在浏览器/网络/指纹。

设计取舍：
    - 只用两条命令：Page.navigate + Runtime.evaluate。够采集用（页面内 fetch 取数据）。
    - 不订阅任何事件、不 enable 任何域。要事件驱动（等下载、等弹窗）请用 Playwright。
    - 浏览器进程由本模块启动（可指定任意 chrome/chromium 可执行文件），
      命令行里不带 --enable-automation，也不经 Playwright 托管。

用法::

    from briefnexus import CDPDriver

    with CDPDriver.launch("/usr/bin/google-chrome", profile="~/.profiles/site") as drv:
        drv.navigate("https://example.com/")
        print(drv.evaluate("document.title"))
        # 页面内发起请求（cookie/指纹由浏览器自然处理）
        data = drv.evaluate("fetch('/api/list').then(r => r.json())", await_promise=True)
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("briefnexus.cdp")
_log = logger  # 便于上面的 except 分支引用

DEFAULT_CHROME_CANDIDATES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
)
# 默认启动参数：不带 --enable-automation，不做任何「我是被自动化驱动」的声明
BASE_ARGS = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-features=Translate",
)


def find_chrome(explicit: str | Path | None = None) -> str:
    """找可用的 Chrome/Chromium 可执行文件；找不到抛 FileNotFoundError。"""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        raise FileNotFoundError(f"指定的浏览器不存在：{p}")
    for name in DEFAULT_CHROME_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    raise FileNotFoundError(
        "没找到 Chrome/Chromium。安装示例：sudo apt-get install -y ./google-chrome.deb，"
        "或指定 chrome_path 指向 Chrome for Testing 解压出的二进制。"
    )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_json(port: int, path: str, timeout: float = 10.0):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return json.load(r)


@dataclass
class CDPResult:
    """一条 CDP 命令的结果。"""

    ok: bool
    value: object = None
    error: str = ""


class CDPDriver:
    """最小 CDP 会话：启浏览器 → 连页面 → 发命令。不做域订阅。"""

    def __init__(self, port: int, ws_url: str, proc: subprocess.Popen | None):
        self.port = port
        self.ws_url = ws_url
        self._proc = proc
        self._ws = None
        self._seq = 0
        self._loop = None

    # ---------- 生命周期 ----------

    @classmethod
    def launch(cls, chrome_path: str | Path | None = None, *,
               profile: str | Path | None = None,
               port: int | None = None,
               headless: bool = False,
               extra_args: tuple[str, ...] = (),
               startup_timeout: float = 25.0) -> CDPDriver:
        """启动浏览器并连到第一个页面。

        headless 默认 False：多数站点（含 BOSS）识别无头特征。需要显示时请保证
        DISPLAY 可用（WSLg 或 Xvfb）。
        """
        exe = find_chrome(chrome_path)
        use_port = port or _free_port()
        user_dir = str(Path(profile).expanduser() if profile
                       else Path.home() / ".cache" / "briefnexus" / "cdp-profile")
        Path(user_dir).mkdir(parents=True, exist_ok=True)

        args = [exe, f"--remote-debugging-port={use_port}", f"--user-data-dir={user_dir}",
                *BASE_ARGS, *extra_args]
        if headless:
            args.append("--headless=new")
        if not os.environ.get("DISPLAY") and not headless:
            # 无显示时给 --no-sandbox 之外没有别的选择：宁可无头也别静默失败
            logger.warning("未检测到 DISPLAY：将以无头方式启动（可能被站点识别）")
            args.append("--headless=new")
        else:
            args.append("--no-sandbox")   # WSL/容器里非 root 也常需要

        logger.info("启动浏览器：%s（port=%d）", exe, use_port)
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)

        deadline = time.monotonic() + startup_timeout
        ws_url = ""
        while time.monotonic() < deadline:
            try:
                pages = _http_json(use_port, "/json/list", timeout=2)
                page = next((t for t in pages if t.get("type") == "page"), None)
                if page and page.get("webSocketDebuggerUrl"):
                    ws_url = page["webSocketDebuggerUrl"]
                    break
            except Exception:
                # 这里是「尽力而为」的清理/轮询：失败不影响主流程，但要看得到
                _log.debug("忽略异常：%s", sys.exc_info()[1])
            time.sleep(0.4)
        if not ws_url:
            proc.terminate()
            raise RuntimeError("CDP 端点未就绪（浏览器没起来或端口被占）")
        return cls(use_port, ws_url, proc)

    @classmethod
    def connect(cls, port: int = 9222, *, host: str = "127.0.0.1",
                timeout_s: float = 15.0) -> CDPDriver:
        """连接已经在运行的浏览器（不启动新进程）。

        用途：常驻一个浏览器窗口，多次采集都复用它——既不会反复弹窗口，
        也不会每次都变成一台「新设备」。proc=None 保证 close() 只关 websocket，
        不会杀掉这个共享浏览器。
        """
        deadline = time.monotonic() + timeout_s
        last_error = ""
        while time.monotonic() < deadline:
            try:
                pages = _http_json(port, "/json/list", timeout=2)
                page = next((t for t in pages if t.get("type") == "page"), None)
                if page and page.get("webSocketDebuggerUrl"):
                    return cls(port, page["webSocketDebuggerUrl"], None)
                last_error = "没有可用的 page 目标"
            except Exception as exc:      # noqa: BLE001 - 浏览器还没起好
                last_error = str(exc)
            time.sleep(0.4)
        raise RuntimeError(f"连不上 CDP 端点 {host}:{port}（{last_error}）")

    def __enter__(self) -> CDPDriver:  # noqa: PYI034 - 需兼容 py3.10
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._ws is not None:
            try:
                # websockets 的 close 是协程，必须跑完再丢：否则事件循环里留下
                # pending 任务，进程退出时报 "Task was destroyed but it is pending"。
                self._loop.run_until_complete(self._ws.close())
            except Exception:
                # 这里是「尽力而为」的清理/轮询：失败不影响主流程，但要看得到
                _log.debug("忽略异常：%s", sys.exc_info()[1])
            self._ws = None
        if self._loop is not None:
            try:
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
                self._loop.close()
            except Exception:
                # 这里是「尽力而为」的清理/轮询：失败不影响主流程，但要看得到
                _log.debug("忽略异常：%s", sys.exc_info()[1])
            self._loop = None
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None

    # ---------- 连接 ----------

    def _connect(self):
        if self._ws is not None:
            return self._ws
        import asyncio

        import websockets
        self._loop = asyncio.new_event_loop()
        self._ws = self._loop.run_until_complete(
            websockets.connect(self.ws_url, max_size=64 * 1024 * 1024))
        return self._ws

    def _send(self, method: str, params: dict | None = None) -> dict:
        """发一条命令并等它的响应；中间事件（没有 id 的消息）直接丢弃。"""
        ws = self._connect()
        self._seq += 1
        seq = self._seq
        payload = json.dumps({"id": seq, "method": method, "params": params or {}})
        self._loop.run_until_complete(ws.send(payload))
        while True:
            raw = self._loop.run_until_complete(ws.recv())
            msg = json.loads(raw)
            if msg.get("id") == seq:
                return msg
            # 无 id 的是事件：本驱动不订阅事件，丢了不影响命令语义

    # ---------- 命令 ----------

    def navigate(self, url: str, *, wait_s: float = 6.0) -> CDPResult:
        """导航并等待（固定等待，不订阅 load 事件——订阅事件需要 enable 域）。"""
        msg = self._send("Page.navigate", {"url": url})
        err = msg.get("error")
        if err:
            return CDPResult(False, error=f"{err.get('code')}: {err.get('message')}")
        if wait_s > 0:
            time.sleep(wait_s)
        return CDPResult(True, {"frameId": msg.get("result", {}).get("frameId"),
                                "url": url})

    def evaluate(self, expression: str, *, await_promise: bool = False,
                 timeout: float = 60.0) -> object:
        """在页面里求值并返回结果。

        await_promise=True 时等 Promise 完成 —— 页面内 fetch 取数据就用这个。
        失败返回 None（并记 warning），不抛异常：采集流程不该被一次 JS 求值打断。
        """
        msg = self._send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": bool(await_promise),
            "timeout": int(timeout * 1000),
        })
        if msg.get("error"):
            logger.warning("evaluate 失败：%s", msg["error"])
            return None
        result = msg.get("result", {}).get("result", {})
        if result.get("subtype") == "error":
            logger.warning("页面 JS 抛错：%s", result.get("description", "")[:200])
            return None
        return result.get("value")

    def url(self) -> str:
        return self.evaluate("location.href") or ""

    def title(self) -> str:
        return self.evaluate("document.title") or ""

    def html(self) -> str:
        return self.evaluate("document.documentElement.outerHTML") or ""