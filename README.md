# BriefNexus

Turn any URL into structured data. Self-hosted HTTP collection service + Python library.

```bash
docker run -d -p 9000:9000 -e BN_HOST=0.0.0.0 --name briefnexus \
  ghcr.io/w0odst0ck/briefnexus:latest

curl -X POST localhost:9000/v1/url -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/article"}'
```

No clone, no build, no config, no API key.

---

## What it does

Give it a URL, get back the title, body text, links, and images — with automatic fallback from static fetching to browser rendering when a page needs JavaScript.

| Endpoint | Purpose |
|---|---|
| `POST /v1/url` | **Give a URL, get title + text + links + images** |
| `GET /v1/quick?source=cninfo` | One-line fetch from a built-in source |
| `POST /v1/collect` | Async task (for long jobs) |
| `GET /v1/sources` | List available sources |
| `GET /v1/capabilities` | Self-describing: sources, params, extractors, limits |

### Response

```json
{
  "status": "ok",
  "title": "Article Title",
  "method": "static",
  "extractor": "trafilatura",
  "quality": "good",
  "text": "Full article text...",
  "text_chars": 901,
  "links": [{"text": "...", "href": "..."}],
  "images": [{"src": "...", "alt": "..."}]
}
```

`quality`: `good` = full content · `thin` = only page shell (JS site, no browser in container)

### Built-in sources

- `url` — any URL
- `cninfo` — 巨潮资讯 (China listed company announcements)
- `eastmoney` — 东方财富 (China finance news)

Need more? See [Adding a source](#adding-a-source).

---

## Install

### Prebuilt image (fastest)

```bash
docker run -d -p 9000:9000 -e BN_HOST=0.0.0.0 --name briefnexus \
  ghcr.io/w0odst0ck/briefnexus:latest
```

### From source

```bash
git clone https://github.com/w0odst0ck/BriefNexus.git
cd BriefNexus
docker compose up -d
```

### Bare Python

```bash
pip install -e .
python platform/run.py
```

Requires Python 3.12+.

---

## Python library

Same collection engine, usable in-process — no service required.

```bash
pip install -e .              # core
pip install -e ".[extract]"   # + better text extraction
pip install -e ".[render]"    # + browser rendering
```

### Fetch a page

```python
from briefnexus import fetch

doc = fetch("https://example.com/article")

if doc.ok:
    print(doc.title)       # page title
    print(len(doc.text))   # character count
    print(doc.method)      # static | render
    print(doc.extractor)   # trafilatura | readabilipy | bs4
else:
    print(doc.error)       # explicit failure reason, never silent
```

### Call the service

```python
from briefnexus import Client

bn = Client("http://localhost:9000")

print(bn.health())
print(bn.capabilities())                    # what sources exist, what params they take

page = bn.fetch("https://example.com")      # task polling handled for you
for item in bn.search("cninfo", limit=10):
    print(item.title, item.url, item.date)
```

### Write your own collector

Declarative API collection — fill in a spec, no parsing code:

```python
from briefnexus import APICollector

class MySource(APICollector):
    source_name = "my_source"
    display_name = "My Source"
    API_SPEC = {
        "url": "https://api.example.com/items",
        "list_path": "data.items",
        "fields": {"title": "name", "url": "link", "date": "published_at"},
    }
```

Or take full control:

```python
from briefnexus import BaseCollector, NewsItem, register

@register("my_source")
class MySource(BaseCollector):
    source_name = "my_source"
    display_name = "My Source"

    def crawl(self, sess) -> list[NewsItem]:
        r = sess.get("https://example.com/feed")
        return [NewsItem(title="...", url="...")]
```

---

## API

### `POST /v1/url`

```json
{"url": "https://...", "force_render": false, "max_chars": 50000}
```

`force_render: true` skips static fetch and goes straight to browser rendering (needs playwright installed locally).

### `GET /v1/quick?source=NAME&params={"k":"v"}`

Blocks until done (max 30s). For longer jobs use `/v1/collect`.

### `POST /v1/collect`

```json
{"source": "eastmoney", "params": {"max_age": 7}}
```

Returns `{"task_id": "t_..."}`. Then:

```bash
curl localhost:9000/v1/tasks/t_...          # status
curl localhost:9000/v1/tasks/t_.../items    # results
```

### `GET /v1/capabilities`

Returns everything a client needs to self-configure:

```json
{
  "version": "2.0",
  "sources": [
    {"name": "cninfo", "display": "巨潮资讯",
     "param_schema": {"max_age": {"type": "int", "default": 7}},
     "config": {"max_age": 7}}
  ],
  "extractors": [{"name": "trafilatura", "installed": true}],
  "render": {"available": true},
  "limits": {"storage": "memory", "ttl_seconds": 3600, "max_items": 500}
}
```

---

## Anti-bot toolkit

Rate limiting, retries, fingerprinting, and challenge detection — ready to use.

```python
from briefnexus.antiblock import SessionFactory

sess = SessionFactory().build(cookies={"session": "abc"})
resp = sess.get("https://example.com/list")     # throttled + retried + proxied
```

`ThrottledSession` is a drop-in `requests.Session` subclass.

### Detect what blocked you

```python
from briefnexus.antiblock import diagnose_response

v = diagnose_response(resp)
print(v.layer)        # request | fingerprint | behavior | challenge
print(v.suggestion)   # slow_down | rotate_proxy | use_render | stop | none
print(v.retryable)    # False for 429
```

Site-specific markers:

```python
v = diagnose_response(resp, extra_markers=["YOUR_SITE_MARKER"])
```

### Browser sessions

```python
from briefnexus.antiblock import StealthProfile, PersistentBrowser
from briefnexus.antiblock import apply_context_options, apply_stealth

with PersistentBrowser("/path/to/profile") as b:
    b.inject_cookies(cookies)
    page = b.visit("https://example.com/dashboard")
    cookies = b.export_cookies(domain_filter="example.com")
```

Render with a consistent fingerprint:

```python
profile = StealthProfile.windows_zh()
ctx = browser.new_context(**apply_context_options(profile))
apply_stealth(page, profile)      # before goto
```

### Modules

| Module | Import |
|---|---|
| `throttle` | `Throttle` — per-host rate limiting |
| `retry` | `RetryPolicy` — 5xx backoff |
| `useragent` | `UserAgentPool` — UA + client hints |
| `proxy` | `ProxyPool` — rotation with cooldown |
| `session` | `SessionFactory`, `ThrottledSession` |
| `stealth` | `StealthProfile`, `apply_stealth` |
| `diagnose` | `diagnose_response`, `diagnose_html` |
| `browser` | `PersistentBrowser` |

## Adding a source

Drop a file in `briefnexus/collectors/`:

```python
from briefnexus.core.base import BaseCollector, NewsItem

class MyCollector(BaseCollector):
    source_name = "my_source"
    display_name = "My Source"

    def crawl(self, sess) -> list[NewsItem]:
        r = sess.get("https://example.com/feed")
        return [NewsItem(title="...", url="...")]
```

Register in `platform/platform_config.yaml`:

```yaml
sources:
  my_source:
    module: briefnexus.collectors.my_file:MyCollector
    enabled: true
```

Restart. Done — no platform code changes.

---

## Limitations

| Limitation | Why |
|---|---|
| **JS-heavy sites return `thin`** in Docker | Image has no browser (275MB vs 1.5GB+). Install playwright locally, or set `force_render: true` |
| **Login-gated sites need Xvfb** | Most detect `headless=True` and serve an empty shell. Run under `xvfb-run` with `PersistentBrowser` |
| **429 is never retried** | Retrying escalates risk control. Use `Throttle.penalize()` to back off instead |
| **Single process only** | Storage is in-memory. `--workers>1` breaks task routing |
| **Results expire in 1 hour** | Zero-persistence by design. Nothing written to disk |

---

## Development

```bash
cd /tmp                                                      # see note below
pytest /path/to/BriefNexus/briefnexus/tests -q
pytest /path/to/BriefNexus/platform/tests -q
```

Tests must run outside the repo root: the local `platform/` package shadows Python's stdlib `platform` module.

---

## License

MIT