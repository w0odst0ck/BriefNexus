# BriefNexus

Turn any URL into structured data. Self-hosted HTTP service + Python library.

```bash
docker run -d -p 9000:9000 -e BN_HOST=0.0.0.0 --name briefnexus \
  ghcr.io/w0odst0ck/briefnexus:latest

curl -X POST localhost:9000/v1/url -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/article"}'
```

No clone, no build, no config, no API key.

## Install

```bash
docker run -d -p 9000:9000 -e BN_HOST=0.0.0.0 ghcr.io/w0odst0ck/briefnexus:latest
docker compose up -d          # from source
pip install -e .              # as a library (Python 3.12+)
```

Extras: `.[extract]` (trafilatura/readabilipy) · `.[render]` (playwright)

## Library

```python
from briefnexus import fetch, Client

doc = fetch("https://example.com/article")
print(doc.title, doc.text, doc.method)     # method: static | render

bn = Client("http://localhost:9000")
for item in bn.search("cninfo", limit=10):
    print(item.title, item.date)
```

Anti-bot toolkit:

```python
from briefnexus.antiblock import SessionFactory, diagnose_response

sess = SessionFactory().build(cookies={"session": "abc"})
v = diagnose_response(sess.get(url))
print(v.layer, v.suggestion, v.retryable)
```

| Module | Import |
|---|---|
| `throttle` | `Throttle` |
| `memory` | `AntiblockMemory`, `attach_memory` |
| `spread` | `SpreadTask`, `plan_spread` |
| `retry` | `RetryPolicy` |
| `useragent` | `UserAgentPool` |
| `proxy` | `ProxyPool` |
| `session` | `SessionFactory`, `ThrottledSession` |
| `stealth` | `StealthProfile`, `apply_stealth` |
| `diagnose` | `diagnose_response`, `diagnose_html` |
| `browser` | `PersistentBrowser` |

## API

| Endpoint | Purpose |
|---|---|
| `POST /v1/url` | URL → title + text + links + images |
| `GET /v1/quick?source=NAME` | Built-in source (<30s) |
| `POST /v1/collect` | Async task → `task_id` |
| `GET /v1/tasks/{id}` | Status |
| `GET /v1/tasks/{id}/items` | Results |
| `GET /v1/sources` | Available sources |
| `GET /v1/capabilities` | Sources, params, limits |

Sources: `url`, `cninfo`, `eastmoney`. Add your own in `briefnexus/collectors/` — subclass `BaseCollector` or declare `API_SPEC`, then register in `platform/platform_config.yaml`.

## Limitations

| Limitation | Why |
|---|---|
| JS-heavy sites return `thin` in Docker | No browser in image. Use `force_render: true` or install playwright |
| Login-gated sites need Xvfb | Most detect `headless=True`. Run under `xvfb-run` |
| 429 is never retried | Use `Throttle.penalize()` to back off |
| Single process only | In-memory storage; `--workers>1` breaks routing |
| Results expire in 1 hour | Zero-persistence |

## Development

```bash
cd /tmp     # outside the repo: local platform/ shadows stdlib
pytest /path/to/BriefNexus/briefnexus/tests -q
```

## License

MIT