# LC Learning · Anki Workshop

[中文](README.zh-CN.md)

An AI platform for Anki: turn text or Word documents into templated Anki cards in one click, exported as import-ready `.apkg` files.

Live site: **https://lanche.website**

| Path | What it is |
|---|---|
| `/` | Portal (personal profile) |
| `/intro` | Product intro |
| `/app` & `/AI-Anki` | The tool page (`/AI-Anki` is the public landing entry) |
| `/guide` | User manual |
| `/status` | Admin panel (requires `ADMIN_USER` / `ADMIN_PASS`) |
| `/status/copy` | Site-copy editor (same account as `/status`) |
| `/docs/<random>` | Private Notion mirror; the entry path lives in `.env` `MIRROR_SLUG`, not listed here |

---

## Status

Live and running the full loop: **input → pick template → AI quality check → dictionary enrichment → export `.apkg` → pay/recharge**.

| Module | Status |
|---|---|
| Card generation (text / Word) | ✅ |
| Template library (15: 7 original + 4 anki-prettify ports + 4 interactive) | ✅ |
| Class-A quality check (structure / cloze syntax / minimum-information) | ✅ |
| MDX dictionary enrichment + dictionary-style layout | ✅ |
| `.apkg` packaging & export | ✅ |
| Four interactive card types (multiple choice / fill-in / ordering / matching) | ✅ |
| Email verification-code login | ✅ |
| Credit system + MBD (mbd.pub) payment + refund recovery | ✅ |
| Membership subscription (1–12 months, renewals extend) | ✅ |
| Admin panel `/status` (analytics / logs / charts / user management) | ✅ |
| Externalized site copy + in-panel editor `/status/copy` | ✅ |
| First-visit onboarding + user manual `/guide` | ✅ |
| Private Notion mirror | ✅ |
| mail-relay forwarding gateway (separate container) | ✅ |

---

## Tech stack

- **Backend**: Python 3.12 + FastAPI (image `python:3.12-slim`)
- **Frontend**: vanilla HTML / JS / CSS — **no build tool, no framework, no npm**
  - The tool page is `index.html` + `app.js` + `style.css`
  - Portal, intro, manual, 404 and admin pages are standalone, each with its own styles or reusing `style.css`
- **AI**: multi-model failover (Qwen deepseek-v3.2 primary → Qiniu flash → Qwen pro → free aggregator fallback); quality check uses Zhipu glm-4.5-air
- **Database**: SQLite (`data/app.db`)
- **Deployment**: Docker Compose (web + mail-relay) + Caddy reverse proxy

---

## Quick start

```bash
# 1. Prepare env vars
cp .env.example .env
#    Edit .env — fill at least one generation model's BASE_URL / API_KEY
#    (leave all blank to enter mock mode: built-in sample cards, no API cost)

# 2. Build & run
docker compose up --build

# 3. Open http://localhost:8000
```

Stop:

```bash
docker compose down
```

---

## Project structure

```
.
├── app/                     # service layer
│   ├── config.py            # config hub (multi-model "primary + backup" lists)
│   ├── auth.py              # email login + credits + membership state machine
│   ├── card_generator.py    # AI card generation (incl. normalization of 4 interactive types)
│   ├── quality_check.py     # Class-A quality check
│   ├── dictionary.py        # MDX dictionary lookup & layout
│   ├── templates_repo.py    # template repository (templates live in code, not a folder)
│   ├── prettify_themes.py   # anki-prettify theme port
│   ├── apkg_builder.py      # .apkg packaging
│   ├── orders.py            # orders / product definitions
│   ├── payment.py           # MBD payment integration & order lookup
│   ├── credits.py           # credit rules
│   ├── admin.py             # admin-panel backend
│   ├── site_copy.py         # externalized site copy (65 keys, defaults compiled in code)
│   ├── mirror.py            # private mirror: auth / throttling / rendering
│   ├── mailer.py            # Aliyun DirectMail sender
│   ├── notifier.py          # DingTalk order notifications
│   └── logbuf.py            # in-memory ring log buffer
├── static/                  # frontend & static assets (served at /)
├── mailrelay/               # standalone IMAP mail-forwarding gateway (its own container)
├── docs_mirror/             # private mirror export artifacts (read-only mount into container)
├── scripts/                 # ops, export & diagnostic scripts
├── docs/                    # project reports, tutorials, product-page copy
├── data/                    # SQLite & runtime state (not in git)
├── main.py                  # FastAPI entrypoint (all routes)
├── Dockerfile               # web image (explicit COPY, not relying on .dockerignore)
├── docker-compose.yml       # web + mailrelay services
└── .env.example             # env var template
```

---

## Deployment

```bash
.venv/bin/python scripts/deploy.py
```

The script does three things: SFTP upload (`app/` / `static/` / `docs_mirror/` auto-discovered, the rest via an explicit manifest) → sync missing `.env` keys on the server → `docker compose up --build -d` rebuild. It finishes with an in-container self-check (template count, model providers, mirror article count, etc.).

**Auth**: key-based login via `~/.ssh/id_ed25519`.

**Local network caveat**: FlClash TUN mode silently drops port 22 (surfaces as `SSHException: No existing session`). The script's `_physical_source_ip()` binds the source address to the physical NIC to bypass TUN; override with `DEPLOY_SRC_IP=<physical NIC IP>` if detection is off.

> ⚠️ **The container is build-based, not a full mount.** The Dockerfile explicitly COPYs only `main.py` / `app` / `static`.
> When adding a new top-level runtime directory, you must either add a COPY in the Dockerfile or a mount in `docker-compose.yml`.
> Adding it only to the deploy script's auto-discovery list is **not enough** — deployment goes green but the directory is missing inside the container.

---

## Regression tests

```bash
.venv/bin/python scripts/test_subscription.py       # subscription billing (9 scenarios)
.venv/bin/python scripts/test_mirror.py             # mirror: secrecy boundary / throttling / path traversal
.venv/bin/python scripts/test_mirror.py https://lanche.website   # same script against production
.venv/bin/python scripts/test_mirror_render.py      # mirror browser rendering (needs local Chrome)
node scripts/test_frontend_preview.js               # frontend preview (needs NODE_PATH)
```

Two spots are **easiest to get silently wrong** — always rerun after touching them:

- **Subscription duration** (buying 3 months becomes 1, renewal eats remaining time, refund zeroes membership). `test_subscription.py` drives the real `orders`/`auth` code paths with mock MBD receipts.
- **Mirror secrecy boundary**: whether unauthenticated requests can reach content, or image assets bypass the password.

---

## Private Notion mirror

Mirror long-form Notion posts to your own domain for readers with poor access to Notion, behind a passphrase.

```bash
# Re-sync posts (token goes via CLI only, never into .env)
NOTION_TOKEN=ntn_xxx .venv/bin/python scripts/notion_export.py \
    --out docs_mirror --roots <page_id> [<page_id> ...]
# then .venv/bin/python scripts/deploy.py
```

Configured in `.env`:

| Var | Purpose |
|---|---|
| `MIRROR_SLUG` | Entry path, 16 hex chars. **It is the key itself** — change it and every shared link breaks |
| `MIRROR_PASS` | Access passphrase (server-side `hmac.compare_digest` + per-IP failure throttling) |

Design notes and gotchas are in `docs/项目报告.md` §8.13.

---

## Security conventions

- **API keys / payment dev key / mail RAM AccessKey are injected only via `.env`** — never hardcoded, never committed.
- `mailrelay/config.json` (contains the IMAP password) is in `.gitignore` like `.env`, never committed.
- 🔴 **Never put `NOTION_TOKEN` in `.env`**: `docker-compose` injects every key via `env_file: .env` into the web container, which amounts to parking a "can read your entire Notion" long-lived credential on a public-facing server. Export is a local one-shot action; discard it after use.
- The admin panel uses separate env vars (not the `users` table), `hmac.compare_digest` constant-time comparison, and in-process rate limiting on login.
- Every mirror response forces `noindex`: the page writes `<meta robots>` and the response header also sets `X-Robots-Tag` (a meta tag alone won't cover non-HTML responses like images/attachments).
- `/docs` (Swagger), `/openapi.json`, `/redoc` are all disabled — no public API listing.
- Production secrets never appear in logs.
