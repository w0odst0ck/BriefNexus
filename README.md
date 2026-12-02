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

Scraping real sites means dealing with rate limits, fingerprinting, and challenge pages.
This package ships the machinery so you don't rebuild it for every source.

```python
from briefnexus.antiblock import (
    Throttle, RetryPolicy, UserAgentPool, ProxyPool,
    SessionFactory, StealthProfile, diagnose_response, PersistentBrowser,
)
```

### One-liner: a session that behaves

```python
from briefnexus.antiblock import SessionFactory

sess = SessionFactory().build(cookies={"session": "abc"})
resp = sess.get("https://example.com/list")     # throttled + retried + proxied
```

`SessionFactory` wires together UA rotation, per-host throttling, 5xx retry, and proxy
rotation. `ThrottledSession` subclasses `requests.Session`, so it drops into any
existing collector unchanged.

### Diagnose what stopped you

Anti-bot is a four-layer funnel. Knowing *which* layer blocked you tells you what to change:

| Layer | Symptom | Action |
|---|---|---|
| `request` | 429, IP ban, UA rejected | Slow down, rotate IP / UA — **no browser needed** |
| `fingerprint` | Empty shell, JS-only page | Switch to rendering + fingerprint fixes |
| `behavior` | Suspicious mouse/scroll patterns | Add human-like interaction |
| `challenge` | CAPTCHA, WAF rule, signed API | Cheapest to route around; otherwise human |

```python
from briefnexus.antiblock import diagnose_response

v = diagnose_response(resp)
print(v.layer, v.suggestion, v.retryable)
# BlockLayer.CHALLENGE  '停止'  False
```

Site-specific challenge wording (e.g. a particular site's risk-control message) is
application knowledge, not library knowledge — pass it in:

```python
v = diagnose_response(resp, extra_markers=["YOUR_SITE_MARKER"])
```

### 429 is a step back, not a retry

Retrying a 429 tells the risk engine you're a script (humans don't hammer). That
escalates you from "rate-limited" to "show me a CAPTCHA". So `RetryPolicy` retries
**5xx only**, and 429 triggers a throttle penalty instead:

```python
throttle.penalize("example.com")   # interval doubles, capped at 16x
throttle.reward("example.com")     # successful calls decay it back
```

### Fingerprint consistency

Headless browsers leak a dozen detectable defaults. `StealthProfile` keeps the four
dimensions that must agree — UA, platform, timezone, locale — plus a stealth JS bundle
covering `navigator.webdriver`, plugins, WebGL, canvas noise, and `chrome.runtime`.

```python
from briefnexus.antiblock import StealthProfile, apply_context_options, apply_stealth

profile = StealthProfile.windows_zh()
ctx = browser.new_context(**apply_context_options(profile))
apply_stealth(page, profile)          # call before goto
```

> Inconsistent spoofing is *worse* than none: changing UA without changing `platform`
> is itself a signal.

### Persistent login sessions

Sites that need login can't be scraped from a fresh context each time. `PersistentBrowser`
reuses a Chrome profile so cookies survive across runs:

```python
from briefnexus.antiblock import PersistentBrowser

with PersistentBrowser("/path/to/profile", user_agent=UA) as b:
    b.inject_cookies(credential_cookies)
    page = b.visit("https://example.com/dashboard")
    fresh = b.export_cookies(domain_filter="example.com")
```

> **Note:** most login-gated sites detect `headless=True` and refuse to render.
> Run under a virtual display instead:
> `xvfb-run -a --server-args="-screen 0 1920x1080x24" python your_script.py`

### Modules

| Module | What it does |
|---|---|
| `throttle` | Per-key rate limiting + penalty/reward on 429 |
| `retry` | Exponential backoff for 5xx, honours `Retry-After` |
| `useragent` | UA pool with matching `sec-ch-ua` client hints |
| `proxy` | Proxy rotation with cooldown on failure |
| `session` | `ThrottledSession` — drop-in `requests.Session` |
| `stealth` | Fingerprint consistency + anti-detection JS |
| `diagnose` | Four-layer block classification |
| `browser` | Persistent profile sessions (Xvfb friendly) |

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