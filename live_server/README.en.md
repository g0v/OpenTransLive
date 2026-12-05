# Live Server — OpenTransLive Web Server

`live_server` is the core of OpenTransLive: a FastAPI + Socket.IO web server providing the panel, viewer pages, realtime transcription management, translation pipeline, subtitle storage, and export.

Language: English ([繁體中文](README.md))

For full roles, flows, APIs, and FAQ, see [../docs/USAGE.en.md](../docs/USAGE.en.md). This file covers server-specific configuration, startup, and operations only.

## Install

### Prerequisites

- Python 3.11+
- MongoDB
- Redis
- At least one AI provider API key (a single Gemini API key runs every feature; see "Minimal setup" below)
- (Optional) Docker and Docker Compose
- (Optional) an ElevenLabs API key, to use ElevenLabs Scribe for realtime microphone transcription instead of the default Gemini engine (which reuses `GEMINI_API_KEY`)
- (Optional) YouTube API key (YouTube live-stream sync)

### Steps

```bash
cd live_server
uv sync
cp app/secret/config.example.toml app/secret/config.toml
# Edit app/secret/config.toml
uv run uvicorn app:socket_app --host 0.0.0.0 --port 5000
```

Dev mode (auto-reload):

```bash
uv run uvicorn app:socket_app --reload --host 0.0.0.0 --port 5000
```

### Docker Compose

```bash
cp app/secret/config.example.toml app/secret/config.toml
# Edit app/secret/config.toml
./scripts/compose.sh up -d
```

The script derives the current repository and commit from Git, injects the exact source URL into the service, and records the provenance in OCI image labels. It refuses production deployments from a dirty worktree so the published source cannot differ from the running service. For non-GitHub forges, set `SOURCE_CODE_URL` to override the generated URL.

Compose starts the FastAPI server, MongoDB, and Redis.

### Minimal setup: one Gemini API key

`config.example.toml` defaults to `STT_PROVIDER = "gemini"` and `AI_PROVIDER = "gemini"`, so after copying it you only need:

```toml
[settings]
SECRET_KEY = "<random string>"

[realtime_settings]
GEMINI_API_KEY = "<your key>"
```

That key covers realtime transcription (Gemini Live Transcribe), correction, translation, keyword extraction and the glossary lookup. Leave the other provider keys and `YOUTUBE_API_KEY` empty; with SMTP empty, development mode logs the OTP. Don't point `CORRECT_PROVIDER` / `TRANSLATE_PROVIDER` at a provider without a key.

Watch out: with `STT_PROVIDER = "elevenlabs"` and no `ELEVENLABS_API_KEY` the server still starts, but transcription never begins when the mic opens (the log has a single `missing ELEVENLABS_API_KEY` line); an `AI_PROVIDER` without a key makes correction and translation calls fail. Production (`ENVIRONMENT=production`) also needs SMTP and `SOURCE_CODE_URL`.

## Configuration

### Primary config: `app/secret/config.toml`

Copy `app/secret/config.example.toml` to `app/secret/config.toml` and edit the sections
below (`app/config.py` is just the loader that reads this TOML; you rarely touch it):

| Section | Purpose |
|---|---|
| `[settings].SECRET_KEY` | Session cookie and signing |
| `[settings].YOUTUBE_API_KEY` | Look up YouTube live-stream start time |
| `[email_settings].ADMIN_EMAILS` | Emails granted `/dashboard` access |
| `[email_settings].SMTP_*` | OTP delivery; leave empty to log the OTP (dev) |
| `[mongodb_settings]` | MongoDB connection |
| `redis_url` | Redis connection |
| `[realtime_settings].STT_PROVIDER` | Default transcription engine (`elevenlabs` / `gemini`); each room can override it from the panel. Pinned keywords, then the glossary spellings in the scribe language and English, are sent to the engine on its next connection to bias recognition (ElevenLabs `keyterms`: up to 50, ≤20 chars each, billed as an add-on; Gemini `customVocabulary`); editing them never forces a reconnect |
| `[realtime_settings].ELEVENLABS_API_KEY` | ElevenLabs Scribe. With a forced recognition language, the room's other translation languages are sent as `secondary_languages` (read when the transcription session is built; a language edit never forces a reconnect). After a reconnect, the first audio chunk carries the previous connection's last 50 characters as `previous_text`. On `auth_error`, `quota_exceeded`, `unaccepted_terms` or `invalid_request` transcription stops without reconnecting right away and the panel shows why it was refused; turning the mic off and on retries at once, and with the mic left on it retries after about 5 minutes |
| `[realtime_settings].AI_PROVIDER` | Default correction / translation provider (`openai` / `gemini` / `groq` / `cerebras`) |
| `[realtime_settings].CORRECT_PROVIDER` | (Optional) provider used for correction only |
| `[realtime_settings].TRANSLATE_PROVIDER` | (Optional) provider used for translation only |
| `[realtime_settings].TRANSLATE_LANGUAGES` | Default translation targets |
| `[realtime_settings].COMMON_PROMPT` | Event context / translation prompt |
| `[realtime_settings].PARTIAL_INTERVAL` | Partial subtitle flush interval (seconds) |
| `[realtime_settings].SKIP_CORRECTION` | Skip the correction step |

> Each AI provider's model and prompt defaults live in `app/secret/models.example.toml`.
> To customize, copy it to `app/secret/models.toml` and edit (loaded when present,
> otherwise it falls back to the example). `models.toml` is gitignored.

### Environment Variables

Some runtime options still come from environment variables:

| Variable | Description | Default |
|---|---|---|
| `ENVIRONMENT` | `production` enables Secure cookies and a strict Socket.IO CORS allowlist, and stops OTPs from being logged | `development` |
| `SOURCE_CODE_URL` | Complete corresponding source URL for the deployed version; required in production, preferably pinned to a tag or commit | Upstream repository in development |
| `PROFESSIONAL_SERVICES_URL` | Optional external contact link in the homepage's technical support section. When unset, only the maintainer's email is shown. The homepage introduces the open-source tool, roles and permissions, and support contacts, not commercial plans | Empty (external link hidden) |
| `SITE_TEMPLATES_DIR` | Optional per-deployment template override directory (relative to `live_server/`), searched before `app/templates`; a file at the same relative path replaces the default. The g0v community instance uses `app/sites/g0v` (overrides the homepage realtime access notice, `partials/realtime_access.html`). Startup fails if set to a missing directory | Empty (default templates only) |
| `SOURCE_REPOSITORY_URL` | Build source repository; derived by `scripts/compose.sh` | Git remote `origin` |
| `SOURCE_REVISION` | Build source commit SHA; derived by `scripts/compose.sh` | Git `HEAD` |
| `SOCKET_CORS_ALLOWED_ORIGINS` | Comma-separated Socket.IO allowlist in production | Built-in localhost allowlist |
| `SEGMENT_WRITE_WORKERS` | MongoDB segment-write worker count | `2` |
| `SEGMENT_WRITE_QUEUE_MAXSIZE` | Max segments queued before backpressure | `500` |
| `SEGMENT_WRITE_METRICS_LOG_INTERVAL_SEC` | Metrics log interval (seconds) | `10` |

### Committed Segment Write Strategy

Committed segments are persisted through a bounded queue rather than spawning one async task per segment:

- Queue: fixed-size `asyncio.Queue` (`SEGMENT_WRITE_QUEUE_MAXSIZE`)
- Workers: fixed concurrency (`SEGMENT_WRITE_WORKERS`)
- Overflow: when the queue is full, the oldest queued segment is dropped to bound memory while preserving newer context
- Metrics: queue depth, drop count, processed count, failure count, average write latency (cadence controlled by `SEGMENT_WRITE_METRICS_LOG_INTERVAL_SEC`)

## Code Layout

```
app/
├── __init__.py              # FastAPI app, HTTP routes, Socket.IO handlers, SSE
├── config.py                # Config loader (reads secret/config.toml)
├── secret/                   # config.toml (secret), models.toml (override), *.example.toml
├── database.py              # MongoDB client + collections
├── email_auth.py            # Email OTP login
├── http_client.py           # Shared httpx client
├── logger_config.py         # Logging setup
├── scribe_manager.py        # Shared transcription session logic + ElevenLabs / Gemini
├── socket_schema.py         # Socket.IO event schema validation
├── translation_service.py   # Correction + translation pipeline & queue
├── translators/             # Per-provider implementations
├── static/                  # CSS / JS / icons
└── templates/               # Jinja2 templates
```

## Viewer / Panel Transport

- **Viewer pages** (`/rt/{sid}`, `/yt/{sid}`) use SSE: `GET /api/session/{sid}/stream`, event `transcription_update`.
- **Panel** uses Socket.IO for bidirectional control and audio upload.

Full event list and APIs in [../docs/USAGE.en.md](../docs/USAGE.en.md#5-apis-and-realtime-transport).

## Storage

Field details in [../docs/USAGE.en.md](../docs/USAGE.en.md#6-data-storage). Summary:

- **MongoDB**: `rooms` (session config + owners), `transcription_segments` (committed segments), `transcription_store` (legacy), `usage_daily` (per-day usage: audio bytes / chunks accumulated per `email` + `day` (UTC) + `sid`; seconds are derived once when a report is built, so per-increment rounding cannot accumulate)
- **Redis**: `transcription:{sid}:list` (recent segments), `transcription:{sid}:partial`, `transcription:{sid}:meta`, `keywords:{sid}`, `locked_keywords:{sid}`, `text_dictionary:{sid}`

Usage is written by `/heartbeat/{sid}`: each heartbeat adds the audio accumulated since the previous one (a delta) to the room **primary owner's** record for that UTC day, while the room document keeps the absolute counters — so summing a room's daily rows reproduces the room's counters. Users see daily / monthly charts on `/user-dashboard` (`GET /api/usage?days=&months=`); admins click an email on `/dashboard` to open `/dashboard/users/{email}` for one account's report (`GET /api/users/{email}/usage`).

Admins can cap the **target languages per session** for an individual account on `/dashboard` (Max langs; `max_languages` on `POST /api/users/{email}/settings`; default `0` = unlimited). The limit follows the room's **primary owner** and applies immediately: only the first N stored languages are translated, `POST /api/session/{sid}/languages` over the limit returns 400, and `GET` reports `max_languages`. Open panels (co-owners included) receive the new limit over Socket.IO and show it in the Languages modal.

**Backfilling history**: run this once per environment when deploying the feature — from then on the heartbeat records every day itself. The room counters carry no date, but `push_audio` has always logged a cumulative `[audio_usage] session=… bytes=…` line every 30s of audio, so `python -m app.usage_backfill` differentiates those snapshots back into per-day usage (log timestamps are UTC+8 and are converted to UTC days):

```bash
docker compose exec backend ./.venv/bin/python -m app.usage_backfill            # report only
docker compose exec backend ./.venv/bin/python -m app.usage_backfill --apply --residual
```

Backfilled rows carry `source: "log_backfill"` and are written with `$setOnInsert` only. A re-run is a no-op: it skips days already in `usage_daily` and subtracts what the rollup already holds from the residual, so nothing is billed twice even with `--residual`. Limits: resolution is one log line (30s of audio); rotated-away log files cannot be recovered, and `--residual` books whatever the room counters hold beyond log coverage against each room's last activity day; rooms whose ownership was released cannot be attributed and are only reported.

## Security

- Viewer pages are fully public — no login required.
- Panel / editor / admin APIs use Email OTP login; session-level operations require the secret key or owner / co-owner permission.
- Opening `/panel/{sid}`: owners, co-owners and site admins get the panel; anyone else (signed in or not) is redirected to the viewer `/rt/{sid}` with the query kept, and signed-out visitors see a one-time "sign in to manage" link. An existing room with no owner is claimed by the first signed-in visitor who opens it. For a missing room, signed-out visitors go to `/login?next=/panel/{sid}`; signed-in visitors create it and become its owner.
- **Programmatic clients** (transcribe/realtime) authenticate with a personal API key (HTTP `Authorization: Bearer otl_…` or the Socket.IO connect `auth`). One key per user, generated at `/user-dashboard`; the server stores only its SHA-256 hash and shows the plaintext once at creation. The key is verified once at the connection handshake and not resent on every update.
- A key's permissions are derived **live** from the user record (realtime + room ownership), never baked into the key — revoking realtime/room takes effect on the next request. **One exception**: admin *management* endpoints (creating accounts, rotating others, changing settings) are refused for key-authenticated callers even when the owning account is an admin. So broadcast machines should use a **dedicated non-admin account** that merely owns the target room.
- The key id shown in the dashboard is a fingerprint derived from the hash (`otl_` + hash prefix); it leaks no character of the secret.
- `ENVIRONMENT=production` enables Secure cookies and a strict Socket.IO CORS allowlist.
- With `SMTP_HOST` unset no mail is sent; outside production the OTP is written to the log in plaintext for local testing, while production logs an error instead. **Always set `ENVIRONMENT=production` for real deployments** — docker compose passes it into the container from `.env`.
- Socket.IO events are validated via [socket_schema.py](app/socket_schema.py).

## Troubleshooting

See [../docs/USAGE.en.md#8-troubleshooting](../docs/USAGE.en.md#8-troubleshooting).
