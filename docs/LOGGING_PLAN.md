# Check tracing and logging plan

Goal: when a user says "my check was wrong / slow / failed", follow that one
check end to end from a single ID: extension → service worker → backend →
every pipeline stage → SSE events → what the card showed. Free tier only
(Render stdout, 512 MB, one worker); no paid services, no new dependencies.

Status: plan, not built. PR 0 is a security fix and should go first.

## 1. Today

- JSON log lines exist (`main.py:86-101`) but carry only `ts`, `level`, `logger`, `msg`, `exc`; `extra=` fields are dropped and `LOG_LEVEL` (set in `render.yaml`) is never read.
- A request ID is made in `middleware.py:104` and echoed in a response header, but no other log line, SSE event, JSON body or extension screen carries it. CORS allows `X-Request-ID` but doesn't expose it.
- Work in thread pools (`search._POOL`, `ai._POOL`, `stream_routes._MEMORY_POOL`/`_MODEL_POOL`, `api.py:305`) and persistence threads can't be tied to a request.
- `/check/stream` logs time-to-headers as its duration; the real check length is never logged.
- No log line for: gate outcomes, stream-cache hits, which LLM won and how long it took, hedging, knowledge fallback, final verdict and basis, persistence, total time.
- The extension keeps nothing: the service worker relays only the HTTP status on errors, so the user sees "server returned an error (500)" with nothing to report.

### Fix first: secrets and personal data in logs

| Problem | Where |
|---|---|
| Google API key in the URL query (`?key=`); a `requests` connection error includes the URL, and these are logged | `ai.py:164`, `image_check.py:79,129` (logged in full at `:106`), `chat.py:224`, `ai_config.py:150` (logged at `:114`), `embeddings.py:133` (logged at `:205`), `evidence.py:139`; `model_registry.py:308` copies the error into a ValueError |
| Emails | `auth_routes.py:168,170`, `email_utils.py:220,246,251,253,258` |
| Raw client IP on every request | `middleware.py:139,154` |
| Claim text | `retrieval/memory.py:218`, `cache.py:390`, `api.py:379,422,444` |
| Uploaded file name | `upload_routes.py:169` |

### Failures that disappear (swallowed exceptions)

`stream_routes.py:143` (memory lookup), `:205` (early answer), `:288` (knowledge fallback); `api.py:249,258,276`; `logic/decision.py:155`; `ai.py:240`; `retrieval/memory.py:183` (DEBUG only); `search.py:531-535` keeps only the exception class. Also: no global exception handler (a 500 carries no ID), 413 has no ID, and the incoming `X-Request-ID` is trusted unchecked.

## 2. IDs

- **trace_id**: one per user action (card check, popup send), 16 hex chars from `crypto.randomUUID()` in the extension.
- **request_id**: one per HTTP attempt, `X-Request-ID: <trace_id>-<n>`: `1`, `2` (cold-start retry), `m1` (`/message` fallback), `q1…` (follow-ups).
- Backend accepts only `^[A-Za-z0-9]{8,32}(-[A-Za-z0-9]{1,4})?$`, otherwise makes `srv…` and logs that it replaced it.
- Returned in: the `X-Request-ID` header on every response (with `expose_headers`), SSE `start`/`verdict`/`done`/`error`/`not_claim` events (added at emit time, never into the cached verdict), `/message` JSON (`MessageResponse.request_id`), and every error body.
- `done` also carries `stages: {memory, search, llm}` in ms.
- The card footer and error view show **Check ID 3f9a1c2b · Copy**; the popup shows it on fact cards and connection errors.

Backend context: a `ContextVar` holding a *mutable* `RequestContext` (ids, route, client, user hash, start time, stage timings). Mutable because Starlette runs dependencies and each SSE `next()` in copied contexts; mutating the shared object flows everywhere. Thread pools don't copy context, so every submit goes through `obs.submit()` / `obs.spawn()`. Work after the response finishes is tagged `late=true`.

## 3. Log line format

One JSON object per line, fixed field order, empty fields omitted:

`ts` (UTC, ms, `Z`) · `level` · `logger` · `request_id` · `trace_id` · `route` · `user` (`u:<hmac10>` / `ip:<hmac10>` / `anon`) · `client` · `client_version` · `event` · `stage` · `duration_ms` · `outcome` · `provider` · `model` · `error_type` · `error` (redacted, ≤300 chars) · `exc` (ERROR only, ≤4 KB) · `late` · `msg` · `f` (event-specific fields)

### Events

**Every request:** `http.request` (true duration, `ttfb_ms`, `stream`, `client_gone`), `http.rate_limited`, `http.too_large`, `http.unhandled`.

**`POST /check/stream`:**
`check.start` → `gate.claim` → `gate.trial` → `cache.stream` → `normalize` → `memory.lookup` (+`memory.embed`) → `search.source`\* / `search.scrape`\* / `search.breaker` / `search.rescue` → `search.done` → `guard.drop` / `guard.screen` → `sse.emit`\* → `factcheck.decide` → `llm.attempt` / `llm.hedge` / `llm.result` / `llm.timeout` → `verdict.reconcile` → `knowledge.fallback` → `verdict.final` → `persist.claim_record` / `persist.memory` → **`check.summary`** (exactly one, in `finally`: outcome, total, first-source and first-factcheck times, per-stage times, verdict, basis) / `check.error`.

**`POST /message`:**
`message.start` → `session.resolve` → `route.decide` (chat / followup / claim / image_chat) → `normalize` → `claims.extract` → `adversarial` → `settled.lookup` → `cache.partial` → `pipeline.task` (ml, grounded, inoculation, image, platform; the grounded task contains the same search/guard/llm events) → optional extras → `decision.fuse` → `decision.override` → `cooldown` → `highlights` → `persist.*` → **`message.summary`**.

**Others:** `auth.login|google|signup|otp_send` (user hash, never email), `upload.parse`, `audio.transcribe`, `bg.keepalive`, `bg.collect`.

\* DEBUG: kept in the in-memory trace buffer, written to stdout only when `LOG_LEVEL=DEBUG`.

### What may be logged

| | |
|---|---|
| **Yes** | IDs, timings, counts, verdict, confidence, basis, provider/model names, HTTP status, error class, source domains, similarity scores, language, lengths |
| **Hashed (HMAC-SHA256, `LOG_HASH_SALT`, else derived from `JWT_SECRET`)** | user id, client IP, claim (`claim_h`, normalized like the `stream:` cache key) |
| **Truncated** | provider error bodies (160 chars, after redaction); full article URLs only at DEBUG |
| **Never** | claim / chat / follow-up text, prompts, explanations, image data, upload content or names, page URLs, `Authorization`, JWTs, Google tokens, passwords, OTPs, reset tokens, API keys, `DATABASE_URL`, cookies |

## 4. Backend build

**New `app/core/observability.py`** (~300 lines; not named `logging.py`):
- `RequestContext`, `current()`, `ensure_context(route)` (tests call `_run()` directly).
- `sanitize_request_id`, `hash_id`, `claim_hash`.
- `redact()`: `?key=`/`token=`/`code=` values, `Bearer …`, JWTs, `AIza…`, `gsk_…`, `sk-…`, `csk-…`, `hf_…`, `postgres://…`, `redis://…`, emails. Runs over the final serialized line, including tracebacks.
- `ContextFilter` on the handler, so every existing `logger.*` call and third-party logger gets the IDs with no edits.
- `JsonFormatter`; `TextFormatter` for local dev (`LOG_FORMAT=text`).
- `RepeatFilter`: at most 5 identical warnings per minute, then one "suppressed N".
- `TraceBuffer`: last 200 traces × 80 events in memory (~2 MB typical, 8 MB worst case), always fed at DEBUG.
- `event()`, `stage()` context manager / `traced()` decorator (records duration and outcome, logs and re-raises on error), `submit()`, `spawn()`, `log_exception()`.
- `configure_logging()`: honours `LOG_LEVEL`/`LOG_FORMAT`, quiets `httpx`/`urllib3`/`ddgs`/`gradio_client`, replaces the uvicorn access log.

**Middleware:** a new outermost pure-ASGI `RequestContextMiddleware` (sets context, adds the header, measures true stream duration, writes `http.request`). `SecurityMiddleware` reads the context, hashes user/IP, and puts the ID on 413/429. `main.py`: `configure_logging()`, CORS `expose_headers`, handlers for `HTTPException` and `Exception` that return `request_id`.

**Instrument:** `stream_routes.check_stream`, `_run`, `_remembered`, `_persist`; `search._wave`, `_disable`, `iter_search`, `_scrape`; `evidence_guard.screen`; `ai._first_hedged`, `run_grounded_analysis`, `run_knowledge_analysis`, `_run_all_parallel`; `model_registry.try_models`; `memory.lookup`, `_nearest`, `remember`; `embeddings.embed_batch`; `api.message`, `_settled_answer`, `_run_pipeline_parallel`; `decision.decide`.

**Volume:** ~10-14 INFO lines (~5 KB) per card check; ~5 MB/day at 1,000 checks.

## 5. Extension build

- New `extension/debuglog.js` (`TLog.newTraceId/event/summary`), loaded by the service worker, content script (manifest), popup and settings.
- **Allowlisted** fields only (event, time, trace, attempt, ms, status, reason, sse, n, verdict, basis, confidence, cached, code, kind, mode, src, v); strings ≤60 chars; never text, URLs, tokens or emails.
- Stored by the service worker in `chrome.storage.local` key `debugLog`: last 50 check summaries always; last 400 events when Settings → **Debug log** (`pref_debuglog`) is on. Content script sends entries with `TRUVANTA_LOG`; it still never calls the backend.
- Service worker: sends `X-Request-ID`, relays the returned ID (`meta` event) and short error codes, logs fetch/SSE/end/idle-timeout.
- `content.js`: trace per check, attempts, client-cache hits, render outcomes, Check ID UI. `popup.js`/`config.js`: header and ID display.
- Settings: **Export debug log** (JSON download via Blob: version, browser, prod/local, entries; no account data) and **Clear**.

## 6. Debugging a report

1. The user sends the **Check ID** (and optionally the exported debug log).
2. Debug log: what the extension did. No `sw.fetch` means it never reached the server.
3. `GET /debug/trace/{id}` (admin only, `require_admin`): every event for that check, including DEBUG ones, in time order. `GET /debug/traces?outcome=error`: recent failures. In memory only, so lost on restart, deploy or sleep.
4. After a restart: search the Render log for the first 8 characters of the ID; read `check.summary` first, then `llm.attempt` and `search.source`.
5. "Why this verdict": `verdict.final`, `knowledge.fallback`, `factcheck.decide`, `decision.fuse`/`override`, `memory.lookup outcome=instant`.

## 7. Tests

- `test_observability.py`: ID validation, every redaction pattern (including a ConnectionError with `?key=`), formatter order, `stage()`, context through `submit()`/`spawn()`, buffer caps under threads, hash stability, repeat suppression.
- `test_request_tracing.py`: header and SSE IDs, invalid IDs replaced, every record during a request has the ID, **privacy regression** (claim text, Bearer token and a fake key never appear in captured logs), one summary per check, 500s return an ID, 429 has the header.
- `test_debug_trace.py`: 401 / 403 / 200 / 404, outcome filter.
- `.github/scripts/test-debuglog.js` in the CI extension job: allowlist, caps, ID format.

## 8. Rollout

| # | PR | Size |
|---|---|---|
| 0 | `fix: keep API keys and emails out of logs`: Google keys via `x-goog-api-key` header; `redact()` at the logging points; email/IP/claim/filename lines | S, ~80 lines |
| 1 | `feat: structured logging core` (`observability.py`, `configure_logging`, tests) | M |
| 2 | `feat: request IDs end to end (backend)` (middleware, handlers, SSE/JSON IDs, privacy tests) | M |
| 3 | `feat: trace the card check` (`stream_routes`, memory, swallowed exceptions) | M |
| 4 | `feat: trace search, guard and LLM attempts` | M |
| 5 | `feat: trace /message` | M |
| 6 | `feat: admin trace endpoint` | S |
| 7 | `feat(ext): check IDs and debug log` (needs PR 2; ships as a release) | L |
| 8 | `docs: debugging runbook` + env vars in `.env.example`/`render.yaml` | S |

## Not verified yet

- That Starlette copies contextvars into each `next()` of a sync SSE generator (the mutable-context design is safe either way; PR 2's tests should prove it).
- Whether gunicorn's `UvicornWorker` writes its own access lines in production.
- Render free-tier log retention and search.
- Whether the Fact Check API (`evidence.py:139`) accepts the `x-goog-api-key` header; keep the redactor until tested.
- Whether a client leaving mid-stream reliably raises `GeneratorExit` in the sync generator.
