# BriefNexus

反爬标准库：抓取、渲染、节流、凭证池、会话池、探活、四层诊断。

只提供能力，不提供常驻服务。想跑 HTTP 接口自己包一层即可。

## 安装

```bash
pip install briefnexus

# 可选扩展
pip install "briefnexus[render]"    # CDP 渲染（playwright）
pip install "briefnexus[extract]"   # 正文抽取（trafilatura/readabilipy）
```

Python >= 3.10。

## 快速开始

```python
from briefnexus import fetch

doc = fetch("https://example.com/article")
print(doc.title, len(doc.text), doc.method)   # method: static | render
```

## 反爬原语

按「你遇到什么」选，不用读源码猜。

| 你遇到的问题 | 用哪个 |
|---|---|
| 请求太快被限流/封 IP | `Throttle`（按域名隔离 + 抖动 + 429 退让） |
| 同一个站上次被罚，重启后又从零开始 | `AntiblockMemory` + `attach_memory`（惩罚倍率落盘） |
| 多套凭证要轮换、要挑健康的 | `CredentialPool`（LRU + 健康度筛选） |
| 登录态要跨进程复用 | `PersistentBrowser`（持久 profile，有头 + Xvfb） |
| 返回 200 但内容是验证码/空壳 | `diagnose_response` / `diagnose_html`（四层判定） |
| 不确定是被 WAF 挡还是被指纹识别 | `BlockLayer`（挑战层/指纹层/频率层/网络层） |
| 需要低频探活但不想每次真打 | `probe_key` + `attach_probe_throttle`（探活通道独立） |
| 登录/无头浏览器被检测 | `StealthProfile` + `apply_stealth` |
| 想摊开在一天里慢慢采 | `plan_spread` + `slots_for_hour` |

```python
from briefnexus import Throttle, PersistentBrowser, diagnose_response

throttle = Throttle(min_interval=5.0, jitter=2.0)
throttle.wait("example.com")          # 距上次请求至少 5s + 0~2s 抖动

with PersistentBrowser("~/.profiles/example") as browser:
    result = browser.visit("https://example.com/list")
    verdict = diagnose_response(result)
    if verdict.layer is not BlockLayer.NONE:
        print(verdict.reason, verdict.suggestion)
```

以上都从包根直接导入：`from briefnexus import ...`（惰性加载，没装 playwright 也能 import）。

## 写采集器

声明式（只描述接口，不写解析）：

```python
from briefnexus import APICollector, NewsItem

class HackerNews(APICollector):
    source_name = "hackernews"
    API_SPEC = {
        "url": "https://hacker-news.firebaseio.com/v0/topstories.json",
        "list_path": "",
        "fields": {"title": "title", "url": "url", "date": "time"},
    }
```

需要自定义解析就继承 `BaseCollector`，实现 `crawl(sess) -> list[NewsItem]`，
再用 `@register("name")` 注册。

外部采集器目录按「一源一目录」组织即可被递归挂载：

```
sources/
├── boss/boss_zhipin.py        # 采集器（文件名 = 注册名 stem）
└── boss/_tools/spread.py      # 该源的工具脚本，_ 前缀目录不参与挂载
```

## 接口稳定性

`briefnexus/__init__.py` 的 `__all__` 是**唯一权威**的公开接口清单。

| 变更 | 版本 |
|---|---|
| 新增符号 | minor（2.1 → 2.2） |
| 删除 / 改名 / 改签名 | major（2.x → 3.0），旧符号保留一个版本弃用 |
| `__all__` 之外的东西 | 随时可能变，不要依赖 |

接口由快照测试锁住（`briefnexus/tests/test_public_api.py` + `api_snapshot.json`）：
符号名或签名一变测试就红，改动必须同时升版本、更新基线与 `CHANGELOG.md`。

## 已归档

原来的 FastAPI 服务端（任务队列 + 调度器 + HTTP API + Docker）已移到 [`archive/`](archive/README.md)。
它不再维护、也不在 PyPI 包里，需要时还能照着跑起来。

## 限制

| 限制 | 原因 |
|---|---|
| 没有浏览器时 JS 站只能拿到空壳 | 用 `fetch(..., force_render=True)` 或装 `[render]` |
| 需登录的站要 Xvfb | 多数站识别 `headless=True`，用 `xvfb-run` 包一层 |
| 429 不自动重试 | 用 `Throttle.penalize()` 退让；重试会把限速升级成验证码 |

## 开发

```bash
git clone https://github.com/w0odst0ck/BriefNexus.git && cd BriefNexus
uv venv && uv pip install -e ".[dev,render]"
cd /tmp && pytest /path/to/BriefNexus/briefnexus/tests -q   # 勿在仓库根跑
```

`archive/` 里有历史服务端代码与配置，测试同样保留在 `archive/platform/tests/`。

## License

MIT
