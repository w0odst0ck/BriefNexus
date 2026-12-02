# briefnexus

可复用的网页采集能力库：抓取、正文抽取、CDP 渲染、声明式采集器。

不用每次写新产品都从头写采集器 —— 抓网页、抽正文、过 WAF 这些能力已经做好了。

## 安装

```bash
pip install -e /path/to/BriefNexus

# 想要更好的正文抽取（推荐）
pip install -e ".[extract]"

# 想用 CDP 渲染（JS 站必备）
pip install -e ".[render]" && playwright install chromium
```

## 三种用法

### 1. 进程内抓网页（不需要起服务）

```python
from briefnexus import fetch

doc = fetch("https://example.com/article")

if doc.ok:
    print(doc.title)          # 标题
    print(len(doc.text))      # 正文字数
    print(doc.method)         # static | render
    print(doc.extractor)      # trafilatura | readabilipy | bs4
else:
    print(doc.error)          # 明确失败原因，不静默空
```

抓取三级降级：静态 requests → CDP 渲染 → 明确失败。
正文抽取三级：trafilatura → readabilipy → bs4 兜底。

### 2. 调服务（BriefNexus 在跑）

```python
from briefnexus import Client

bn = Client("http://localhost:9000")

print(bn.health())
print(bn.capabilities())                 # 能力自省：有哪些源、要什么参数

page = bn.fetch("https://example.com")   # 一步到位，不用管 task_id
for item in bn.search("cninfo", limit=10):
    print(item.title, item.url, item.date)
```

内部封装了「提交任务 → 轮询 → 分页拉取 → 释放」，调用方看不到 task_id。

### 3. 写自己的采集器

#### 声明式 API 采集（最省事）

只填 SPEC，不写解析逻辑：

```python
from briefnexus import APICollector, NewsItem

class MySource(APICollector):
    source_name = "my_source"
    display_name = "我的数据源"
    API_SPEC = {
        "url": "https://api.example.com/items",
        "list_path": "data.items",        # JSON 里列表的位置
        "fields": {
            "title": "name",
            "url": "link",
            "date": "published_at",
            "summary": "description",
        },
    }
```

#### 完全自定义

```python
from briefnexus import BaseCollector, NewsItem, register

@register("my_source")
class MySource(BaseCollector):
    source_name = "my_source"
    display_name = "我的数据源"

    def crawl(self, sess) -> list[NewsItem]:
        r = sess.get("https://example.com/list")
        return [NewsItem(title="...", url="...")]
```

## API 一览

| 导出 | 用途 |
|---|---|
| `fetch(url)` | 进程内抓网页 → `Document` |
| `Client(base)` | HTTP 客户端 |
| `BaseCollector` | 采集器基类 |
| `APICollector` | 声明式 API 采集基类 |
| `NewsItem` | 统一数据模型 |
| `RenderExecutor` | CDP 渲染器 |
| `register` / `get_collector_classes` | 采集器注册表 |

## 数据模型

```python
@dataclass
class Document:        # fetch() 返回
    url: str
    status: str        # ok | empty | failed
    title: str
    text: str
    method: str        # static | render
    extractor: str     # trafilatura | readabilipy | bs4
    quality: str       # good | thin
    links: list[str]
    images: list[str]

@dataclass
class NewsItem:        # 采集器返回
    title: str
    url: str
    summary: str = ""
    date_obj: datetime | None = None
    source: str = ""
    domain: str = ""
    type: str = "news"
    raw_data: dict | None = None
```

## 设计约束

- **失败必须明确** — 不静默返回空（假绿灯教训）
- **不抛异常** — `fetch()` / `crawl()` 失败返回 `status="failed"` + `error`
- **渲染子进程隔离** — 浏览器崩溃不会拖垮主进程
- **零持久化** — 采集结果由调用方接管，库本身不落盘

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `BN_RENDER_PYTHON` | 当前解释器 | CDP 渲染用的 python（需装 playwright） |

## 测试

```bash
cd /tmp                                  # ⚠️ 必须在 /tmp：本仓有 platform/ 目录会遮蔽标准库
pytest /path/to/BriefNexus/briefnexus/tests -q
```

## License

MIT