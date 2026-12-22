# This file is part of g0v/OpenTransLive.
# Copyright (c) 2025 Sean Gau <rrtw0627@gmail.com>
# Licensed under the GNU AGPL v3.0
# See LICENSE for details.

import asyncio
import base64
import collections
import hashlib
import io
import json
import math
import os
import re
import secrets
import time
import uuid
import weakref
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote, urlsplit

import anyio
import dotenv
import itsdangerous
import redis.asyncio as redis
import socketio
from cachetools import TTLCache
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi_limiter import FastAPILimiter
from fastapi_limiter.depends import RateLimiter
from starlette.middleware.sessions import SessionMiddleware

dotenv.load_dotenv(override=True)

from .config import SETTINGS, REALTIME_SETTINGS, REDIS_URL, IS_PRODUCTION, SOURCE_CODE_URL, PROFESSIONAL_SERVICES_URL, SITE_TEMPLATES_DIR
try:
    from .config import EMAIL_SETTINGS
except ImportError:
    EMAIL_SETTINGS = {}

if not SETTINGS.get("SECRET_KEY"):
    raise RuntimeError(
        "SECRET_KEY must be set in config/env. Refusing to start with an "
        "ephemeral fallback — that silently invalidates every session cookie "
        "on restart."
    )
from .database import (rooms_collection, transcription_store_collection, transcription_segments_collection,
                       users_collection, usage_daily_collection, init_indexes)
from .logger_config import setup_logger, log_exception
from .scribe_manager import (AUDIO_BYTES_PER_SEC, SCRIBE_MANAGERS, ScribeSessionManager,
                             configured_stt_providers, create_scribe_manager,
                             normalize_language_code, same_stt_language_codes)
from .socket_schema import (
    validate_sync_payload,
    validate_audio_buffer_append_payload,
    check_timestamp,
    MAX_TRANSLATED_LANGS,
)
from .email_auth import (
    OTP_CHALLENGE_COOKIE,
    OTP_TTL,
    validate_email_format,
    generate_otp,
    new_otp_challenge,
    valid_otp_challenge,
    client_network,
    store_otp,
    discard_otp,
    verify_otp,
    send_otp_email,
    get_or_create_user,
)
from .api_key import generate_api_key, hash_api_key, looks_like_api_key

# Setup logger
logger = setup_logger(__name__)

# Session manager caches: max 512 concurrent sessions.
# When a session is evicted by cachetools (TTL expiry or capacity), its manager is
# stopped so background tasks are cleaned up promptly.
# TTL is refreshed by every heartbeat (30s) and every audio chunk, so it only
# fires when a session is truly idle. 300s gives plenty of slack for network
# jitter that drops a heartbeat or two without tearing down the ElevenLabs WS.
_MANAGER_CACHE_TTL = 300  # seconds (5 min)
_MANAGER_CACHE_MAX = 512
_YOUTUBE_CACHE_TTL = 60   # seconds; unrelated to manager lifecycle
_SEGMENT_WRITE_WORKERS = max(1, int(os.getenv("SEGMENT_WRITE_WORKERS", "2")))
_SEGMENT_WRITE_QUEUE_MAXSIZE = max(1, int(os.getenv("SEGMENT_WRITE_QUEUE_MAXSIZE", "500")))
_SEGMENT_WRITE_METRICS_LOG_INTERVAL = max(
    1.0, float(os.getenv("SEGMENT_WRITE_METRICS_LOG_INTERVAL_SEC", "10"))
)
# Fixed local safety budgets, not deployment policy: without them a blackholed
# Redis or MongoDB parks caption work (and shutdown) forever. No max_connections:
# every SSE viewer holds a pub/sub connection from this pool for its whole
# lifetime, so a cap starves the command/publish path long before Redis does.
_SEGMENT_WRITE_DRAIN_TIMEOUT = 5.0
_REDIS_CONNECT_TIMEOUT = 2.0
_REDIS_SOCKET_TIMEOUT = 5.0


def _create_redis_client():
    return redis.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=_REDIS_CONNECT_TIMEOUT,
        socket_timeout=_REDIS_SOCKET_TIMEOUT,
    )



class _SocketRateLimiter:
    """In-memory sliding-window rate limiter for Socket.IO events."""

    def __init__(self):
        self._timestamps: dict[str, collections.deque] = {}

    def check(self, socket_id: str, event: str, max_calls: int, window: float) -> bool:
        """Return True if the call is allowed, False if rate-limited."""
        now = time.monotonic()
        key = f"{socket_id}:{event}"
        timestamps = self._timestamps.get(key)
        if timestamps is None:
            timestamps = collections.deque()
            self._timestamps[key] = timestamps

        # Prune expired entries -- O(1) per pop with deque
        cutoff = now - window
        while timestamps and timestamps[0] <= cutoff:
            timestamps.popleft()

        if len(timestamps) >= max_calls:
            return False

        timestamps.append(now)
        return True

    def cleanup(self, socket_id: str) -> None:
        """Remove all tracking data for a disconnected socket."""
        keys_to_remove = [k for k in self._timestamps if k.startswith(f"{socket_id}:")]
        for k in keys_to_remove:
            del self._timestamps[k]


_socket_limiter = _SocketRateLimiter()

# Every Socket.IO client is an operator (panel, realtime/transcribe clients;
# viewers use SSE), so these caps apply to every socket. Counts are in-memory,
# which is correct with the single worker the deployment runs.
_MAX_OPERATOR_SOCKETS = 5000
_MAX_ANONYMOUS_OPERATOR_SOCKETS = 4000
_MAX_OPERATOR_SOCKETS_PER_NETWORK = 50
_MAX_OPERATOR_SOCKETS_PER_ACCOUNT = 50


class _OperatorSocketLimiter:
    """Concurrent-socket caps: total, per network, and per account (sockets
    without an account share the anonymous cap instead)."""

    def __init__(self):
        self._total = 0
        self._anonymous = 0
        self._per_network: dict[str, int] = {}
        self._per_account: dict[str, int] = {}

    def acquire(self, network: str, account: str) -> bool:
        if self._total >= _MAX_OPERATOR_SOCKETS:
            return False
        if self._per_network.get(network, 0) >= _MAX_OPERATOR_SOCKETS_PER_NETWORK:
            return False
        if account:
            if self._per_account.get(account, 0) >= _MAX_OPERATOR_SOCKETS_PER_ACCOUNT:
                return False
            self._per_account[account] = self._per_account.get(account, 0) + 1
        else:
            if self._anonymous >= _MAX_ANONYMOUS_OPERATOR_SOCKETS:
                return False
            self._anonymous += 1
        self._per_network[network] = self._per_network.get(network, 0) + 1
        self._total += 1
        return True

    def release(self, network: str, account: str) -> None:
        self._total -= 1
        _decrement(self._per_network, network)
        if account:
            _decrement(self._per_account, account)
        else:
            self._anonymous -= 1


def _decrement(counts: dict[str, int], key: str) -> None:
    remaining = counts.get(key, 0) - 1
    if remaining > 0:
        counts[key] = remaining
    else:
        counts.pop(key, None)


class _NetworkRateLimiter:
    """Sliding-window limiter keyed by client network. Separate from
    _SocketRateLimiter, whose cleanup is per socket id and would leak these keys."""

    def __init__(self, max_calls: int, window: float):
        self._max_calls = max_calls
        self._window = window
        self._timestamps: dict[str, collections.deque] = {}
        self._next_sweep = 0.0

    @staticmethod
    def _prune(stamps: collections.deque, cutoff: float) -> None:
        while stamps and stamps[0] <= cutoff:
            stamps.popleft()

    def check(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        # Once per window, drop networks that stopped connecting, so the map
        # holds only recent ones without scanning it on every connect.
        if now >= self._next_sweep:
            self._next_sweep = now + self._window
            for stale_key in list(self._timestamps):
                stamps = self._timestamps[stale_key]
                self._prune(stamps, cutoff)
                if not stamps:
                    del self._timestamps[stale_key]
        stamps = self._timestamps.setdefault(key, collections.deque())
        self._prune(stamps, cutoff)
        if len(stamps) >= self._max_calls:
            return False
        stamps.append(now)
        return True


_operator_sockets = _OperatorSocketLimiter()
_socket_slots: dict[str, tuple[str, str]] = {}  # socket id -> (network, account)
_shutting_down = False
_socket_upgrade_limiter = _NetworkRateLimiter(max_calls=120, window=60.0)
# A socket that has not joined a session by then is disconnected.
_JOIN_DEADLINE_SECS = 10.0
_join_deadline_tasks: dict[str, asyncio.Task] = {}


class _ManagerTTLCache(TTLCache):
    """TTLCache that calls manager.stop() when an entry is evicted."""

    @staticmethod
    def _schedule_stop(manager) -> None:
        """Stop an evicted manager without blocking the synchronous cache API."""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(manager.stop())
        except RuntimeError:
            pass  # No running loop (e.g. during interpreter shutdown) — skip.

    def expire(self, time=None):
        """Expire stale entries and stop every manager removed by TTL.

        ``TTLCache.popitem()`` only covers capacity eviction. TTL expiration is
        performed separately by ``TTLCache.expire()``, so overriding popitem alone
        silently discarded managers while leaving their background tasks running.
        """
        expired = super().expire(time)
        for _key, manager in expired:
            self._schedule_stop(manager)
        return expired

    def popitem(self):
        key, manager = super().popitem()
        self._schedule_stop(manager)
        return key, manager


active_scribe_managers: TTLCache = _ManagerTTLCache(
    maxsize=_MANAGER_CACHE_MAX, ttl=_MANAGER_CACHE_TTL
)
active_translation_managers: TTLCache = _ManagerTTLCache(
    maxsize=_MANAGER_CACHE_MAX, ttl=_MANAGER_CACHE_TTL
)
# Emit the leading partial immediately, then collapse bursts to their latest payload.
_PARTIAL_DEBOUNCE_WINDOW = 0.075  # seconds
_partial_debounce_tasks: dict[str, asyncio.Task] = {}
# TTL prevents inactive session IDs from accumulating indefinitely.
_partial_last_emit_started: TTLCache = TTLCache(
    maxsize=_MANAGER_CACHE_MAX, ttl=_MANAGER_CACHE_TTL
)
# Per-session locks serializing the read-modify-write on transcription:{sid}:partial so that
# flow_only client partials, server scribe translation partials, and commits cannot interleave
# across the read->write await gap and stomp each other. Valid only while SERVER_WORKERS == 1
# (single uvicorn process / event loop); with multiple workers this must move to Redis-level CAS.
# WeakValueDictionary so locks vanish once no coroutine holds or waits on them.
_partial_rmw_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()
# Per-segment locks serialize the queued initial write and every later revision.
_segment_write_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()
# Segments deleted from the panel, keyed like _segment_write_locks. A deleted
# line's initial write can still be waiting in segment_write_queue; this stops it
# from re-creating the document. The TTL comfortably outlasts the queue.
_deleted_segments: TTLCache = TTLCache(maxsize=10_000, ttl=600)
# Per-session locks to prevent concurrent _get_or_create_scribe_manager calls from racing.
# WeakValueDictionary so entries vanish once no caller is holding / waiting on the lock;
# otherwise every session_id ever seen would leak an asyncio.Lock for the life of the process.
_scribe_create_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()
# Per-session locks serializing audio accounting: snapshotting the manager's
# absolute counters, reserving the delta, writing the per-day rollup, and
# persisting the room absolutes must happen as one unit. Two concurrent
# heartbeats for the same sid (two panels sharing the lock key, or a client
# retrying) would otherwise interleave across those awaits and write a stale
# absolute over a newer one, or roll back a delta another call reserved.
_usage_flush_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def _get_or_create_lock(registry: "weakref.WeakValueDictionary[str, asyncio.Lock]", key: str) -> asyncio.Lock:
    # Atomic in asyncio: no await between .get() and the assignment, so two concurrent
    # callers cannot each install a separate Lock for the same key.
    lock = registry.get(key)
    if lock is None:
        lock = asyncio.Lock()
        registry[key] = lock
    return lock


def _segment_lock_key(sid: str, start_time: float) -> str:
    """Return one canonical lock key for numerically identical segment times."""
    return f"{sid}:{float(start_time)!r}"


class SegmentWriteQueue:
    """Bounded Mongo write queue with fixed workers and basic backpressure metrics."""

    def __init__(self, *, workers: int, maxsize: int, metrics_log_interval: float):
        self.queue: asyncio.Queue[tuple[str, dict, Any] | None] = asyncio.Queue(maxsize=maxsize)
        self.workers = workers
        self.metrics_log_interval = metrics_log_interval
        self._tasks: list[asyncio.Task] = []
        self._enqueued = 0
        self._processed = 0
        self._dropped = 0
        self._failed = 0
        self._write_latency_total_ms = 0.0
        self._last_metrics_log = time.monotonic()

    def start(self) -> None:
        if self._tasks:
            return
        self._tasks = [
            asyncio.create_task(self._worker_loop(idx), name=f"segment-writer-{idx}")
            for idx in range(self.workers)
        ]

    async def stop(self) -> None:
        if not self._tasks:
            return
        # Drain committed segments, but never let an unavailable MongoDB keep the
        # process alive past its shutdown budget.
        try:
            async with asyncio.timeout(_SEGMENT_WRITE_DRAIN_TIMEOUT):
                await self.queue.join()
        except TimeoutError:
            logger.error(
                "segment_write_queue drain timed out after %.1fs; queue_depth=%d",
                _SEGMENT_WRITE_DRAIN_TIMEOUT,
                self.queue.qsize(),
            )
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            while True:
                try:
                    self.queue.get_nowait()
                    self.queue.task_done()
                except asyncio.QueueEmpty:
                    break
        else:
            for _ in self._tasks:
                await self.queue.put(None)
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._log_metrics(force=True)

    def enqueue(self, sid: str, segment: dict, stream_start_time: Any) -> bool:
        if self.queue.full():
            # Drop the oldest queued item to keep memory bounded and preserve recency.
            try:
                _ = self.queue.get_nowait()
                self.queue.task_done()
                self._dropped += 1
            except asyncio.QueueEmpty:
                pass

        try:
            self.queue.put_nowait((sid, segment, stream_start_time))
        except asyncio.QueueFull:
            self._dropped += 1
            return False

        self._enqueued += 1
        return True

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            item = await self.queue.get()
            if item is None:
                self.queue.task_done()
                break

            sid, segment, stream_start_time = item
            started = time.perf_counter()
            try:
                await _save_segment_to_mongo(sid, segment, stream_start_time)
                self._processed += 1
            except Exception as e:
                self._failed += 1
                log_exception(logger, e, f"segment write worker {worker_idx} failed")
            finally:
                self._write_latency_total_ms += (time.perf_counter() - started) * 1000
                self.queue.task_done()
                self._log_metrics()

    def snapshot(self) -> dict[str, float | int]:
        avg_latency_ms = (
            self._write_latency_total_ms / self._processed if self._processed > 0 else 0.0
        )
        return {
            "queue_depth": self.queue.qsize(),
            "queue_maxsize": self.queue.maxsize,
            "workers": self.workers,
            "enqueued": self._enqueued,
            "processed": self._processed,
            "dropped": self._dropped,
            "failed": self._failed,
            "avg_write_latency_ms": round(avg_latency_ms, 2),
        }

    def _log_metrics(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_metrics_log) < self.metrics_log_interval:
            return
        metrics = self.snapshot()
        logger.info(
            "segment_write_queue metrics depth=%s/%s workers=%s enqueued=%s processed=%s dropped=%s failed=%s avg_write_ms=%s",
            metrics["queue_depth"],
            metrics["queue_maxsize"],
            metrics["workers"],
            metrics["enqueued"],
            metrics["processed"],
            metrics["dropped"],
            metrics["failed"],
            metrics["avg_write_latency_ms"],
        )
        self._last_metrics_log = now


segment_write_queue = SegmentWriteQueue(
    workers=_SEGMENT_WRITE_WORKERS,
    maxsize=_SEGMENT_WRITE_QUEUE_MAXSIZE,
    metrics_log_interval=_SEGMENT_WRITE_METRICS_LOG_INTERVAL,
)


async def _get_or_create_scribe_manager(session_id, *, force_new: bool = False) -> ScribeSessionManager:
    """Return the existing running ScribeSessionManager for the session, or create a new one.
    Pass force_new=True to unconditionally restart (e.g. after a language change).
    """
    async with _get_or_create_lock(_scribe_create_locks, session_id):
        existing: ScribeSessionManager | None = active_scribe_managers.get(session_id)
        if existing and existing.is_running and not force_new:
            return existing

        if existing is not None and (not existing.api_key or existing.rejected) and not force_new:
            # Misconfigured server (no API key for the chosen provider) or a session the
            # provider refused for good (credentials, quota, terms): a replacement would
            # be refused the same way, so keep the dead manager instead of churning one —
            # and one provider connection — per audio chunk. It already reported
            # "stopped" to the panel. Mic off/on or a provider/language change retries at
            # once; with the mic left on, the dead manager is not kept alive by the panel
            # heartbeat, so its cache eviction (5 min) lets the next audio chunk retry.
            return existing

        if existing is not None:
            # The manager built below takes over this session's panel status, so the
            # outgoing one has to stop speaking for it first — synchronously, before
            # its stop() task gets a chance to run.
            existing.mark_superseded()
            asyncio.create_task(existing.stop())

        from .translation_service import (get_session_scribe_language, get_session_partial_interval,
                                          get_session_stt_provider, get_keywords_and_locked,
                                          get_session_languages, get_glossary, with_glossary_keywords)
        language_code = await get_session_scribe_language(redis_client, session_id)
        partial_interval = await get_session_partial_interval(session_id)
        provider = await get_session_stt_provider(redis_client, session_id)
        # Only pinned keywords and glossary spellings bias recognition: the unpinned
        # keywords are reranked and pruned automatically, and an operator should decide
        # what the model is pushed toward.
        current_keywords, pinned_keywords = await get_keywords_and_locked(redis_client, session_id)
        glossary = await get_glossary(redis_client, session_id)
        translate_languages = await get_session_languages(redis_client, session_id)
        keyterms = with_glossary_keywords(
            pinned_keywords, glossary, language_code, scores=current_keywords
        )
        manager = create_scribe_manager(provider, session_id, on_scribe_transcription, language_code=language_code,
                                        partial_interval=partial_interval, status_callback=_emit_scribe_status,
                                        keyterms=keyterms, translate_languages=translate_languages)
        manager.yt_start_time = await get_youtube_start_time(session_id)
        active_scribe_managers[session_id] = manager
        asyncio.create_task(manager.start())
        return manager


async def _on_keywords_reranked(session_id: str) -> None:
    """Refresh live STT keyterms when keyword reranking updates mention scores."""
    if session_id not in active_scribe_managers:
        return
    from .translation_service import get_glossary, get_keywords_and_locked, with_glossary_keywords
    async with _get_or_create_lock(_scribe_create_locks, session_id):
        manager = active_scribe_managers.get(session_id)
        if manager is None:
            return
        glossary = await get_glossary(redis_client, session_id)
        if not glossary:
            return
        # Re-read under the lock so a concurrent pin or score update is never clobbered.
        current_keywords, current_locked = await get_keywords_and_locked(redis_client, session_id)
        manager.set_keyterms(
            with_glossary_keywords(current_locked, glossary, manager.language_code, scores=current_keywords)
        )


def _get_or_create_translation_manager(session_id):
    """Return existing TranslationQueueManager or create and start a new one."""
    manager = active_translation_managers.get(session_id)
    if not manager:
        from .translation_service import TranslationQueueManager
        manager = TranslationQueueManager(on_translation_completed, get_cached_transcription)
        active_translation_managers[session_id] = manager
        manager.start()
    return manager


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _shutting_down
    _shutting_down = False
    # Startup
    await init_indexes()
    _limiter_redis = _create_redis_client()
    await FastAPILimiter.init(_limiter_redis)
    segment_write_queue.start()
    from .translation_service import set_keywords_reranked_callback
    set_keywords_reranked_callback(_on_keywords_reranked)
    yield
    # Shutdown
    logger.info("Shutting down resources")
    _shutting_down = True
    # Disconnect active operator sockets first so connected panels reconnect
    # immediately instead of streaming audio into managers that are stopping.
    for sock_id in list(_socket_slots.keys()):
        try:
            await sio.disconnect(sock_id)
        except Exception as e:
            log_exception(logger, e, f"Failed to disconnect socket during shutdown")
    await FastAPILimiter.close()

    # Stop all active scribe managers (snapshot first to avoid mutation during
    # iteration). Each submits its last open segment to the translation manager.
    for manager in list(active_scribe_managers.values()):
        await manager.stop()

    # Translation managers drain those commits, so they stop before the translator
    # and its shared HTTP client are closed underneath them. Concurrently: each
    # drain may take up to _COMMIT_DRAIN_SECS, and stop_grace_period budgets for
    # one drain, not one per session.
    await asyncio.gather(
        *(manager.stop() for manager in list(active_translation_managers.values())),
        return_exceptions=True,
    )

    from .translators import close_translator
    await close_translator()
    await segment_write_queue.stop()

# Initialize FastAPI app with lifespan.
# ReDoc/Swagger are served at /redoc and /docs but expose only the API-key
# surface (see _public_api_openapi below), never the browser-only endpoints.
app = FastAPI(
    title="OpenTransLive API",
    version="1.0.0",
    description=(
        "Endpoints callable with a personal API key.\n\n"
        "Authenticate every request with `Authorization: Bearer otl_...` "
        "(create the key from your user dashboard). Permissions are derived "
        "live from your account, so revoking realtime/admin takes effect "
        "immediately."
    ),
    lifespan=lifespan,
)

# Endpoint function names reachable with an API key (they resolve the caller via
# get_identity / require_identity / require_realtime / _require_session_owner /
# _require_session_primary_owner). Admin-management endpoints are cookie-only
# (Identity.can_admin) and browser pages are HTML, so both are excluded here.
_PUBLIC_API_ENDPOINTS = {
    "create_api_key", "revoke_api_key", "get_me", "get_my_usage",
    "create_room", "list_rooms",
    "get_session_languages_endpoint", "update_session_languages_endpoint",
    "get_session_keywords_endpoint", "update_session_keywords_endpoint",
    "get_session_auto_keywords_endpoint", "update_session_auto_keywords_endpoint",
    "get_session_text_dictionary_endpoint", "update_session_text_dictionary_endpoint",
    "get_session_scribe_language_endpoint", "update_session_scribe_language_endpoint",
    "get_session_stt_provider_endpoint", "update_session_stt_provider_endpoint",
    "get_session_translate_tone_endpoint", "update_session_translate_tone_endpoint",
    "get_session_co_owners_endpoint", "add_session_co_owner_endpoint",
    "remove_session_co_owner_endpoint",
    "update_session_segment_endpoint", "delete_session_segment_endpoint",
    "delete_session",
}

# JSON request bodies for the endpoints that read `await request.json()`. The
# handlers keep their own validation; these entries only teach ReDoc what to
# send (path params and typed query params are documented automatically).
_PUBLIC_API_REQUEST_BODIES: dict[str, dict] = {
    "create_room": {
        "description": "Optional. Supply `sid` to claim a specific room id; omit to auto-generate one.",
        "schema": {"type": "object", "properties": {
            "sid": {"type": "string", "description": "Desired room id (4–64 chars, [A-Za-z0-9_-])."}}},
        "example": {"sid": "my-live-room"},
    },
    "update_session_languages_endpoint": {
        "required": True,
        "schema": {"type": "object", "required": ["languages"], "properties": {
            "languages": {"type": "array",
                          "items": {"type": "string", "maxLength": 32},
                          "description": "Target translation languages. At most the account's "
                                         "`max_languages` (see GET; 0 = unlimited). An empty "
                                         "list disables translation (it does not fall back to "
                                         "the deployment default)."}}},
        "example": {"languages": ["en", "ja", "ko"]},
    },
    "update_session_keywords_endpoint": {
        "required": True,
        "schema": {"type": "object", "required": ["keywords"], "properties": {
            "keywords": {"type": "array", "items": {"type": "string", "maxLength": 128},
                         "description": "Domain keywords that guide transcript correction."},
            "locked_keywords": {"type": "array", "items": {"type": "string", "maxLength": 128},
                                "description": "Optional. Pinned keywords: never dropped, and sent to "
                                               "the speech engine as recognition bias from its next "
                                               "connection (no reconnect is forced). ElevenLabs uses "
                                               "at most 50 pins of up to 20 characters."}}},
        "example": {"keywords": ["OpenTransLive", "g0v"], "locked_keywords": ["g0v"]},
    },
    "update_session_auto_keywords_endpoint": {
        "required": True,
        "schema": {"type": "object", "required": ["enabled"], "properties": {
            "enabled": {"type": "boolean",
                        "description": "Whether committed transcript lines automatically add AI-extracted keywords (default true)."}}},
        "example": {"enabled": False},
    },
    "update_session_text_dictionary_endpoint": {
        "required": True,
        "schema": {"type": "object", "required": ["text_dictionary"], "properties": {
            "text_dictionary": {"type": "array", "maxItems": 200,
                "items": {"type": "object", "required": ["from", "to"], "properties": {
                    "from": {"type": "string", "maxLength": 200},
                    "to": {"type": "string", "maxLength": 200}}},
                "description": "Replacement rules applied to recognized text."}}},
        "example": {"text_dictionary": [{"from": "open trans", "to": "OpenTrans"}]},
    },
    "update_session_scribe_language_endpoint": {
        "required": True,
        "schema": {"type": "object", "properties": {
            "language": {"type": "string",
                         "description": "Code to force detection; empty string clears (auto-detect). "
                                        "Spell it the way the session's provider does: ISO 639-1/639-3 "
                                        "for elevenlabs ('zho'), BCP-47 for gemini ('cmn-Hant-TW')."}}},
        "example": {"language": "en"},
    },
    "update_session_stt_provider_endpoint": {
        "required": True,
        "schema": {"type": "object", "properties": {
            "provider": {"type": "string", "enum": ["elevenlabs", "gemini", ""],
                         "description": "Transcription engine; empty string restores the server default. "
                                        "Changing it clears the forced detect language."}}},
        "example": {"provider": "gemini"},
    },
    "update_session_translate_tone_endpoint": {
        "required": True,
        "schema": {"type": "object", "properties": {
            "tone": {"type": "string", "maxLength": 64,
                     "description": "Free-text tone (1–64 word chars, spaces, or hyphens); empty clears."}}},
        "example": {"tone": "formal"},
    },
    "add_session_co_owner_endpoint": {
        "required": True,
        "schema": {"type": "object", "required": ["email"], "properties": {
            "email": {"type": "string", "format": "email", "description": "Co-owner email to grant access."}}},
        "example": {"email": "cohost@example.com"},
    },
    "update_session_segment_endpoint": {
        "required": True,
        "schema": {"type": "object", "required": ["start_time"], "properties": {
            "start_time": {"type": "number", "description": "Identifies the committed segment to edit."},
            "corrected": {"type": "string", "maxLength": 5000, "description": "Optional. Corrected source text."},
            "translated": {"type": "object", "additionalProperties": {"type": "string", "maxLength": 5000},
                           "description": "Optional. Per-language corrected translations, keyed by language code."}}},
        "example": {"start_time": 12.34, "corrected": "Hello world", "translated": {"ja": "こんにちは世界"}},
    },
}


def _apply_request_bodies(schema: dict, routes: list) -> None:
    """Attach the documented request bodies to their operations in `schema`."""
    for route in routes:
        spec = _PUBLIC_API_REQUEST_BODIES.get(getattr(route, "name", None))
        if not spec:
            continue
        media: dict = {"schema": spec["schema"]}
        if "example" in spec:
            media["example"] = spec["example"]
        request_body = {"required": spec.get("required", False),
                        "content": {"application/json": media}}
        if spec.get("description"):
            request_body["description"] = spec["description"]
        for method in route.methods:
            op = schema["paths"].get(route.path, {}).get(method.lower())
            if op is not None:
                op["requestBody"] = request_body


def _public_api_openapi() -> dict:
    """Build an OpenAPI schema containing only the API-key-callable endpoints,
    with a Bearer security scheme applied globally so ReDoc renders the auth."""
    if app.openapi_schema:
        return app.openapi_schema
    routes = [r for r in app.routes if getattr(r, "name", None) in _PUBLIC_API_ENDPOINTS]
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=routes,
    )
    _apply_request_bodies(schema, routes)
    schema.setdefault("components", {})["securitySchemes"] = {
        "ApiKey": {"type": "http", "scheme": "bearer", "bearerFormat": "otl_..."}
    }
    schema["security"] = [{"ApiKey": []}]
    app.openapi_schema = schema
    return schema


app.openapi = _public_api_openapi

# Add session middleware.
# SameSite=Lax blocks cross-site POST/DELETE cookie attachment — the main CSRF
# mitigation for /api/session/{sid}/... and /heartbeat. Secure is enabled in
# production so the cookie is never sent over plain HTTP.
app.add_middleware(
    SessionMiddleware,
    secret_key=SETTINGS["SECRET_KEY"],
    same_site="lax",
    https_only=IS_PRODUCTION,
)

# Setup templates
timestamp = datetime.now(timezone.utc).timestamp()
templates = Jinja2Templates(directory=[d for d in (SITE_TEMPLATES_DIR, "app/templates") if d])
templates.env.globals["timestamp"] = timestamp
templates.env.globals["source_code_url"] = SOURCE_CODE_URL
templates.env.globals["professional_services_url"] = PROFESSIONAL_SERVICES_URL

# Mount static files
static_dir = Path("app/static")
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")



def _parse_socket_cors_origins() -> list[str] | str:
    """Resolve the Socket.IO CORS allowlist from SOCKET_CORS_ALLOWED_ORIGINS.

    Production: the env var is required, must be a comma-separated list of
    explicit origins, and rejects '*' outright. Development: if unset, falls
    back to common localhost origins; '*' is allowed so frontend devs can
    point arbitrary tools at a local server.
    """
    raw = os.environ.get("SOCKET_CORS_ALLOWED_ORIGINS", "").strip()

    if IS_PRODUCTION:
        if not raw:
            raise RuntimeError(
                "SOCKET_CORS_ALLOWED_ORIGINS must be set in production. "
                "Provide a comma-separated allowlist of origins "
                "(e.g. 'https://example.com,https://app.example.com'). "
                "Wildcard '*' is not accepted in production."
            )
        origins = [o.strip() for o in raw.split(",") if o.strip()]
        if not origins or any(o == "*" for o in origins):
            raise RuntimeError(
                "SOCKET_CORS_ALLOWED_ORIGINS must not contain '*' in production."
            )
        return origins

    if not raw:
        return [
            "http://localhost:5000",
            "http://127.0.0.1:5000",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]
    if raw == "*":
        return "*"
    return [o.strip() for o in raw.split(",") if o.strip()]


_SOCKET_CORS_ORIGINS = _parse_socket_cors_origins()

# Socket.IO fan-out is intentionally process-local. The transcription managers,
# debounce state, rate limiter, and partial RMW locks already require one uvicorn
# worker; adding a Redis client manager here would only add a Redis publish to
# every Socket.IO emit. SSE viewers keep their separate Redis pub/sub channel.
sio = socketio.AsyncServer(
    async_mode='asgi',
    cors_allowed_origins=_SOCKET_CORS_ORIGINS,
    logger=False
)

# Wrap with ASGI application
socket_app = socketio.ASGIApp(sio, other_asgi_app=app)

youtube_data_cache: TTLCache = TTLCache(maxsize=256, ttl=_YOUTUBE_CACHE_TTL)

redis_client = _create_redis_client()

TRANSCRIPTION_TTL = 3600
TRANSCRIPTION_ZSET_MAX = 250
SSE_RETRY_MS = 3000
SSE_HEARTBEAT_SECONDS = 15
# Ceiling on the shielded disconnect cleanup below. redis_client is built without
# a socket timeout, so an unresponsive Redis would otherwise pin the cancelled
# request task and its connection forever -- the shield makes those awaits
# uninterruptible by design.
SSE_CLEANUP_TIMEOUT_SECONDS = 5
VIEWER_PRESENCE_TTL = 35
VIEWER_PRESENCE_REFRESH = 10


def _transcription_room_channel(sid: str) -> str:
    return f"room:{sid}"


def _viewer_presence_key(sid: str) -> str:
    return f"viewer_presence:{sid}"


async def _viewer_presence_op(
    sid: str,
    *,
    add: str | None = None,
    remove: str | None = None,
    label: str = "viewer presence",
) -> int:
    key = _viewer_presence_key(sid)
    now = time.time()
    try:
        pipe = redis_client.pipeline()
        if add is not None:
            pipe.zadd(key, {add: now})
        if remove is not None:
            pipe.zrem(key, remove)
        pipe.zremrangebyscore(key, "-inf", now - VIEWER_PRESENCE_TTL)
        pipe.zcard(key)
        pipe.expire(key, VIEWER_PRESENCE_TTL)
        results = await pipe.execute()
        return int(results[-2] or 0)
    except Exception as e:
        log_exception(logger, e, f"Redis {label} error for {_hash_token(sid)}")
        return 0


async def _emit_viewer_count(sid: str, count: int) -> None:
    await sio.emit("viewer_count_update", {"session_id": sid, "viewer_count": count}, room=sid)


async def _emit_session_settings_update(sid: str, kind: str) -> None:
    """Notify panel clients that a session setting has changed.

    Only sockets that completed `join_session` (panel primary owner + co-owners,
    not viewers) are in the room, so this is safe to broadcast unconditionally.
    """
    await sio.emit("session_settings_updated", {"session_id": sid, "kind": kind}, room=sid)


async def _emit_socket_error(socket_id: str, code: str, message: str) -> None:
    """Report a rejected socket event to one client.

    `code` is the whole vocabulary of this event and the panel branches on it: only
    the auth family ('unauthorized', 'realtime_token_required') stops the mic — see
    FATAL_ERROR_CODES in static/js/realtime.js. Everything else ('invalid_payload',
    'rate_limited') is surfaced and the broadcast keeps running, so a new code that
    should be fatal has to be added there too or it will silently be treated as
    recoverable. Emitting through here keeps that list greppable from one place.
    """
    await sio.emit('error', {'code': code, 'message': message}, to=socket_id)


async def _emit_unauthorized(socket_id: str, message: str = 'Unauthorized') -> None:
    """The auth rejection, by far the most repeated one. See _emit_socket_error."""
    await _emit_socket_error(socket_id, 'unauthorized', message)


async def _emit_scribe_status(sid: str, status: dict) -> None:
    """Report transcription pipeline health (connected / reconnecting / stopped) to
    panel clients.

    Deliberately its own event rather than `error`: the panel's `error` handler kills
    the mic, and a transient reconnect must not do that. Same room semantics as
    _emit_session_settings_update — only sockets that completed `join_session`.
    """
    await sio.emit("scribe_status", {"session_id": sid, **status}, room=sid)


async def _replay_scribe_status(socket_id: str, sid: str) -> None:
    """Send the current transcription state to a socket that just joined.

    _emit_status only fires on transitions, so a panel that reloads or whose socket
    blips mid-outage would otherwise never hear about it: it would repaint "Connected"
    on joined_session and stay falsely green for the rest of the outage.
    """
    manager: ScribeSessionManager | None = active_scribe_managers.get(sid)
    state = manager.status if manager else None
    if not state:
        return
    # status_extra rides along so the replay matches the live broadcast: without the
    # `reason`, a panel that reloads against a misconfigured server reads the terminal
    # stop as an ordinary one and waits forever for a recovery that isn't coming.
    await sio.emit(
        "scribe_status", {"session_id": sid, "state": state, **manager.status_extra}, to=socket_id
    )


def _transcription_event_id(payload: dict) -> str:
    if payload.get("partial") is True:
        return ""
    return str(payload.get("start_time", ""))


def _format_sse(payload: dict, *, event: str = "transcription_update") -> str:
    # Only transcription updates carry an id: Last-Event-ID replay resumes them,
    # and another event's start_time must not move the client's resume point.
    event_id = _transcription_event_id(payload) if event == "transcription_update" else ""
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    lines = [f"event: {event}", f"data: {data}"]
    if event_id:
        lines.insert(0, f"id: {event_id}")
    return "\n".join(lines) + "\n\n"


async def _publish_transcription_update(sid: str, payload: dict) -> None:
    try:
        await redis_client.publish(
            _transcription_room_channel(sid),
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
    except Exception as e:
        log_exception(logger, e, f"Redis publish error for {_hash_token(sid)}")


async def _publish_segment_updated(sid: str, segment: dict) -> None:
    """Broadcast one authoritative committed-segment replacement."""
    await sio.emit(
        "segment_updated",
        {"session_id": sid, "segment": segment},
        room=sid,
    )
    await _publish_transcription_update(
        sid,
        {"__sse_event": "segment_updated", "segment": segment},
    )


async def _publish_segment_deleted(sid: str, start_time: float) -> None:
    """Tell panels and viewers to drop one committed segment."""
    await sio.emit(
        "segment_deleted",
        {"session_id": sid, "start_time": start_time},
        room=sid,
    )
    await _publish_transcription_update(
        sid,
        {"__sse_event": "segment_deleted", "start_time": start_time},
    )


@asynccontextmanager
async def _broadcast_segment_editing(sid: str, start_time: float):
    """Bracket a locked segment mutation with segment_editing true/false events."""
    await sio.emit(
        "segment_editing",
        {"session_id": sid, "start_time": start_time, "editing": True},
        room=sid,
    )
    try:
        yield
    finally:
        try:
            await sio.emit(
                "segment_editing",
                {"session_id": sid, "start_time": start_time, "editing": False},
                room=sid,
            )
        except Exception as e:
            log_exception(logger, e, f"Failed to broadcast segment_editing(false) for {_hash_token(sid)}")


def _parse_cached_segment(raw, sid: str, label: str) -> dict | None:
    """Decode one cached segment, dropping a malformed entry instead of failing the read."""
    try:
        segment = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Skipping malformed %s segment sid_hash=%s", label, _hash_token(sid))
        return None
    return segment if isinstance(segment, dict) else None


async def _get_recent_committed_segments(sid: str, limit: int = 50) -> list[dict]:
    """Load the newest committed segments in ascending start-time order."""
    zset_key = f"transcription:{sid}:list"
    try:
        pipe = redis_client.pipeline()
        pipe.zrange(zset_key, -limit, -1)
        # Refresh the TTL like every other reader of this key, so a session that
        # only sees reconnects (no new commits) can't expire out of the cache and
        # push each of those reconnects onto the Mongo fallback.
        pipe.expire(zset_key, TRANSCRIPTION_TTL)
        raw_segments, *_ = await pipe.execute()
        if raw_segments:
            segments = []
            for raw in raw_segments:
                segment = _parse_cached_segment(raw, sid, "snapshot")
                if segment is not None:
                    segments.append(segment)
            return segments
    except Exception as e:
        log_exception(logger, e, f"Redis segment snapshot failed for {_hash_token(sid)}")

    return await _query_committed_segments(sid, limit)

async def _emit_joined_session(socket_id: str, session_id: str, viewer_count: int) -> None:
    """Confirm a room join and backfill recent commits in ascending time order."""
    payload = {
        'session_id': session_id,
        'authorized': True,
        'viewer_count': viewer_count,
        'committed_segments': await _get_recent_committed_segments(session_id),
    }
    await sio.emit('joined_session', payload, to=socket_id)


async def _publish_display_dictionary_update(sid: str, language_maps: dict) -> None:
    """Push dictionary changes through the viewer's existing Redis/SSE channel.

    Rides the transcription channel; the `__sse_event` key tells the stream loop
    to forward it under a different SSE event name instead of as a segment.
    """
    await _publish_transcription_update(
        sid,
        {"__sse_event": "display_dictionary_update", "language_maps": language_maps},
    )


def _viewers_cleared_key(sid: str) -> str:
    return f"viewers_cleared_at:{sid}"


async def _get_viewers_cleared_at(sid: str) -> float:
    """Unix timestamp before which segments are hidden from viewers (0.0 when unset)."""
    key = _viewers_cleared_key(sid)
    try:
        cached = await redis_client.get(key)
        if cached is not None:
            return float(cached)
    except Exception as e:
        log_exception(logger, e, f"Redis read viewers_cleared_at error for {_hash_token(sid)}")

    cleared_at = 0.0
    try:
        room = await rooms_collection.find_one({"sid": sid}, {"viewers_cleared_at": 1})
        raw = (room or {}).get("viewers_cleared_at")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            cleared_at = float(raw)
        elif isinstance(raw, datetime):
            cleared_at = raw.timestamp()
        await redis_client.set(key, str(cleared_at), ex=86400)
    except Exception as e:
        log_exception(logger, e, f"Read viewers_cleared_at error for {_hash_token(sid)}")
    return cleared_at


async def _record_viewers_clear(sid: str) -> None:
    """Persist viewers_cleared_at past the newest committed segment and drop any cached partial."""
    latest_start: float | None = None
    zset_key = f"transcription:{sid}:list"
    try:
        top = await redis_client.zrevrange(zset_key, 0, 0, withscores=True)
        if top:
            latest_start = float(top[0][1])
    except Exception as e:
        log_exception(logger, e, f"Redis read newest commit failed for {_hash_token(sid)}")

    if latest_start is None:
        doc = await transcription_segments_collection.find_one(
            {"sid": sid, "partial": {"$ne": True}},
            {"start_time": 1},
            sort=[("start_time", -1)],
        )
        if doc and isinstance(doc.get("start_time"), (int, float)) and not isinstance(doc.get("start_time"), bool):
            latest_start = float(doc["start_time"])

    if latest_start is not None:
        cleared_at = latest_start + 0.001
        await rooms_collection.update_one(
            {"sid": sid},
            {"$max": {"viewers_cleared_at": cleared_at}},
        )
        await redis_client.set(_viewers_cleared_key(sid), str(cleared_at), ex=86400)

    async with _get_or_create_lock(_partial_rmw_locks, sid):
        await redis_client.delete(f"transcription:{sid}:partial")


async def _get_audience_snapshot(sid: str, limit: int = 50) -> tuple[list[dict], dict | None]:
    """Return committed segments (ascending) and cached partial visible to viewers."""
    data, cleared_at = await asyncio.gather(
        get_cached_transcription(sid, num_committed=limit),
        _get_viewers_cleared_at(sid),
    )
    segments = [
        seg for seg in (data.get("transcriptions") or [])
        if (seg.get("start_time") or 0) >= cleared_at
    ][-limit:]
    partial = data.get("partial")
    if not isinstance(partial, dict) or (partial.get("start_time") or 0) < cleared_at:
        partial = None
    return segments, partial


async def _publish_viewer_clear(sid: str) -> None:
    """Tell currently connected viewers to clear local display text."""
    await _publish_transcription_update(sid, {"__sse_event": "viewer_clear"})


async def _iter_replay_transcription_events(sid: str, last_event_id: float) -> AsyncIterator[dict]:
    zset_key = f"transcription:{sid}:list"
    cleared_at = await _get_viewers_cleared_at(sid)
    try:
        raw_segments = await redis_client.zrangebyscore(zset_key, f"({last_event_id}", "+inf")
    except Exception as e:
        log_exception(logger, e, f"Redis replay error for {_hash_token(sid)}")
        return

    for raw in raw_segments:
        try:
            seg = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("Skipping malformed replay segment sid_hash=%s", _hash_token(sid))
            continue
        if isinstance(seg, dict) and (seg.get("start_time") or 0) >= cleared_at:
            yield seg


async def _session_sse_stream(
    request: Request,
    sid: str,
    last_event_id: float | None,
    send_display_dictionary: bool = False,
    send_segment_snapshot: bool = False,
) -> AsyncIterator[str]:
    channel = _transcription_room_channel(sid)
    pubsub = redis_client.pubsub()
    max_sent_id = last_event_id
    viewer_id = f"sse:{uuid.uuid4()}"
    last_emitted_count = -1
    try:
        await pubsub.subscribe(channel)
        count = await _viewer_presence_op(sid, add=viewer_id, label="viewer presence join")
        if count != last_emitted_count:
            await _emit_viewer_count(sid, count)
            last_emitted_count = count
        last_presence_refresh = time.monotonic()
        yield f"retry: {SSE_RETRY_MS}\n\n"

        # A dictionary update may have happened while this viewer was offline, so
        # a reconnecting viewer asks for the current value here. The initial page
        # render already carries it (and /yt never uses it), so those connections
        # skip the read instead of bringing back per-device HTTP polling.
        if send_display_dictionary:
            from .translation_service import get_language_maps
            yield _format_sse(
                {"language_maps": await get_language_maps(redis_client, sid)},
                event="display_dictionary_update",
            )

        if send_segment_snapshot:
            snapshot_segments, snapshot_partial = await _get_audience_snapshot(sid)
            yield _format_sse(
                {"segments": snapshot_segments, "partial": snapshot_partial},
                event="segment_snapshot",
            )

        if last_event_id is not None:
            async for payload in _iter_replay_transcription_events(sid, last_event_id):
                if await request.is_disconnected():
                    return
                event_id_raw = payload.get("start_time")
                if isinstance(event_id_raw, (int, float)) and not isinstance(event_id_raw, bool):
                    max_sent_id = max(max_sent_id or event_id_raw, float(event_id_raw))
                yield _format_sse(payload)

        # Time of the last bytes written, for the heartbeat below. Every yield before the
        # loop happens just now, so the loop starts from here.
        last_output = time.monotonic()
        while True:
            if await request.is_disconnected():
                return
            now = time.monotonic()
            if now - last_presence_refresh >= VIEWER_PRESENCE_REFRESH:
                count = await _viewer_presence_op(sid, add=viewer_id, label="viewer presence refresh")
                if count != last_emitted_count:
                    await _emit_viewer_count(sid, count)
                    last_emitted_count = count
                last_presence_refresh = now
            # Counted from the last output, not from an idle read: pubsub messages this
            # loop skips (malformed, already sent) would otherwise starve the heartbeat.
            # A named event, not a comment: EventSource hides comments, and the viewer's
            # liveness watchdog has to see traffic to keep the stream.
            if now - last_output >= SSE_HEARTBEAT_SECONDS:
                last_output = now
                yield "event: heartbeat\ndata: {}\n\n"

            message = await pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=max(0.0, SSE_HEARTBEAT_SECONDS - (now - last_output)),
            )
            if message is None:
                continue

            try:
                payload = json.loads(message["data"])
            except (TypeError, ValueError):
                logger.warning("Skipping malformed pubsub event sid_hash=%s", _hash_token(sid))
                continue

            sse_event = payload.get("__sse_event")
            if sse_event == "display_dictionary_update":
                chunk = _format_sse(
                    {"language_maps": payload.get("language_maps") or {}},
                    event="display_dictionary_update",
                )
            elif sse_event == "segment_updated":
                chunk = _format_sse({"segment": payload.get("segment") or {}}, event="segment_updated")
            elif sse_event == "segment_deleted":
                chunk = _format_sse({"start_time": payload.get("start_time")}, event="segment_deleted")
            elif sse_event == "viewer_clear":
                chunk = _format_sse({}, event="viewer_clear")
            else:
                event_id_raw = payload.get("start_time")
                if (
                    payload.get("partial") is not True
                    and isinstance(event_id_raw, (int, float))
                    and not isinstance(event_id_raw, bool)
                ):
                    event_id = float(event_id_raw)
                    if max_sent_id is not None and event_id <= max_sent_id:
                        continue
                    max_sent_id = event_id
                chunk = _format_sse(payload)

            last_output = time.monotonic()
            yield chunk
    finally:
        # StreamingResponse cancels this generator inside an AnyIO cancel scope.
        # Without a shield, the first cleanup await is cancelled too, leaking one
        # subscribed Redis connection for every disconnected EventSource.
        with anyio.move_on_after(SSE_CLEANUP_TIMEOUT_SECONDS, shield=True):
            try:
                # Closing the connection unsubscribes it server-side; a separate
                # UNSUBSCRIBE round trip only gives cancellation another leak window.
                await pubsub.aclose()
            except Exception as e:
                log_exception(logger, e, f"Redis pubsub close error for {_hash_token(sid)}")

            count = await _viewer_presence_op(sid, remove=viewer_id, label="viewer presence leave")
            if count != last_emitted_count:
                await _emit_viewer_count(sid, count)

def validate_query_param(value: str, param_name: str = "parameter") -> tuple[bool, str]:
    """Validate user input to prevent NoSQL injection. Returns (is_valid, error_message)."""
    if not isinstance(value, str):
        return False, f"Invalid {param_name}: must be a string"
    if not value.strip():
        return False, f"Invalid {param_name}: cannot be empty"

    # Strict validation for session IDs
    if "session" in param_name.lower() or param_name.lower() == "sid":
        if len(value) < 4 or len(value) > 64:
            return False, f"Invalid {param_name}: must be between 4 and 64 characters"
        if not re.match(r'^[a-zA-Z0-9_-]+$', value):
            return False, f"Invalid {param_name}: must contain only alphanumeric characters, hyphens, and underscores"
    else:
        if '$' in value or '.' in value:
            return False, f"Invalid {param_name}: contains prohibited characters"

    return True, ""

def sanitize_query_param(value: str, param_name: str = "parameter") -> str:
    """Validate user input; raise HTTPException on failure. Returns value if valid."""
    is_valid, error_msg = validate_query_param(value, param_name)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)
    return value


def _mask_email(email: str | None) -> str:
    """Mask email for logs so no full address is emitted."""
    if not email:
        return "unknown"
    parts = email.split("@", 1)
    if len(parts) != 2:
        return "***"
    local, domain = parts
    if len(local) <= 2:
        masked_local = f"{local[:1]}***"
    else:
        masked_local = f"{local[:2]}***{local[-1:]}"
    return f"{masked_local}@{domain}"


def _hash_token(value: str | None) -> str:
    """Stable short hash for IDs/tokens in logs."""
    if not value:
        return "none"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]

async def _identifier(request: Request) -> str:
    """Rate-limit key scoped by authenticated account (session uid or API key hash)
    or client network, plus endpoint name — never per anonymous cookie or room sid."""
    func_name = request.scope["route"].endpoint.__name__
    email = _get_session_email(request)
    uid = request.session.get("user_uid")
    if email and isinstance(uid, str) and uid:
        return f"user:{uid}:{func_name}"
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if looks_like_api_key(token):
            key_fp = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
            return f"apikey:{key_fp}:{func_name}"
    return f"net:{_request_network(request)}:{func_name}"


def _strict_rate_limiter(times: int, seconds: int, identifier=_identifier):
    """Fail-closed RateLimiter for expensive AI routes: returns 503 if Redis errors."""
    inner = RateLimiter(times=times, seconds=seconds, identifier=identifier)

    async def _dependency(request: Request, response: Response):
        try:
            return await inner(request, response)
        except HTTPException:
            raise
        except Exception as e:
            log_exception(logger, e, "Strict rate limiter unavailable; failing closed")
            raise HTTPException(
                status_code=503,
                detail="Rate limiter temporarily unavailable — please try again shortly",
            )

    return _dependency


def _require_same_origin(request: Request) -> None:
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    expected_host = (request.headers.get("host") or request.url.netloc).strip().lower()
    for hdr in ("origin", "referer"):
        raw = (request.headers.get(hdr) or "").strip()
        if not raw:
            continue
        if raw == "null":
            if hdr == "origin":
                raise HTTPException(status_code=403, detail="Cross-origin request rejected")
            continue
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in ("http", "https") or parsed.netloc.lower() != expected_host:
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        return


async def _otp_email_identifier(request: Request) -> str:
    """Rate-limit OTP endpoints by submitted email so an attacker cannot
    multiply their quota by opening many connections / rotating cookies."""
    email = await _otp_body_email(request)
    func_name = request.scope["route"].endpoint.__name__
    if email:
        return f"otp:{email}:{func_name}"
    return await _identifier(request)


async def _otp_body_email(request: Request) -> str:
    """The submitted email, lowercased, or "" when missing or malformed."""
    try:
        body = await request.json()
        email = (body.get("email") or "").strip().lower()
    except Exception:
        return ""
    return email if validate_email_format(email) else ""


def _request_network(request: Request) -> str:
    return client_network(request.client.host if request.client else None)


def _otp_cookie_challenge(request: Request) -> str:
    value = request.cookies.get(OTP_CHALLENGE_COOKIE)
    return value if valid_otp_challenge(value) else ""


async def _otp_network_identifier(request: Request) -> str:
    """Rate-limit OTP endpoints per client network (IPv4 address / IPv6 /64)."""
    func_name = request.scope["route"].endpoint.__name__
    return f"otp-net:{_request_network(request)}:{func_name}"


async def _otp_email_network_identifier(request: Request) -> str:
    """Rate-limit OTP sends per (email, network) so one client cannot spend the
    whole per-email budget of an address it targets."""
    email = await _otp_body_email(request)
    func_name = request.scope["route"].endpoint.__name__
    network = _request_network(request)
    if email:
        return f"otp:{email}:{network}:{func_name}"
    return f"otp-net:{network}:{func_name}"


def _user_has_realtime(user_doc: dict | None, email: str) -> bool:
    """The realtime tier rule: a site admin always qualifies, otherwise the
    user's stored `realtime_enabled` flag decides. Single source of truth for
    both the socket path (is_realtime_authorized) and the HTTP path (Identity)."""
    return _is_admin_email(email) or bool(user_doc and user_doc.get("realtime_enabled"))


async def is_realtime_authorized(session: dict, session_id: str | None = None) -> bool:
    """Check if the socket is authorized to use server-side realtime features.

    Returns True if the user logged in via email and has realtime_enabled=True.

    When the socket session has lost its email (e.g. after a reconnect that
    failed to re-verify), falls back to looking up the room's admin_email
    from MongoDB so the authoritative realtime_enabled flag is always read
    from the users collection.
    """
    email = session.get('email')

    # Fallback: derive email from the room document when the socket session
    # lost it (reconnect, worker migration, Redis TTL expiry, etc.).
    if not email and session_id:
        room = await rooms_collection.find_one({"sid": session_id}, {"admin_email": 1})
        if room:
            email = room.get("admin_email")

    if not email:
        return False

    # Admins qualify without a lookup; skip the DB round-trip for them.
    if _is_admin_email(email):
        return True
    user_doc = await users_collection.find_one({"email": email})
    return _user_has_realtime(user_doc, email)


# ---------------------------------------------------------------------------
# Identity resolution (cookie session OR API key) and permission tiers
# ---------------------------------------------------------------------------
# Every authorization decision resolves to an Identity — a user record plus the
# live-computed tier flags — regardless of whether the caller authenticated via
# the browser cookie session or an `Authorization: Bearer otl_...` API key.
# Permissions are never encoded in the credential; they are read from the user
# record here so revoking realtime/admin takes effect on the next request.

class Identity:
    __slots__ = ("email", "user_uid", "is_admin", "realtime_enabled", "api_key_prefix", "source")

    def __init__(self, user: dict, source: str):
        self.email: str = (user.get("email") or "").lower()
        self.user_uid: str | None = user.get("user_uid")
        self.is_admin: bool = _is_admin_email(self.email)
        self.realtime_enabled: bool = _user_has_realtime(user, self.email)
        self.api_key_prefix: str | None = user.get("api_key_prefix")
        self.source: str = source  # "cookie" | "api_key"

    @property
    def can_admin(self) -> bool:
        """Admin *management* authority (create users, rotate others, settings).

        Withheld from key-authenticated callers: a key stored on a broadcast
        machine must not reach management endpoints even when its owning account
        is a site admin. Realtime and room ownership still flow from `is_admin`
        regardless of source, so an admin's key keeps pushing subtitles/audio.
        """
        return self.is_admin and self.source == "cookie"

    def permissions(self) -> list[str]:
        """Ordered capability slugs for display and for API consumers."""
        perms = ["subtitle:push", "room:list"]
        if self.realtime_enabled:
            perms = ["room:create", "room:manage", "audio:push"] + perms
        if self.can_admin:
            perms = ["admin:users", "admin:accounts", "admin:settings"] + perms
        return perms


async def _user_from_api_key(api_key: str | None) -> dict | None:
    if not looks_like_api_key(api_key):
        return None
    return await users_collection.find_one({"api_key_hash": hash_api_key(api_key)})


# users.last_active_at is advanced at most once per window per account: the
# in-process cache skips the DB on hot paths (heartbeats, API pushes), and the
# filtered update keeps multiple workers from rewriting the same window.
_LAST_ACTIVE_RESOLUTION = timedelta(minutes=5)
_last_active_touched: TTLCache = TTLCache(
    maxsize=10_000, ttl=_LAST_ACTIVE_RESOLUTION.total_seconds()
)


async def _touch_last_active(email: str | None) -> None:
    """Record that the account did something authenticated just now."""
    if not email:
        return
    email_lc = email.lower()
    if email_lc in _last_active_touched:
        return
    _last_active_touched[email_lc] = True
    now = datetime.now(timezone.utc)
    try:
        await users_collection.update_one(
            {"email": email_lc, "$or": [
                {"last_active_at": None},
                {"last_active_at": {"$lt": now - _LAST_ACTIVE_RESOLUTION}},
            ]},
            {"$set": {"last_active_at": now}},
        )
    except Exception as e:
        # Activity bookkeeping must never fail the request it rides on.
        _last_active_touched.pop(email_lc, None)
        log_exception(logger, e, "Failed to record last_active_at")


async def _touch_socket_actor(session: dict) -> None:
    """Record activity for the caller behind a verified socket. Only API-key
    sockets carry the caller's own email; secret_key panel sockets carry the
    room owner's, even when a co-owner drives the panel, so their activity is
    recorded by the cookie-authenticated /heartbeat instead."""
    if session.get('auth_via') == 'api_key':
        await _touch_last_active(session.get('email'))


async def get_identity(request: Request) -> Identity | None:
    """Resolve the caller to an Identity, preferring the cookie session and
    falling back to a Bearer API key. Returns None when unauthenticated."""
    email = request.session.get("email")
    user_uid = request.session.get("user_uid")
    if email and user_uid:
        user = await users_collection.find_one({"email": email.lower()})
        if user:
            ident = Identity(user, "cookie")
            await _touch_last_active(ident.email)
            return ident
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        user = await _user_from_api_key(auth_header[7:].strip())
        if user:
            ident = Identity(user, "api_key")
            await _touch_last_active(ident.email)
            return ident
    return None


async def require_identity(request: Request) -> Identity:
    ident = await get_identity(request)
    if not ident:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return ident


async def require_realtime(request: Request) -> Identity:
    ident = await require_identity(request)
    if not ident.realtime_enabled:
        raise HTTPException(status_code=403, detail="Realtime access required")
    return ident


async def require_admin(request: Request) -> Identity:
    ident = await require_identity(request)
    if not ident.can_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return ident


async def _owns_room(email: str | None, room: dict) -> bool:
    """True if the email is the room's primary owner, a co-owner, or a site admin."""
    if not email:
        return False
    email_lc = email.lower()
    if _is_admin_email(email_lc):
        return True
    owner = await _get_room_owner_email(room)
    if owner and owner.lower() == email_lc:
        return True
    return email_lc in _get_room_co_owner_emails(room)


async def verify_socket_auth(socket_id: str, session_id: str, secret_key: str) -> bool:
    """Verify WebSocket authentication against database. Returns True if valid."""
    if not session_id or not secret_key:
        return False
    is_valid, _ = validate_query_param(session_id, "session_id")
    if not is_valid:
        return False
    is_valid, _ = validate_query_param(secret_key, "secret_key")
    if not is_valid:
        return False
    room = await rooms_collection.find_one({"sid": session_id, "secret_key": secret_key})
    return room is not None


async def _authorize_api_key_socket(socket_id, session, api_key, session_id) -> bool:
    """Verify an API-key socket owns `session_id`, upgrading the socket session
    on success. Re-resolved against the DB so a revoked key stops working on the
    next event. Mirrors verify_socket_auth's role for the secret_key path."""
    api_key = api_key or session.get('api_key')
    if not api_key or not session_id:
        return False
    is_valid, _ = validate_query_param(session_id, "session_id")
    if not is_valid:
        return False
    # Independent reads (user by key, room by sid) — resolve them concurrently.
    user, room = await asyncio.gather(
        _user_from_api_key(api_key),
        rooms_collection.find_one({"sid": session_id}),
    )
    if not user:
        return False
    if not room or not await _owns_room(user.get("email"), room):
        return False
    await _touch_last_active(user.get("email"))
    session['verified'] = True
    session['session_id'] = session_id
    session['email'] = user.get("email")
    session['api_key'] = api_key
    session['auth_via'] = 'api_key'
    # realtime_authorized is derived per-event from is_realtime_authorized(email);
    # clear any stale flag so a downgraded user is re-checked.
    session.pop('realtime_authorized', None)
    await sio.save_session(socket_id, session)
    return True


async def _check_socket_already_verified(socket_id, session, *, silent: bool = False) -> bool:
    """Guard for socket events that require a previously verified session.

    Returns True if session['verified'] is already set (in-memory, no DB hit).
    When not verified, emits an 'Unauthorized' error unless silent=True.
    """
    if session.get('verified'):
        return True
    if not silent:
        await _emit_unauthorized(socket_id)
    return False


async def _verify_socket_credentials(socket_id, session, secret_key, session_id, api_key=None) -> bool:
    """Verify an unverified socket against the DB, upgrading the session on success.

    Re-checks verified sockets against the current room secret so rotating the
    room key immediately revokes stale co-owner sockets for sync events.
    Used by handlers that can receive `secret_key`/`api_key` in the event
    payload. `sync` calls it only for the session the socket has joined.
    """
    # API-key sockets carry no room secret; authorize by key + room ownership.
    # (_authorize_api_key_socket does the `session['api_key']` fallback itself.)
    if api_key or session.get('auth_via') == 'api_key':
        # Verified at the connect handshake for this same room — trust the session
        # and skip the DB round-trip. The key no longer rides on every event, so
        # revocation now takes effect on reconnect (same trade-off audio_buffer_append
        # already makes by caching realtime_authorized).
        if session.get('verified') and session.get('session_id') == session_id:
            return True
        if await _authorize_api_key_socket(socket_id, session, api_key, session_id):
            return True
        session['verified'] = False
        await sio.save_session(socket_id, session)
        await _emit_unauthorized(socket_id)
        return False
    if session.get('verified'):
        cached_secret = session.get('secret_key') or secret_key
        if cached_secret and session_id and await verify_socket_auth(socket_id, session_id, cached_secret):
            return True
        if secret_key and secret_key != cached_secret and session_id and await verify_socket_auth(socket_id, session_id, secret_key):
            session['secret_key'] = secret_key
            await sio.save_session(socket_id, session)
            return True
        session['verified'] = False
        await sio.save_session(socket_id, session)
        await _emit_unauthorized(socket_id)
        return False
    if not secret_key:
        await _emit_unauthorized(socket_id)
        return False
    if not session_id:
        await _emit_unauthorized(socket_id, 'Unauthorized: not in a session room')
        return False
    if not await verify_socket_auth(socket_id, session_id, secret_key):
        await _emit_unauthorized(socket_id)
        return False
    session['verified'] = True
    session['secret_key'] = secret_key
    await sio.save_session(socket_id, session)
    return True



async def _verify_session_lock_holder(request: Request, sid: str):
    """Verify the request holds the room's active lock (secret_key). Used by
    /heartbeat and segment retranslation, where mere ownership is not enough —
    both belong to the browser currently driving the panel. Returns the room doc."""
    user_secret_key = request.session.get("secret_key")
    if not user_secret_key:
        raise HTTPException(status_code=401, detail="Unauthorized")
    room = await rooms_collection.find_one({"sid": sid})
    if not room:
        raise HTTPException(status_code=404, detail="Session not found")
    if room.get("secret_key") != user_secret_key:
        raise HTTPException(status_code=403, detail="Forbidden")
    return room


# ---------------------------------------------------------------------------
# Email login routes
# ---------------------------------------------------------------------------

def _get_session_email(request: Request) -> str | None:
    return request.session.get("email")


def _is_admin_email(email: str) -> bool:
    return email.lower() in [e.lower() for e in EMAIL_SETTINGS.get("ADMIN_EMAILS", [])]


def _require_admin_email(request: Request):
    email = _get_session_email(request)
    if not email:
        raise HTTPException(status_code=401, detail="Not logged in")
    if not _is_admin_email(email):
        raise HTTPException(status_code=403, detail="Admin access required")
    return email


def _require_logged_in(request: Request) -> tuple[str | None, str | None]:
    """Require the user to be logged in. Returns (email, user_uid)."""
    email = _get_session_email(request)
    user_uid = request.session.get("user_uid")
    if not email or not user_uid:
        return None, None
    return email, user_uid


async def _get_room_owner_email(room: dict) -> str | None:
    """Resolve the owner email from a room document, handling backward-compat admin_uid fallback."""
    email = room.get("admin_email")
    if not email and room.get("admin_uid"):
        doc = await users_collection.find_one({"user_uid": room["admin_uid"]})
        email = doc.get("email") if doc else None
    return email


async def _may_open_panel(request: Request, room: dict, owner_email: str | None) -> bool:
    """The panel is for the room's owners (primary, co-owner, site admin) and, while
    it has no owner (`owner_email`, from _get_room_owner_email), for any signed-in
    user, who claims it by opening it. Anyone else followed a shared panel link and
    gets the audience view instead."""
    if owner_email:
        ident = await get_identity(request)
        return bool(ident) and await _owns_room(ident.email, room)
    return bool(_get_session_email(request))


def _get_room_co_owner_emails(room: dict) -> list[str]:
    """Return the lowercased co-owner email list for a room (empty if unset)."""
    raw = room.get("co_owner_emails") or []
    return [e.lower() for e in raw if isinstance(e, str) and e]


async def _require_room_owner(request: Request, room: dict) -> None:
    """Allow the owner, a co-owner, or a site admin authenticated by cookie or API key."""
    owner_email = await _get_room_owner_email(room)
    if not owner_email:
        return
    ident = await get_identity(request)
    if not ident or not await _owns_room(ident.email, room):
        raise HTTPException(status_code=403, detail="This session is owned by another user.")


def _safe_next_path(value: str | None) -> str | None:
    """The post-login return target, only when it is a same-origin path.

    Browsers read `//host`, `/\\host` and paths with stripped control characters
    (`/\\t/host`) as another origin, so all of those are refused."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return None
    if "\\" in value or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return None
    return value


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    next_path = _safe_next_path(request.query_params.get("next"))
    email = _get_session_email(request)
    if email:
        target = next_path or ("/dashboard" if _is_admin_email(email) else "/user-dashboard")
        return RedirectResponse(url=target, status_code=302)
    return templates.TemplateResponse("login.html", {"request": request, "next_path": next_path})


def _require_admin_page(request: Request) -> RedirectResponse | None:
    """Redirect signed-out /dashboard visitors to /login and non-admins to /user-dashboard."""
    email = _get_session_email(request)
    if not email:
        return RedirectResponse(url=f"/login?next={quote(request.url.path)}", status_code=302)
    if not _is_admin_email(email):
        return RedirectResponse(url="/user-dashboard", status_code=302)
    return None


@app.post("/logout", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def logout(request: Request):
    _require_same_origin(request)
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)


# ---------------------------------------------------------------------------
# Usage reporting
# ---------------------------------------------------------------------------
# A room document carries absolute audio counters, which cannot answer "how
# much did this account use last Tuesday". The heartbeat therefore folds each
# delta into usage_daily — one document per (owner email, UTC day, room) — and
# every report below is a rollup of those documents. Days are UTC so a report
# lines up with the UTC timestamps the dashboards already render.
_USAGE_MAX_DAYS = 365
_USAGE_MAX_MONTHS = 36
_USAGE_ROOM_ROWS = 50


def _usage_day(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _usage_day_keys(end: datetime, days: int) -> list[str]:
    return [_usage_day(end - timedelta(days=offset)) for offset in reversed(range(days))]


def _usage_month_keys(end: datetime, months: int) -> list[str]:
    keys, year, month = [], end.year, end.month
    for _ in range(months):
        keys.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(keys))


def _clamp_usage_window(days: int, months: int) -> tuple[int, int]:
    return max(1, min(days, _USAGE_MAX_DAYS)), max(1, min(months, _USAGE_MAX_MONTHS))


def _format_audio_duration(secs: float) -> str:
    """Humanize a duration for the report tables ("3h 07m", "12m", "45s")."""
    total = int(round(secs or 0))
    if total < 60:
        return f"{total}s"
    hours, minutes = divmod(total // 60, 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


async def _record_room_usage(room: dict, delta: dict, now: datetime) -> bool:
    """Add one heartbeat's audio delta to the room owner's daily rollup.

    Attributed to the primary owner even when a co-owner holds the lock, so the
    account that owns the room also owns its usage report — the same rule the
    admin dashboard's per-owner totals already use.

    Returns True when the increment is durable. A False return means the caller
    must un-reserve the delta, otherwise the audio is billed to nobody: the room
    keeps the absolute counters, so no later heartbeat would see it again.
    """
    email = (await _get_room_owner_email(room) or "").lower()
    sid = room.get("sid")
    if not email or not sid:
        # An unowned room has nobody to bill. Reporting success is deliberate:
        # retrying cannot find an owner for audio that already happened.
        return True
    try:
        await usage_daily_collection.update_one(
            {"email": email, "day": _usage_day(now), "sid": sid},
            {
                "$inc": {
                    "audio_bytes": delta["audio_bytes"],
                    "audio_chunks": delta["audio_chunks"],
                },
                "$set": {"updated_at": now},
            },
            upsert=True,
        )
        return True
    except Exception as exc:
        # Usage accounting must never break the lock refresh the panel needs.
        log_exception(logger, exc, f"usage rollup failed for sid={sid}")
        return False


async def _persist_final_usage(
    room: dict, manager: ScribeSessionManager, *, write_absolutes: bool = True,
) -> None:
    """Bill a closing manager's pending delta to the room owner and, unless a
    replacement owns them now, store its absolute counters on the room."""
    now = datetime.now(timezone.utc)
    delta = manager.flush_usage_delta()
    if delta:
        await _record_room_usage(room, delta, now)
    if write_absolutes and manager.audio_bytes_total > 0:
        await rooms_collection.update_one(
            {"sid": room["sid"]}, {"$set": {**manager.get_usage_stats(), "updated_at": now}}
        )


async def _release_session_usage(sid: str, room: dict) -> None:
    """Close out a session's audio accounting before its ownership changes.

    Bills the pending delta to the outgoing owner and drops the manager, so a
    new claimant cannot inherit a watermark whose unflushed bytes belong to
    somebody else. Without this, releasing a session and having another account
    claim it within the manager cache TTL bills the previous owner's audio to
    the new one.
    """
    async with _get_or_create_lock(_usage_flush_locks, sid):
        manager = active_scribe_managers.pop(sid, None)
        if manager is None:
            return
        await _persist_final_usage(room, manager)
        manager.mark_superseded()
        asyncio.create_task(manager.stop())


async def _finalize_scribe_on_mic_off(sid: str, manager: ScribeSessionManager) -> None:
    """Let the provider answer speech already sent, then bill what the session used."""
    try:
        # The room reports "stopped" itself: the manager was marked superseded so a
        # quick mic_on is not painted "stopped" by this outgoing session.
        await _emit_scribe_status(sid, {"state": "stopped"})
        await manager.finalize()
        room = await rooms_collection.find_one({"sid": sid})
        if not room:
            return
        async with _get_or_create_lock(_usage_flush_locks, sid):
            # A replacement manager restored the room's absolutes and owns them now;
            # only the rollup delta is still this manager's to bill.
            await _persist_final_usage(
                room, manager, write_absolutes=active_scribe_managers.get(sid) is None
            )
    except Exception as e:
        log_exception(logger, e, "mic_off finalize failed")


def _usage_secs(audio_bytes: float) -> float:
    return round(audio_bytes / AUDIO_BYTES_PER_SEC, 1)


async def _usage_report(email_lc: str, days: int, months: int) -> dict:
    """Daily and monthly audio totals for one account, plus a per-room split.

    One scan over the account's documents covering the wider of the two windows;
    folding in Python keeps it to a single round trip and lets the daily series,
    the monthly series, and the room breakdown share it. Stored bytes are summed
    as integers and converted to seconds once per bucket, so no rounding error
    accumulates across the increments a day is built from.
    """
    now = datetime.now(timezone.utc)
    day_keys = _usage_day_keys(now, days)
    month_keys = _usage_month_keys(now, months)
    start_day = min(day_keys[0], f"{month_keys[0]}-01")

    daily = {d: 0 for d in day_keys}
    monthly = {m: 0 for m in month_keys}
    day_sids: dict[str, set[str]] = collections.defaultdict(set)
    month_sids: dict[str, set[str]] = collections.defaultdict(set)
    room_totals: dict[str, dict] = {}

    async for doc in usage_daily_collection.find(
        {"email": email_lc, "day": {"$gte": start_day}},
        {"_id": 0, "day": 1, "sid": 1, "audio_bytes": 1},
    ):
        day = doc.get("day") or ""
        sid = doc.get("sid") or ""
        audio_bytes = doc.get("audio_bytes") or 0
        if day in daily:
            daily[day] += audio_bytes
            day_sids[day].add(sid)
            room = room_totals.setdefault(sid, {"sid": sid, "audio_bytes": 0, "active_days": 0,
                                                "last_day": day})
            room["audio_bytes"] += audio_bytes
            room["active_days"] += 1
            room["last_day"] = max(room["last_day"], day)
        month = day[:7]
        if month in monthly:
            monthly[month] += audio_bytes
            month_sids[month].add(sid)

    rooms = [{"sid": r["sid"], "audio_secs": _usage_secs(r["audio_bytes"]),
              "active_days": r["active_days"], "last_day": r["last_day"]}
             for r in room_totals.values()]
    rooms.sort(key=lambda r: r["audio_secs"], reverse=True)
    return {
        "email": email_lc,
        "days": days,
        "months": months,
        "daily": [{"day": d, "audio_secs": _usage_secs(daily[d]), "session_count": len(day_sids[d])}
                  for d in day_keys],
        "monthly": [{"month": m, "audio_secs": _usage_secs(monthly[m]),
                     "session_count": len(month_sids[m])} for m in month_keys],
        "totals": {
            "today_secs": _usage_secs(daily[day_keys[-1]]),
            "month_secs": _usage_secs(monthly[month_keys[-1]]),
            "range_secs": _usage_secs(sum(daily.values())),
            "range_sessions": len(room_totals),
        },
        "rooms": rooms[:_USAGE_ROOM_ROWS],
    }


@app.get("/api/usage", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_my_usage(request: Request, days: int = 30, months: int = 12):
    """Your own audio usage, bucketed by UTC day and by month.

    `days` (1–365) and `months` (1–36) size the two series; both end today.
    """
    ident = await require_identity(request)
    days, months = _clamp_usage_window(days, months)
    return await _usage_report(ident.email, days, months)


@app.get("/api/users/{email}/usage", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def admin_user_usage(request: Request, email: str, days: int = 30, months: int = 12):
    """Audio usage for one account (admin only). Same shape as /api/usage."""
    await require_admin(request)
    if not validate_email_format(email):
        raise HTTPException(status_code=400, detail="Invalid email address")
    days, months = _clamp_usage_window(days, months)
    return await _usage_report(email.strip().lower(), days, months)


@app.get("/dashboard", response_class=HTMLResponse, dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def dashboard(request: Request):
    redirect = _require_admin_page(request)
    if redirect is not None:
        return redirect
    users = await users_collection.find({}, {"_id": 0}).to_list(length=1000)

    # Aggregate Scribe usage per owner in one pass (rooms accumulate audio
    # duration via the heartbeat handler), keyed by lowercased admin_email.
    usage_by_email: dict[str, dict] = {}
    async for row in await rooms_collection.aggregate([
        {"$match": {"admin_email": {"$ne": None}}},
        {"$group": {
            "_id": {"$toLower": "$admin_email"},
            "total_audio_secs": {"$sum": {"$ifNull": ["$audio_duration_secs", 0]}},
            "session_count": {"$sum": 1},
        }},
    ]):
        usage_by_email[row["_id"]] = row

    # Convert datetimes to ISO strings for template rendering
    for u in users:
        _isoformat_user_times(u)
        stats = usage_by_email.get((u.get("email") or "").lower(), {})
        secs = round(stats.get("total_audio_secs", 0))
        u["session_count"] = stats.get("session_count", 0)
        u["audio_display"] = f"{secs / 3600:.1f} h" if secs >= 3600 else f"{secs // 60} m"
    from .translators import configured_providers
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "users": users,
        "current_email": _get_session_email(request),
        "providers": configured_providers(),
    })


@app.get("/dashboard/users/{email}", response_class=HTMLResponse, dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def admin_user_report(request: Request, email: str):
    """Per-user report reached from the admin dashboard: usage charts (filled by
    /api/users/{email}/usage) plus the account's all-time room totals."""
    redirect = _require_admin_page(request)
    if redirect is not None:
        return redirect
    if not validate_email_format(email):
        raise HTTPException(status_code=400, detail="Invalid email address")
    email_lc = email.strip().lower()
    user = await users_collection.find_one({"email": email_lc}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    _isoformat_user_times(user)
    rooms = await rooms_collection.find(
        {"admin_email": email_lc},
        {"_id": 0, "sid": 1, "created_at": 1, "admin_last_heartbeat": 1, "audio_duration_secs": 1},
    ).sort("created_at", -1).to_list(length=200)
    total_secs = 0.0
    for room in rooms:
        _isoformat_fields(room, "created_at", "admin_last_heartbeat")
        secs = room.get("audio_duration_secs") or 0
        total_secs += secs
        room["audio_display"] = _format_audio_duration(secs)
    return templates.TemplateResponse("user_report.html", {
        "request": request,
        "user": user,
        "rooms": rooms,
        "total_audio_display": _format_audio_duration(total_secs),
        "usage_endpoint": f"/api/users/{quote(email_lc)}/usage",
        "current_email": _get_session_email(request),
    })


@app.get("/user-dashboard", response_class=HTMLResponse, dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def user_dashboard(request: Request):
    email, user_uid = _require_logged_in(request)
    if not email or not user_uid:
        return RedirectResponse(url="/login", status_code=302)
    email_lc = email.lower()
    rooms = await rooms_collection.find(
        {"$or": [
            {"admin_email": email_lc},
            {"co_owner_emails": email_lc},
        ]},
        {"_id": 0, "sid": 1, "admin_email": 1, "created_at": 1, "admin_last_heartbeat": 1,
         "audio_bytes": 1, "audio_duration_secs": 1}
    ).sort("created_at", -1).to_list(length=200)
    max_audio_secs = max((r.get("audio_duration_secs") or 0 for r in rooms), default=0)
    for r in rooms:
        _isoformat_fields(r, "created_at", "admin_last_heartbeat")
        owner = r.get("admin_email")
        r["is_co_owner"] = bool(owner and owner.lower() != email_lc)
        dur = r.get("audio_duration_secs") or 0
        r["audio_pct"] = min(int(dur / max_audio_secs * 100), 100) if max_audio_secs > 0 else 0
    ident = await get_identity(request)
    is_realtime_enabled = bool(ident and ident.realtime_enabled)
    response = templates.TemplateResponse("user_dashboard.html", {
        "request": request,
        "rooms": rooms,
        "current_email": email,
        "is_realtime_enabled": is_realtime_enabled,
        "permissions": ident.permissions() if ident else [],
        "api_key_prefix": ident.api_key_prefix if ident else None,
        "usage_endpoint": "/api/usage",
    })
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.post("/api/users/{email}/realtime", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def set_user_realtime(request: Request, email: str):
    """Toggle realtime_enabled for a user (admin only)."""
    await require_admin(request)
    if not validate_email_format(email):
        raise HTTPException(status_code=400, detail="Invalid email address")
    body = await request.json()
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="'enabled' must be a boolean")
    from pymongo import ReturnDocument
    result = await users_collection.find_one_and_update(
        {"email": email.lower()},
        {"$set": {"realtime_enabled": enabled}},
        return_document=ReturnDocument.AFTER,
    )
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    return {"email": result["email"], "realtime_enabled": result["realtime_enabled"]}


@app.post("/api/users/{email}/settings", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def set_user_settings(request: Request, email: str):
    """Set per-account overrides (ai_provider, partial_interval, max_languages) for a user (admin only).
    A null/empty value clears the override so the user falls back to config defaults;
    max_languages 0 means unlimited."""
    await require_admin(request)
    if not validate_email_format(email):
        raise HTTPException(status_code=400, detail="Invalid email address")
    from .translators import AVAILABLE_PROVIDERS
    body = await request.json()

    update: dict = {"$set": {}, "$unset": {}}

    if "ai_provider" in body:
        provider = body["ai_provider"]
        if provider in (None, ""):
            update["$unset"]["ai_provider"] = ""
        elif isinstance(provider, str) and provider.lower() in AVAILABLE_PROVIDERS:
            update["$set"]["ai_provider"] = provider.lower()
        else:
            raise HTTPException(status_code=400, detail=f"'ai_provider' must be one of {AVAILABLE_PROVIDERS} or empty")

    if "partial_interval" in body:
        interval = body["partial_interval"]
        if interval in (None, ""):
            update["$unset"]["partial_interval"] = ""
        else:
            try:
                interval = float(interval)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="'partial_interval' must be a number")
            if not (0.1 <= interval <= 10):
                raise HTTPException(status_code=400, detail="'partial_interval' must be between 0.1 and 10")
            update["$set"]["partial_interval"] = interval

    if "max_languages" in body:
        limit = body["max_languages"]
        if limit in (None, ""):
            limit = 0
        if isinstance(limit, str) and limit.strip().isdecimal():
            try:
                limit = int(limit.strip())
            except ValueError:  # beyond Python's int-parsing digit limit
                pass  # left a str, rejected just below
        # Above MAX_TRANSLATED_LANGS a session's translations are rejected by
        # the socket schema anyway, so larger caps are not meaningful.
        if isinstance(limit, bool) or not isinstance(limit, int) or not (0 <= limit <= MAX_TRANSLATED_LANGS):
            raise HTTPException(
                status_code=400,
                detail=f"'max_languages' must be an integer between 0 and {MAX_TRANSLATED_LANGS} (0 = unlimited)",
            )
        if limit:
            update["$set"]["max_languages"] = limit
        else:
            update["$unset"]["max_languages"] = ""

    update = {op: fields for op, fields in update.items() if fields}
    if not update:
        raise HTTPException(status_code=400, detail="No settings provided")

    from pymongo import ReturnDocument
    result = await users_collection.find_one_and_update(
        {"email": email.lower()},
        update,
        return_document=ReturnDocument.AFTER,
    )
    if not result:
        raise HTTPException(status_code=404, detail="User not found")

    # Drop the cached overrides of this user's sessions so the change takes
    # effect without waiting for the 24h Redis TTL.
    from .translation_service import CACHED_OWNER_OVERRIDES
    changed = [f for f in CACHED_OWNER_OVERRIDES if f in body]
    if changed:
        sids = await _owned_room_sids(result["email"], result.get("user_uid"))
        await _invalidate_session_cache(sids, changed)
        # The limit changes the panel's effective languages and hint, so push it
        # to open panels (owner + co-owners) instead of waiting for a reload.
        if "max_languages" in body:
            await asyncio.gather(
                *(_emit_session_settings_update(sid, "language-limit") for sid in sids),
                return_exceptions=True,
            )

    return {
        "email": result["email"],
        "ai_provider": result.get("ai_provider") or "",
        "partial_interval": result.get("partial_interval"),
        "max_languages": result.get("max_languages") or 0,
    }


async def _owned_room_sids(email_lc: str, user_uid: str | None) -> list[str]:
    """Rooms whose primary owner resolves to this user — same rule as
    translation_service._resolve_owner_overrides: admin_email, or admin_uid for
    legacy rooms without an admin_email."""
    query: dict = {"admin_email": email_lc}
    if user_uid:
        query = {"$or": [query, {"admin_email": {"$in": [None, ""]}, "admin_uid": user_uid}]}
    try:
        rooms = await rooms_collection.find(query, {"_id": 0, "sid": 1}).to_list(length=1000)
        return [r["sid"] for r in rooms]
    except Exception as e:
        log_exception(logger, e, "Failed to list owned rooms")
        return []


async def _invalidate_session_cache(sids: list[str], fields: list[str]) -> None:
    """Delete the per-session Redis cache keys ("<field>:<sid>") for these rooms."""
    keys = [f"{field}:{sid}" for sid in sids for field in fields]
    if not keys:
        return
    try:
        await redis_client.delete(*keys)
    except Exception as e:
        log_exception(logger, e, "Failed to invalidate session override cache")


async def _invalidate_owner_override_cache(sid: str) -> None:
    """The room's primary owner changed: its cached overrides belong to the old one."""
    from .translation_service import CACHED_OWNER_OVERRIDES
    await _invalidate_session_cache([sid], list(CACHED_OWNER_OVERRIDES))


# ---------------------------------------------------------------------------
# API key management (one key per user; hash stored, plaintext shown once)
# ---------------------------------------------------------------------------
@app.post("/api/apikey", dependencies=[Depends(RateLimiter(times=20, seconds=60, identifier=_identifier))])
async def create_api_key(request: Request):
    """Generate (or rotate) the caller's API key. Returns the plaintext once —
    it is never retrievable again. Rotating invalidates the previous key."""
    ident = await require_identity(request)
    plaintext, key_hash, prefix = generate_api_key()
    result = await users_collection.find_one_and_update(
        {"email": ident.email},
        {"$set": {
            "api_key_hash": key_hash,
            "api_key_prefix": prefix,
            "api_key_created_at": datetime.now(timezone.utc),
        }},
    )
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    logger.info("api_key_created email=%s", _mask_email(ident.email))
    # Report what the *key* can do (no admin management), not the cookie caller.
    return {"api_key": plaintext, "prefix": prefix, "permissions": Identity(result, "api_key").permissions()}


@app.delete("/api/apikey", dependencies=[Depends(RateLimiter(times=20, seconds=60, identifier=_identifier))])
async def revoke_api_key(request: Request):
    """Revoke the caller's API key, if any."""
    ident = await require_identity(request)
    await users_collection.update_one(
        {"email": ident.email},
        {"$unset": {"api_key_hash": "", "api_key_prefix": "", "api_key_created_at": ""}},
    )
    logger.info("api_key_revoked email=%s", _mask_email(ident.email))
    return {"status": "revoked"}


@app.get("/api/me", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_me(request: Request):
    """Return the caller's identity, permission tiers, and API-key metadata."""
    ident = await require_identity(request)
    return {
        "email": ident.email,
        "is_admin": ident.is_admin,
        "realtime_enabled": ident.realtime_enabled,
        "permissions": ident.permissions(),
        "api_key_prefix": ident.api_key_prefix,
    }


# ---------------------------------------------------------------------------
# Room management via API key / cookie identity
# ---------------------------------------------------------------------------
def _isoformat_fields(doc: dict, *keys: str) -> None:
    """In place, convert the named datetime fields on a Mongo doc to ISO strings."""
    for k in keys:
        if isinstance(doc.get(k), datetime):
            doc[k] = doc[k].isoformat()


def _isoformat_user_times(user: dict) -> None:
    """ISO-format a user doc's timestamps. Accounts idle since before activity
    tracking existed have no last_active_at; their last login is the best bound."""
    user["last_active_at"] = user.get("last_active_at") or user.get("last_login_at")
    _isoformat_fields(user, "created_at", "last_login_at", "last_active_at")


@app.post("/api/rooms", dependencies=[Depends(RateLimiter(times=60, seconds=60, identifier=_identifier))])
async def create_room(request: Request):
    """Create a room owned by the caller (realtime access required). An optional
    `sid` may be supplied; otherwise one is generated. Idempotent for a sid the
    caller already owns."""
    ident = await require_realtime(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    requested_sid = body.get("sid") if isinstance(body, dict) else None

    now = datetime.now(timezone.utc)
    base_doc = {
        "secret_key": None,
        "admin_uid": ident.user_uid,
        "admin_email": ident.email,
        "admin_last_heartbeat": None,
        "created_at": now,
        "updated_at": now,
        "co_owner_emails": [],
        "extra": {},
    }

    if requested_sid:
        sid = sanitize_query_param(str(requested_sid), "session ID")
        existing = await rooms_collection.find_one({"sid": sid})
        if existing:
            if await _owns_room(ident.email, existing):
                return {"sid": sid, "existed": True}
            raise HTTPException(status_code=409, detail="Room already owned by another user")
        try:
            await rooms_collection.insert_one({"sid": sid, **base_doc})
        except Exception:
            raise HTTPException(status_code=409, detail="Room already exists")
        return {"sid": sid, "existed": False}

    # Auto-generate a unique sid, retrying on the (rare) unique-index collision.
    for _ in range(5):
        sid = secrets.token_urlsafe(9)
        try:
            await rooms_collection.insert_one({"sid": sid, **base_doc})
            return {"sid": sid, "existed": False}
        except Exception:
            continue
    raise HTTPException(status_code=500, detail="Could not allocate a room id")


@app.get("/api/rooms", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def list_rooms(request: Request):
    """List rooms the caller owns or co-owns (admins see all)."""
    ident = await require_identity(request)
    if ident.can_admin:
        query: dict = {}
    else:
        query = {"$or": [{"admin_email": ident.email}, {"co_owner_emails": ident.email}]}
    rooms = await rooms_collection.find(
        query,
        {"_id": 0, "sid": 1, "admin_email": 1, "co_owner_emails": 1, "created_at": 1,
         "admin_last_heartbeat": 1, "audio_duration_secs": 1},
    ).sort("created_at", -1).to_list(length=500)
    for r in rooms:
        _isoformat_fields(r, "created_at", "admin_last_heartbeat")
        owner = r.get("admin_email")
        r["is_owner"] = bool(owner and owner.lower() == ident.email)
    return {"rooms": rooms}


@app.get("/api/rooms/{sid}/available", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def room_available(request: Request, sid: str):
    """Whether the signed-in caller can open /panel/{sid}: the room is new, their
    own, or unclaimed. False means another user's room, whose panel link would
    only show the audience view."""
    if not _get_session_email(request):
        raise HTTPException(status_code=401, detail="Not logged in")
    sid = sanitize_query_param(sid, "session ID")
    room = await rooms_collection.find_one({"sid": sid})
    if room is None:
        return {"available": True}
    return {"available": await _may_open_panel(request, room, await _get_room_owner_email(room))}


# ---------------------------------------------------------------------------
# Admin: account & user management via API key / cookie identity
# ---------------------------------------------------------------------------
@app.post("/api/users", dependencies=[Depends(RateLimiter(times=60, seconds=60, identifier=_identifier))])
async def admin_create_user(request: Request):
    """Create an account for an email if it does not exist (admin only). The
    account activates when the user next logs in via OTP; realtime access can be
    granted immediately with `realtime_enabled`."""
    await require_admin(request)
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    if not validate_email_format(email):
        raise HTTPException(status_code=400, detail="Invalid email address")
    realtime = bool(body.get("realtime_enabled", False))
    now = datetime.now(timezone.utc)
    from pymongo import ReturnDocument
    result = await users_collection.find_one_and_update(
        {"email": email},
        {"$setOnInsert": {
            "email": email,
            "user_uid": str(uuid.uuid4()),
            "realtime_enabled": realtime,
            "created_at": now,
        }},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return {
        "email": result["email"],
        "realtime_enabled": bool(result.get("realtime_enabled")),
        # created_at equals `now` only on the insert branch of the upsert.
        "created": result.get("created_at") == now,
    }


@app.get("/api/users", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def admin_list_users(request: Request):
    """List all users (admin only)."""
    await require_admin(request)
    users = await users_collection.find(
        {}, {"_id": 0, "email": 1, "realtime_enabled": 1, "ai_provider": 1, "partial_interval": 1,
             "max_languages": 1, "api_key_prefix": 1, "created_at": 1, "last_login_at": 1,
             "last_active_at": 1}
    ).to_list(length=1000)
    for u in users:
        u["max_languages"] = u.get("max_languages") or 0
        _isoformat_user_times(u)
        u["has_api_key"] = bool(u.pop("api_key_prefix", None))
        u["is_admin"] = _is_admin_email(u.get("email", ""))
    return {"users": users}


@app.post("/auth/send-otp", dependencies=[
    # Client-owned limits first, so a flood from one network never consumes the
    # per-email budget of the address it targets.
    Depends(RateLimiter(times=30, minutes=10, identifier=_otp_network_identifier)),
    Depends(RateLimiter(times=100, hours=24, identifier=_otp_network_identifier)),
    Depends(RateLimiter(times=5, hours=1, identifier=_otp_email_network_identifier)),
    Depends(RateLimiter(times=10, hours=24, identifier=_otp_email_network_identifier)),
    Depends(RateLimiter(times=10, seconds=60, identifier=_otp_email_identifier)),
    Depends(RateLimiter(times=30, hours=24, identifier=_otp_email_identifier)),
])
async def send_otp(request: Request, response: Response):
    body = await request.json()
    email = body.get("email", "").strip()
    if not validate_email_format(email):
        raise HTTPException(status_code=400, detail="Invalid email address")
    challenge = _otp_cookie_challenge(request) or new_otp_challenge()
    otp = generate_otp()
    logger.info("send_otp requested email=%s", _mask_email(email))
    wait = await store_otp(redis_client, email, otp, challenge=challenge, network=_request_network(request))
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail="Too many incorrect codes. Please wait before requesting a new code.",
            headers={"Retry-After": str(max(1, math.ceil(wait / 1000)))},
        )
    try:
        await send_otp_email(email, otp, EMAIL_SETTINGS)
    except Exception as e:
        log_exception(logger, e, f"Failed to send OTP email to {_mask_email(email)}")
        await discard_otp(redis_client, email, challenge)
        raise HTTPException(status_code=500, detail="Failed to send email")
    # Binds the code to this browser: verifying needs the same cookie.
    response.set_cookie(
        OTP_CHALLENGE_COOKIE,
        challenge,
        max_age=OTP_TTL,
        path="/auth",
        httponly=True,
        samesite="lax",
        secure=IS_PRODUCTION,
    )
    return {"status": "sent"}


@app.post("/auth/verify-otp", dependencies=[
    Depends(RateLimiter(times=60, minutes=10, identifier=_otp_network_identifier)),
    Depends(RateLimiter(times=10, seconds=60, identifier=_otp_email_identifier)),
])
async def verify_otp_endpoint(request: Request, response: Response):
    body = await request.json()
    email = body.get("email", "").strip()
    otp = body.get("otp", "").strip()
    if not validate_email_format(email):
        raise HTTPException(status_code=400, detail="Invalid email address")
    if not otp or not re.match(r'^\d{6}$', otp):
        raise HTTPException(status_code=400, detail="Invalid OTP format")
    challenge = _otp_cookie_challenge(request)
    if not challenge:
        raise HTTPException(status_code=400, detail="Request a new sign-in code in this browser.")

    if not await verify_otp(redis_client, email, otp, challenge=challenge, network=_request_network(request)):
        raise HTTPException(status_code=401, detail="Invalid or expired code")
    response.delete_cookie(OTP_CHALLENGE_COOKIE, path="/auth")

    # Reuse existing user_uid from session or generate a new one. The DB will
    # only persist this on first creation; subsequent logins keep the existing
    # value so all devices for the same email share one canonical user_uid.
    user_uid = request.session.get("user_uid") or str(uuid.uuid4())
    user_doc = await get_or_create_user(users_collection, email, user_uid)
    user_uid = user_doc.get("user_uid", user_uid)

    request.session["email"] = email.lower()
    request.session["user_uid"] = user_uid

    is_admin = _is_admin_email(email)
    next_path = body.get("next")
    redirect = (_safe_next_path(next_path) if isinstance(next_path, str) else None) or (
        "/dashboard" if is_admin else "/user-dashboard"
    )
    return {"status": "ok", "is_admin": is_admin, "redirect": redirect}


@app.post("/api/session/{sid}/viewers/clear", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def clear_session_viewers_endpoint(request: Request, sid: str):
    """Clear text on connected viewers without changing stored transcriptions."""
    sid = sanitize_query_param(sid, "session ID")
    await _verify_session_lock_holder(request, sid)
    try:
        await _record_viewers_clear(sid)
    except Exception as e:
        log_exception(logger, e, f"Failed to record viewer clear for {_hash_token(sid)}")
        raise HTTPException(status_code=500, detail="Failed to clear viewer screens")
    await _publish_viewer_clear(sid)
    return {"status": "ok"}


@app.get("/api/session/{sid}/languages", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_languages_endpoint(request: Request, sid: str):
    """Get the current translate languages for a session and the owner's
    per-session language limit (max_languages, 0 = unlimited)."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import get_session_languages, get_session_max_languages
    # Sequential on purpose: get_session_languages warms the max_languages
    # cache, so the second call is a Redis hit instead of a duplicate DB lookup.
    languages = await get_session_languages(redis_client, sid)
    max_languages = await get_session_max_languages(redis_client, sid)
    return {"languages": languages, "max_languages": max_languages}


@app.post("/api/session/{sid}/languages", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_languages_endpoint(request: Request, sid: str):
    """Update the translate languages for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    languages = body.get("languages")
    if not isinstance(languages, list):
        raise HTTPException(status_code=400, detail="languages must be a list")
    for lang in languages:
        if not isinstance(lang, str) or not lang.strip():
            raise HTTPException(status_code=400, detail="Each language must be a non-empty string")
        if '$' in lang or len(lang) > 32:
            raise HTTPException(status_code=400, detail=f"Invalid language value: {lang}")
    languages = [lang.strip() for lang in languages]

    from .translation_service import get_session_max_languages, save_session_languages
    max_languages = await get_session_max_languages(redis_client, sid)
    if max_languages and len(languages) > max_languages:
        raise HTTPException(
            status_code=400,
            detail=f"This account is limited to {max_languages} language{'s' if max_languages != 1 else ''} per session",
        )
    await save_session_languages(redis_client, sid, languages)
    await _emit_session_settings_update(sid, "languages")
    return {"languages": languages, "max_languages": max_languages}


_KEYWORD_MAX_LEN = 128
_KEYWORD_GENERATION_MAX_TEXT_LEN = 20_000
_KEYWORD_GENERATION_MAX_RESULTS = 30


def _keyword_meets_storage_limits(keyword: str) -> bool:
    return len(keyword) <= _KEYWORD_MAX_LEN and "$" not in keyword


@app.get("/api/session/{sid}/keywords", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_keywords_endpoint(request: Request, sid: str):
    """Get the current keywords, locked keywords, and rerank scores for a session.

    `scores` is the rerank counter per keyword (+1 when a line mentions it, -1
    when not and unpinned; dropped at -100). Pinned keywords not yet scored are
    absent and count as 1, matching the backend default.
    """
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import get_keywords_and_locked
    keywords, locked_keywords = await get_keywords_and_locked(redis_client, sid)
    sorted_keywords = sorted(keywords, key=lambda k: keywords[k], reverse=True)
    return {"keywords": sorted_keywords, "locked_keywords": locked_keywords, "scores": keywords}


@app.post("/api/session/{sid}/keywords", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_keywords_endpoint(request: Request, sid: str):
    """Update the keywords and locked keywords for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    keywords = body.get("keywords")
    if not isinstance(keywords, list):
        raise HTTPException(status_code=400, detail="keywords must be a list")
    for kw in keywords:
        if not isinstance(kw, str) or not kw.strip():
            raise HTTPException(status_code=400, detail="Each keyword must be a non-empty string")
        if not _keyword_meets_storage_limits(kw):
            raise HTTPException(status_code=400, detail=f"Invalid keyword value: {kw}")
    keywords = [kw.strip() for kw in keywords]

    if "locked_keywords" in body:
        locked_keywords = body.get("locked_keywords")
        if not isinstance(locked_keywords, list):
            raise HTTPException(status_code=400, detail="locked_keywords must be a list")
        for kw in locked_keywords:
            if not isinstance(kw, str) or not kw.strip():
                raise HTTPException(status_code=400, detail="Each locked keyword must be a non-empty string")
            if not _keyword_meets_storage_limits(kw):
                raise HTTPException(status_code=400, detail=f"Invalid locked keyword value: {kw}")
        locked_keywords = [kw.strip() for kw in locked_keywords]
    else:
        locked_keywords = None

    # Keywords the panel just added from reference text. Only these are seeded:
    # a keyword merely absent from Redis may be one rerank just dropped that a
    # stale panel list is posting back, and that must not return near the top.
    seeded = body.get("seeded", [])
    if not isinstance(seeded, list):
        raise HTTPException(status_code=400, detail="seeded must be a list")
    seeded = {kw.strip() for kw in seeded if isinstance(kw, str)}

    from .translation_service import (save_current_keywords, save_locked_keywords, get_keywords_and_locked,
                                      get_glossary, with_glossary_keywords, KEYWORD_SEED_SCORE)
    existing_keywords, _ = await get_keywords_and_locked(redis_client, sid)
    # A seeded keyword starts above the transcript's AI extractions; any other new one at 1.
    keywords_dict = {
        kw: existing_keywords.get(kw, KEYWORD_SEED_SCORE if kw in seeded else 1) for kw in keywords
    }
    # Locked list first: a concurrent rerank restores pinned keywords from the
    # stored locked list, so an unpin must land before the list it applies to.
    if locked_keywords is not None:
        # Save and hand the pins to a live transcriber (for its next connection, without
        # forcing one) under the create lock as one unit: overlapping POSTs then leave
        # Redis and the manager on the same list, and a manager being built right now
        # has either read the saved list already or is updated here once registered.
        async with _get_or_create_lock(_scribe_create_locks, sid):
            await save_locked_keywords(redis_client, sid, locked_keywords)
            manager = active_scribe_managers.get(sid)
            if manager is not None:
                glossary = await get_glossary(redis_client, sid)
                manager.set_keyterms(
                    with_glossary_keywords(
                        locked_keywords, glossary, manager.language_code, scores=keywords_dict
                    )
                )
    await save_current_keywords(redis_client, sid, keywords_dict)

    result = {"keywords": list(keywords_dict.keys())}
    if locked_keywords is not None:
        result["locked_keywords"] = locked_keywords
    await _emit_session_settings_update(sid, "keywords")
    return result


@app.get("/api/session/{sid}/auto-keywords", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_auto_keywords_endpoint(request: Request, sid: str):
    """Get whether committed lines automatically add AI-extracted keywords."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import get_session_auto_keywords
    enabled = await get_session_auto_keywords(redis_client, sid)
    return {"enabled": enabled}


@app.post("/api/session/{sid}/auto-keywords", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_auto_keywords_endpoint(request: Request, sid: str):
    """Toggle whether committed lines automatically add AI-extracted keywords."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled must be a boolean")

    from .translation_service import save_session_auto_keywords
    await save_session_auto_keywords(redis_client, sid, enabled)
    await _emit_session_settings_update(sid, "auto-keywords")
    return {"enabled": enabled}


# User-triggered AI work is intentionally rate-limited more tightly than the
# regular settings writes.
@app.post("/api/session/{sid}/keywords/generate", dependencies=[Depends(_strict_rate_limiter(10, 60))])
async def generate_session_keywords_endpoint(request: Request, sid: str):
    """Extract names, jargon, and phrases from pasted reference text.

    Generation only: the caller merges the candidates and persists them through
    the regular keywords endpoint, avoiding a second keyword write path.
    """
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    text = body.get("text")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="text must be a non-empty string")
    text = text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="text must be a non-empty string")
    if len(text) > _KEYWORD_GENERATION_MAX_TEXT_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"text too long (max {_KEYWORD_GENERATION_MAX_TEXT_LEN} chars)",
        )

    from .translation_service import get_keywords_and_locked, get_session_ai_provider
    from .translators import get_translator

    keywords_result, provider = await asyncio.gather(
        get_keywords_and_locked(redis_client, sid),
        get_session_ai_provider(redis_client, sid),
    )
    existing_keywords, _ = keywords_result
    candidates = await get_translator(provider or None).extract_keywords(text, existing_keywords)
    if not isinstance(candidates, list):
        candidates = []

    keywords = []
    seen = set()
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        keyword = candidate.strip()
        if not keyword or keyword in seen or not _keyword_meets_storage_limits(keyword):
            continue
        seen.add(keyword)
        keywords.append(keyword)
        if len(keywords) == _KEYWORD_GENERATION_MAX_RESULTS:
            break

    return {"keywords": keywords}


@app.get("/api/session/{sid}/text-dictionary", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_text_dictionary_endpoint(request: Request, sid: str):
    """Get the user-defined text replacement dictionary for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import get_text_dictionary
    mapping = await get_text_dictionary(redis_client, sid)
    return {"text_dictionary": mapping}


@app.post("/api/session/{sid}/text-dictionary", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_text_dictionary_endpoint(request: Request, sid: str):
    """Update the user-defined text replacement dictionary for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    # normalize_text_dictionary owns format migration (legacy {from: to} dict ->
    # rule list) and shape validation; the endpoint only enforces HTTP caps.
    from .translation_service import (
        normalize_text_dictionary,
        save_text_dictionary,
        split_text_dictionary,
    )
    rules = normalize_text_dictionary(body.get("text_dictionary"))
    if len(rules) > 200:
        raise HTTPException(status_code=400, detail="text_dictionary too large (max 200 entries)")

    cleaned: list[dict[str, str]] = []
    for r in rules:
        r["from"] = r["from"].strip()
        if not r["from"]:
            continue
        if len(r["from"]) > 200 or len(r["to"]) > 200:
            raise HTTPException(status_code=400, detail="text_dictionary entries too long (max 200 chars)")
        cleaned.append(r)

    await save_text_dictionary(redis_client, sid, cleaned)
    await _emit_session_settings_update(sid, "text-dictionary")
    _, language_maps = split_text_dictionary(cleaned)
    await _publish_display_dictionary_update(sid, language_maps)
    return {"text_dictionary": cleaned}


@app.get("/api/session/{sid}/glossary", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_glossary_endpoint(request: Request, sid: str):
    """Get the multilingual glossary (pre-translation term swaps) for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import get_glossary
    entries = await get_glossary(redis_client, sid)
    return {"glossary": entries}


@app.post("/api/session/{sid}/glossary", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_glossary_endpoint(request: Request, sid: str):
    """Update the multilingual glossary for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    # normalize_glossary owns shape validation (flat {lang: term} dicts, at least
    # two spellings each); the endpoint only enforces HTTP caps.
    from .translation_service import (
        GLOSSARY_MAX_ENTRIES,
        GLOSSARY_MAX_LANGS,
        GLOSSARY_MAX_TERM_LEN,
        get_keywords_and_locked,
        normalize_glossary,
        save_glossary,
        with_glossary_keywords,
    )
    entries = normalize_glossary(body.get("glossary"))
    if len(entries) > GLOSSARY_MAX_ENTRIES:
        raise HTTPException(status_code=400, detail=f"glossary too large (max {GLOSSARY_MAX_ENTRIES} entries)")
    for entry in entries:
        if len(entry) > GLOSSARY_MAX_LANGS:
            raise HTTPException(
                status_code=400,
                detail=f"glossary entry has too many languages (max {GLOSSARY_MAX_LANGS})",
            )
        for lang, term in entry.items():
            if len(lang) > GLOSSARY_MAX_TERM_LEN or len(term) > GLOSSARY_MAX_TERM_LEN:
                raise HTTPException(
                    status_code=400,
                    detail=f"glossary entries too long (max {GLOSSARY_MAX_TERM_LEN} chars)",
                )

    # Saved and handed to a live transcriber under the create lock, like pinned
    # keywords: a manager being built either reads the saved glossary or is updated here.
    async with _get_or_create_lock(_scribe_create_locks, sid):
        await save_glossary(redis_client, sid, entries)
        manager = active_scribe_managers.get(sid)
        if manager is not None:
            current_keywords, pinned_keywords = await get_keywords_and_locked(redis_client, sid)
            manager.set_keyterms(
                with_glossary_keywords(
                    pinned_keywords, entries, manager.language_code, scores=current_keywords
                )
            )
    await _emit_session_settings_update(sid, "glossary")
    return {"glossary": entries}


# A web-grounded LLM lookup, an order of magnitude more expensive than the other
# settings writes, so the limit is per-minute rather than the usual 100/10s.
@app.post("/api/session/{sid}/glossary/generate", dependencies=[Depends(_strict_rate_limiter(10, 60))])
async def generate_session_glossary_entry_endpoint(request: Request, sid: str):
    """Look a term up on the web and return its spelling in each target language.

    Generation only — the caller merges the entry into the glossary and saves it
    through the regular glossary endpoint, so imported and generated terms share
    one merge path.
    """
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import (
        GLOSSARY_MAX_LANGS,
        GLOSSARY_MAX_TERM_LEN,
        get_session_languages,
        glossary_entry_is_inert,
        normalize_generated_glossary_entry,
    )
    from .translators import get_glossary_translator

    body = await request.json()
    term = body.get("term")
    if not isinstance(term, str) or not term.strip():
        raise HTTPException(status_code=400, detail="term must be a non-empty string")
    term = term.strip()
    if len(term) > GLOSSARY_MAX_TERM_LEN:
        raise HTTPException(status_code=400, detail=f"term too long (max {GLOSSARY_MAX_TERM_LEN} chars)")

    # Taken from the session rather than the request: the languages decide how
    # much work the lookup does, so they are not the client's to inflate.
    languages = await get_session_languages(redis_client, sid)
    if not languages:
        raise HTTPException(status_code=400, detail="Set target languages first")

    # Not the session's provider: grounding is what makes the lookup worth
    # anything, and only some backends have it. Translation still runs on
    # whichever provider the account chose.
    translator = get_glossary_translator()
    if translator is None:
        raise HTTPException(status_code=503, detail="Glossary lookup is not configured on this server")
    entry = await translator.generate_glossary(term, languages[:GLOSSARY_MAX_LANGS])
    if entry is None:
        raise HTTPException(status_code=502, detail="The glossary lookup failed — try again")

    entry = normalize_generated_glossary_entry(entry)
    if glossary_entry_is_inert(entry):
        # An unknown term looks like either of these: nothing came back, or the
        # model padded its answer by repeating the term in every language.
        raise HTTPException(status_code=422, detail=(
            f'No established translations found for "{term}"' if len(entry) < 2
            else f'Every language writes "{term}" the same way — the keyword already covers it'
        ))
    return {"entry": entry}


@app.get("/api/session/{sid}/scribe-language", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_scribe_language_endpoint(request: Request, sid: str):
    """Get the forced detect language for Scribe (empty means auto-detect)."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import get_session_scribe_language
    language = await get_session_scribe_language(redis_client, sid)
    return {"language": language}


@app.post("/api/session/{sid}/scribe-language", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_scribe_language_endpoint(request: Request, sid: str):
    """Set or clear the forced detect language for Scribe."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    language = body.get("language", "")
    if not isinstance(language, str):
        raise HTTPException(status_code=400, detail="language must be a string")
    language = language.strip()
    if language:
        # Shape only, not a lookup against a per-provider list: the two providers name
        # the same language differently ("zho" vs "cmn-Hans-CN") and the panel already
        # offers the codes the active one accepts.
        language = normalize_language_code(language)
        if not language:
            raise HTTPException(status_code=400, detail=(
                "language must be an ISO 639 code (e.g. 'zho') or a BCP-47 tag "
                "(e.g. 'cmn-Hant-TW'), matching the session's transcription provider"))

    from .translation_service import save_session_scribe_language
    await save_session_scribe_language(redis_client, sid, language)

    # Restart the active scribe manager so the new language takes effect immediately.
    if active_scribe_managers.get(sid):
        await _get_or_create_scribe_manager(sid, force_new=True)

    await _emit_session_settings_update(sid, "scribe-language")
    return {"language": language}


@app.get("/api/session/{sid}/stt-provider", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_stt_provider_endpoint(request: Request, sid: str):
    """Get the transcription provider for a session (empty means the server default)."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import get_session_stt_provider
    provider = await get_session_stt_provider(redis_client, sid)
    return {"provider": provider,
            "default": REALTIME_SETTINGS.get("STT_PROVIDER") or "elevenlabs",
            "available": configured_stt_providers()}


@app.post("/api/session/{sid}/stt-provider", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_stt_provider_endpoint(request: Request, sid: str):
    """Set or clear the transcription provider for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    provider = body.get("provider", "")
    if not isinstance(provider, str):
        raise HTTPException(status_code=400, detail="provider must be a string")
    provider = provider.strip().lower()
    if provider and provider not in SCRIBE_MANAGERS:
        raise HTTPException(status_code=400,
                            detail=f"provider must be one of: {', '.join(SCRIBE_MANAGERS)}")

    from .translation_service import (get_session_stt_provider, save_session_stt_provider,
                                      save_session_scribe_language)
    prev_provider = await get_session_stt_provider(redis_client, sid)
    if provider == prev_provider:
        return {"provider": provider}

    default_provider = (REALTIME_SETTINGS.get("STT_PROVIDER") or "elevenlabs").strip().lower()
    prev_effective = prev_provider or default_provider
    next_effective = provider or default_provider

    await save_session_stt_provider(redis_client, sid, provider)
    # The forced detect language belongs to the provider that was selected when it was
    # set — "zho" means nothing to Gemini and "cmn-Hans-CN" nothing to ElevenLabs — so
    # switching provider drops it back to auto-detect, except between Scribe v3 / v2
    # which accept the same language codes.
    if not same_stt_language_codes(prev_effective, next_effective):
        await save_session_scribe_language(redis_client, sid, "")

    if active_scribe_managers.get(sid):
        await _get_or_create_scribe_manager(sid, force_new=True)

    await _emit_session_settings_update(sid, "stt-provider")
    return {"provider": provider}


@app.get("/api/session/{sid}/translate-tone", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_translate_tone_endpoint(request: Request, sid: str):
    """Get the translation tone for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    from .translation_service import get_session_translate_tone
    tone = await get_session_translate_tone(redis_client, sid)
    return {"tone": tone}


@app.post("/api/session/{sid}/translate-tone", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_translate_tone_endpoint(request: Request, sid: str):
    """Set the translation tone for a session."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    body = await request.json()
    tone = body.get("tone", "")
    if not isinstance(tone, str):
        raise HTTPException(status_code=400, detail="tone must be a string")
    tone = tone.strip()
    if tone and not re.fullmatch(r'[\w\s\-]{1,64}', tone, re.UNICODE):
        raise HTTPException(status_code=400, detail="Tone must be 1–64 word characters, spaces, or hyphens")

    from .translation_service import save_session_translate_tone
    await save_session_translate_tone(redis_client, sid, tone)
    await _emit_session_settings_update(sid, "translate-tone")
    return {"tone": tone}


_MAX_CO_OWNERS = 20


@app.get("/api/session/{sid}/co-owners", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def get_session_co_owners_endpoint(request: Request, sid: str):
    """List co-owners for a session. Visible to the primary owner and any co-owner."""
    sid = sanitize_query_param(sid, "session ID")
    email, room = await _require_session_owner(request, sid)
    owner_email = await _get_room_owner_email(room)
    return {
        "owner": owner_email,
        "co_owners": _get_room_co_owner_emails(room),
        "is_primary_owner": bool(owner_email and owner_email.lower() == email.lower()),
    }


@app.post("/api/session/{sid}/co-owners", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def add_session_co_owner_endpoint(request: Request, sid: str):
    """Add a co-owner email to the session. Primary owner only."""
    sid = sanitize_query_param(sid, "session ID")
    _, room = await _require_session_primary_owner(request, sid)

    body = await request.json()
    raw_email = body.get("email", "")
    if not isinstance(raw_email, str):
        raise HTTPException(status_code=400, detail="email must be a string")
    new_email = raw_email.strip().lower()
    if not validate_email_format(new_email):
        raise HTTPException(status_code=400, detail="Invalid email address")

    owner_email = await _get_room_owner_email(room)
    if owner_email and new_email == owner_email.lower():
        raise HTTPException(status_code=400, detail="This email is already the primary owner")

    existing = _get_room_co_owner_emails(room)
    if new_email in existing:
        return {"co_owners": existing}
    if len(existing) >= _MAX_CO_OWNERS:
        raise HTTPException(status_code=400, detail=f"Too many co-owners (max {_MAX_CO_OWNERS})")

    from pymongo import ReturnDocument
    updated_room = await rooms_collection.find_one_and_update(
        {
            "sid": sid,
            "co_owner_emails": {"$ne": new_email},
            "$expr": {"$lt": [{"$size": {"$ifNull": ["$co_owner_emails", []]}}, _MAX_CO_OWNERS]},
        },
        {
            "$addToSet": {"co_owner_emails": new_email},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
        projection={"co_owner_emails": 1},
        return_document=ReturnDocument.AFTER,
    )
    if not updated_room:
        # Filter rejected the write: either the room was deleted, the cap was
        # hit by a concurrent add, or someone else already added this email.
        # Re-read to disambiguate so the message reflects the actual cause.
        latest = await rooms_collection.find_one({"sid": sid}, {"co_owner_emails": 1})
        if latest is None:
            raise HTTPException(status_code=404, detail="Session not found")
        latest_emails = _get_room_co_owner_emails(latest)
        if new_email in latest_emails:
            return {"co_owners": latest_emails}
        if len(latest_emails) >= _MAX_CO_OWNERS:
            raise HTTPException(status_code=400, detail=f"Too many co-owners (max {_MAX_CO_OWNERS})")
        raise HTTPException(status_code=409, detail="Failed to add co-owner; please retry")
    await _emit_session_settings_update(sid, "co-owners")
    return {"co_owners": _get_room_co_owner_emails(updated_room)}


@app.delete("/api/session/{sid}/co-owners/{email}", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def remove_session_co_owner_endpoint(request: Request, sid: str, email: str):
    """Remove a co-owner email from the session. Primary owner only."""
    sid = sanitize_query_param(sid, "session ID")
    _, room = await _require_session_primary_owner(request, sid)

    target = email.strip().lower()
    if not validate_email_format(target):
        raise HTTPException(status_code=400, detail="Invalid email address")

    if target not in _get_room_co_owner_emails(room):
        raise HTTPException(status_code=404, detail="Co-owner not found")

    now = datetime.now(timezone.utc)
    set_fields: dict[str, Any] = {"updated_at": now}
    rotated_secret = None
    if room.get("secret_key"):
        rotated_secret = str(uuid.uuid4())
        set_fields.update({
            "secret_key": rotated_secret,
            "admin_uid": request.session.get("user_uid"),
            "admin_last_heartbeat": now,
        })
        request.session["secret_key"] = rotated_secret

    from pymongo import ReturnDocument
    updated_room = await rooms_collection.find_one_and_update(
        {"sid": sid, "co_owner_emails": target},
        {"$pull": {"co_owner_emails": target}, "$set": set_fields},
        projection={"co_owner_emails": 1},
        return_document=ReturnDocument.AFTER,
    )
    if not updated_room:
        raise HTTPException(status_code=404, detail="Co-owner not found")

    response = {"co_owners": _get_room_co_owner_emails(updated_room)}
    if rotated_secret:
        response["secret_key"] = rotated_secret
    await _emit_session_settings_update(sid, "co-owners")
    return response


async def _require_session_owner(request: Request, sid: str) -> tuple[str, dict]:
    """Owner gate for editor/settings endpoints. Allows the primary owner, any
    co-owner, or a site admin, authenticated via cookie session or API key.
    Returns (email, room) or raises."""
    ident, room = await asyncio.gather(
        get_identity(request),
        rooms_collection.find_one({"sid": sid}),
    )
    if not ident:
        raise HTTPException(status_code=401, detail="Not logged in")
    if not room:
        raise HTTPException(status_code=404, detail="Session not found")
    if not await _owns_room(ident.email, room):
        raise HTTPException(status_code=403, detail="You do not own this session")
    return ident.email, room


async def _require_session_primary_owner(request: Request, sid: str) -> tuple[str, dict]:
    """Strict gate that allows only the primary owner. Returns (email, room)."""
    email, room = await _require_session_owner(request, sid)
    owner_email = await _get_room_owner_email(room)
    if not owner_email or owner_email.lower() != email.lower():
        raise HTTPException(status_code=403, detail="Only the session owner can perform this action.")
    return email, room


@app.get("/edit/{sid}", response_class=HTMLResponse, dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def edit_transcriptions_page(request: Request, sid: str):
    """Owner-only editor: load saved segments and let the owner correct translations."""
    sid = sanitize_query_param(sid, "session ID")
    if not _get_session_email(request):
        return RedirectResponse(url="/login", status_code=302)
    email, _ = await _require_session_owner(request, sid)
    segments, _ = await _load_segments_from_db(sid, limit=10000)
    languages = _collect_srt_languages(segments)
    response = templates.TemplateResponse("edit_transcriptions.html", {
        "request": request,
        "sid": sid,
        "segments": segments,
        "languages": languages,
        "current_email": email,
    })
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


def _parse_segment_update(body) -> tuple[float, str | None, dict | None]:
    """Validate a segment edit body: start_time plus corrected and/or translated."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be an object")
    start_time = body.get("start_time")
    if not isinstance(start_time, (int, float)) or isinstance(start_time, bool):
        raise HTTPException(status_code=400, detail="start_time must be a number")

    corrected = body.get("corrected")
    if corrected is not None:
        if not isinstance(corrected, str) or len(corrected) > 5000:
            raise HTTPException(status_code=400, detail="Invalid corrected text")

    translated = body.get("translated")
    if translated is not None:
        if not isinstance(translated, dict):
            raise HTTPException(status_code=400, detail="translated must be an object")
        for k, v in translated.items():
            if not isinstance(k, str) or not k.strip() or '$' in k or '.' in k or len(k) > 32:
                raise HTTPException(status_code=400, detail=f"Invalid language code: {k}")
            if not isinstance(v, str) or len(v) > 5000:
                raise HTTPException(status_code=400, detail=f"Invalid translation for {k}")

    if corrected is None and translated is None:
        raise HTTPException(status_code=400, detail="No fields to update")
    return start_time, corrected, translated


@app.put("/api/session/{sid}/segments", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_session_segment_endpoint(request: Request, sid: str):
    """Update a saved committed segment's corrected text and/or per-language translations.
    Identified by start_time. Owner-only. Refreshes the Redis cache so future viewers
    see the edit; currently-connected viewers must reload."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)

    start_time, corrected, translated = _parse_segment_update(await request.json())

    async with _get_or_create_lock(_segment_write_locks, _segment_lock_key(sid, start_time)):
        seg = await transcription_segments_collection.find_one(
            {"sid": sid, "start_time": start_time, "partial": {"$ne": True}}
        )
        if not seg:
            raise HTTPException(status_code=404, detail="Segment not found")

        set_fields: dict = {}
        if corrected is not None:
            set_fields["result.corrected"] = corrected
        merged_translated = None
        if translated is not None:
            existing = (seg.get("result") or {}).get("translated") or {}
            merged_translated = {**existing, **translated}
            set_fields["result.translated"] = merged_translated

        await transcription_segments_collection.update_one(
            {"_id": seg["_id"]},
            {"$set": set_fields}
        )

        # Mirror the edit into the shape the cache and viewers use.
        new_seg = _segment_wire_shape(seg)
        new_seg.setdefault("result", {})
        if corrected is not None:
            new_seg["result"]["corrected"] = corrected
        if merged_translated is not None:
            new_seg["result"]["translated"] = merged_translated

        await _replace_cached_segment(sid, start_time, new_seg)

    return {"status": "ok", "segment": new_seg}


def _parse_retranslate_source(body) -> tuple[float, str]:
    """Validate the start_time and edited source line of a retranslate body."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be an object")
    start_time = body.get("start_time")
    ok, start_time_error = check_timestamp(start_time, "start_time")
    if not ok:
        raise HTTPException(status_code=400, detail=start_time_error)
    corrected = body.get("corrected")
    if not isinstance(corrected, str):
        raise HTTPException(status_code=400, detail="Invalid corrected text")
    corrected = corrected.strip()
    if not corrected or len(corrected) > 5000:
        raise HTTPException(status_code=400, detail="Invalid corrected text")
    return float(start_time), corrected


@app.post("/api/session/{sid}/segments/retranslate", dependencies=[Depends(_strict_rate_limiter(10, 60))])
async def retranslate_session_segment_endpoint(request: Request, sid: str):
    """Retranslate one committed segment and fan the revision out to live viewers.

    Panel-lock-holder only, deliberately not owner-only like the sibling segment
    endpoints: this fires from the live panel session, not the async editor.
    """
    sid = sanitize_query_param(sid, "session ID")
    await _verify_session_lock_holder(request, sid)

    try:
        body = await request.json()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if isinstance(body, dict) and "translated" in body:
        raise HTTPException(status_code=400, detail="translated is not accepted")
    start_time, corrected = _parse_retranslate_source(body)

    segment = await _retranslate_committed_segment(sid, start_time, corrected)
    return {"status": "ok", "segment": segment}


@app.delete("/api/session/{sid}/segments/live", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def delete_live_segment_endpoint(request: Request, sid: str):
    """Delete a committed segment and drop it from live viewers and panels.
    Panel-lock-holder only, like the other live segment edits."""
    sid = sanitize_query_param(sid, "session ID")
    await _verify_session_lock_holder(request, sid)
    try:
        body = await request.json()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    start_time = body.get("start_time") if isinstance(body, dict) else None
    ok, start_time_error = check_timestamp(start_time, "start_time")
    if not ok:
        raise HTTPException(status_code=400, detail=start_time_error)
    await _delete_committed_segment(sid, float(start_time))
    return {"status": "deleted"}


@app.put("/api/session/{sid}/segments/live", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def update_live_segment_endpoint(request: Request, sid: str):
    """Save a committed segment's source and/or translations as typed (no AI) and
    push the revision to live viewers. Panel-lock-holder only, like retranslate.
    Languages not in the body keep their stored text."""
    sid = sanitize_query_param(sid, "session ID")
    await _verify_session_lock_holder(request, sid)
    try:
        body = await request.json()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    start_time, corrected, translated = _parse_segment_update(body)
    segment = await _update_committed_segment(sid, float(start_time), corrected, translated)
    return {"status": "ok", "segment": segment}


@app.post("/api/session/{sid}/segments/retranslate-language", dependencies=[Depends(_strict_rate_limiter(10, 60))])
async def retranslate_segment_language_endpoint(request: Request, sid: str):
    """Translate an edited committed line into one language and return the text.

    Panel-lock-holder only. Persists and publishes nothing: the panel fills the
    field and the operator saves it. The language may be one the session no
    longer translates into."""
    sid = sanitize_query_param(sid, "session ID")
    await _verify_session_lock_holder(request, sid)
    try:
        body = await request.json()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    start_time, corrected = _parse_retranslate_source(body)

    language = body.get("language")
    if not isinstance(language, str):
        raise HTTPException(status_code=400, detail="Invalid language code")
    language = language.strip()
    if not language or len(language) > 32 or "$" in language or "." in language:
        raise HTTPException(status_code=400, detail="Invalid language code")

    original, context = await _load_committed_segment_with_context(sid, start_time)
    if original is None:
        raise HTTPException(status_code=404, detail="Segment not found")

    from . import translation_service
    try:
        text = await translation_service.translate_committed_language(
            sid, corrected, language, [_segment_wire_shape(c) for c in context], redis_client
        )
    except Exception as e:
        log_exception(logger, e, f"Single-language retranslation failed for {_hash_token(sid)}")
        raise HTTPException(status_code=502, detail="Translation service failed") from e
    if not text or not text.strip():
        logger.warning("Single-language retranslation empty sid_hash=%s language=%s", _hash_token(sid), language)
        raise HTTPException(status_code=502, detail="Translation service failed")
    return {"translation": text}


@app.delete("/api/session/{sid}/segments", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def delete_session_segment_endpoint(request: Request, sid: str, start_time: float):
    """Delete a saved committed segment identified by start_time. Owner-only.
    Removes it from the Redis cache and from connected viewers and panels."""
    sid = sanitize_query_param(sid, "session ID")
    await _require_session_owner(request, sid)
    await _delete_committed_segment(sid, start_time)
    return {"status": "deleted"}


async def get_youtube_start_time(video_id: str) -> float | None:
    """
    Get the actual stream start time for a YouTube video using YouTube Data API v3.
    Returns the actualStartTime if available, otherwise None.
    """
    data = None
    if video_id in youtube_data_cache and youtube_data_cache[video_id] is not None:
        data = youtube_data_cache[video_id]
    elif video_id in youtube_data_cache: # Negative cache
        return None
    else:
        api_key = SETTINGS["YOUTUBE_API_KEY"]
        if not api_key:
            logger.warning("YOUTUBE_API_KEY environment variable not set")
            return None
        url = "https://www.googleapis.com/youtube/v3/videos"
        params = {
            'part': 'liveStreamingDetails',
            'id': video_id,
            'key': api_key
        }
        try:
            from .http_client import get_async_client
            client = get_async_client()
            response = await client.get(url, params=params, timeout=10.0)
            response.raise_for_status()
            
            data = response.json()
            
            if 'items' in data and len(data['items']) > 0:
                data = data['items'][0]
                youtube_data_cache[video_id] = data
            else:
                youtube_data_cache[video_id] = None # negative cache

        except Exception as e:
            log_exception(logger, e, "Error fetching YouTube data")
            return None
    
    if data and 'liveStreamingDetails' in data:
        live_details = data['liveStreamingDetails']
        # Check for actualStartTime (when stream actually started)
        if 'actualStartTime' in live_details:
            return datetime.fromisoformat(live_details['actualStartTime']).timestamp()
        # Fallback to scheduledStartTime if actualStartTime is not available
        elif 'scheduledStartTime' in live_details:
            return datetime.fromisoformat(live_details['scheduledStartTime']).timestamp()
    return None

async def get_cached_transcription(id, num_committed: int = 10) -> Any:
    # Try fetching committed transcriptions (ZSET) and partial from Redis
    try:
        # One pipeline = one round trip: fetch all keys and refresh sliding TTL together.
        # EXPIRE on missing keys is a harmless no-op, so we issue them unconditionally.
        pipe = redis_client.pipeline()
        pipe.zrevrangebyscore(
            f"transcription:{id}:list", "+inf", "-inf", start=0, num=num_committed
        )
        pipe.get(f"transcription:{id}:meta")
        pipe.get(f"transcription:{id}:partial")
        pipe.expire(f"transcription:{id}:list", TRANSCRIPTION_TTL)
        pipe.expire(f"transcription:{id}:meta", TRANSCRIPTION_TTL)
        pipe.expire(f"transcription:{id}:partial", TRANSCRIPTION_TTL)
        committed_json_list, meta_json, partial_json, *_ = await pipe.execute()
        committed_json_list = list(reversed(committed_json_list))

        data = None
        if committed_json_list:
            data = {
                "transcriptions": [json.loads(j) for j in committed_json_list],
                "stream_start_time": None
            }
            if meta_json:
                meta = json.loads(meta_json)
                data["stream_start_time"] = meta.get("stream_start_time")

        # Migration/Fallback: Check if old String-style cache exists
        if data is None:
            old_committed_json = await redis_client.get(f"transcription:{id}")
            if old_committed_json:
                data = json.loads(old_committed_json)
                # Migrate to ZSET in background
                asyncio.create_task(migrate_to_zset(id, data))

        # Final fallback to DB if no data in Redis
        if data is None:
            segments, store = await _load_segments_from_db(id, limit=1000)
            if segments:
                data = {
                    "transcriptions": segments,
                    "stream_start_time": store.get("stream_start_time") if store else None
                }
                asyncio.create_task(migrate_to_zset(id, data))
            else:
                data = {"transcriptions": []}

        # Merge partial data if exists
        if partial_json:
            data["partial"] = json.loads(partial_json)

        return data
    except Exception as e:
        log_exception(logger, e, "Redis/DB error in get_cached_transcription")
        return {"transcriptions": []}

async def migrate_to_zset(id, data):
    """Helper to migrate old list storage to Redis ZSET and Meta keys"""
    try:
        transcriptions = data.get("transcriptions")
        if not transcriptions:
            return

        # _load_segments_from_db sorts ascending by start_time; keep only the most
        # recent N so we never grow the ZSET past its cap. Long sessions (multi-day
        # conferences with multi-language translations) would otherwise blow
        # maxmemory mid-pipeline, before the trailing zremrangebyrank could run.
        recent = transcriptions[-TRANSCRIPTION_ZSET_MAX:]

        zset_key = f"transcription:{id}:list"
        pipe = redis_client.pipeline()
        pipe.zadd(zset_key, {json.dumps(seg): seg["start_time"] for seg in recent})
        pipe.setex(
            f"transcription:{id}:meta",
            TRANSCRIPTION_TTL,
            json.dumps({"stream_start_time": data.get("stream_start_time")}),
        )
        pipe.expire(zset_key, TRANSCRIPTION_TTL)
        pipe.delete(f"transcription:{id}")
        await pipe.execute()
    except Exception as e:
        log_exception(logger, e, f"Migration error for {id}")


async def _load_segments_from_db(sid: str, limit: int | None = None) -> tuple[list, dict | None]:
    """Fetch committed segments and session metadata from DB in parallel.
    Falls back to the legacy transcription_store embedded array if the segments
    collection has no data (for sessions written before the migration).
    """
    query = transcription_segments_collection.find(
        {"sid": sid, "partial": {"$ne": True}},
        _SEGMENT_WIRE_PROJECTION,
    ).sort("start_time", 1)
    if limit:
        query = query.limit(limit)
    segments, store = await asyncio.gather(
        query.to_list(length=limit),
        transcription_store_collection.find_one({"sid": sid})
    )
    if not segments and store and store.get("transcriptions"):
        segments = store.get("transcriptions", [])
    return segments, store


_MONGO_ONLY_SEGMENT_FIELDS = frozenset({"_id", "sid", "created_at"})
# The same field set expressed as a Mongo projection, so "what a segment looks
# like on the wire" has exactly one definition.
_SEGMENT_WIRE_PROJECTION = {field: 0 for field in _MONGO_ONLY_SEGMENT_FIELDS}


def _segment_wire_shape(segment: dict) -> dict:
    """Strip the Mongo-only fields so a segment matches the cached/broadcast shape."""
    return {
        key: value
        for key, value in segment.items()
        if key not in _MONGO_ONLY_SEGMENT_FIELDS
    }


async def _query_committed_segments(
    sid: str,
    limit: int,
    *,
    before: float | None = None,
) -> list[dict]:
    """Load the newest committed segments, optionally only those older than `before`.

    Queried newest-first so `limit` keeps the most recent ones, then reversed to the
    ascending order every caller renders in.
    """
    query: dict = {"sid": sid, "partial": {"$ne": True}}
    if before is not None:
        query["start_time"] = {"$lt": before}
    cursor = (
        transcription_segments_collection.find(query, _SEGMENT_WIRE_PROJECTION)
        .sort("start_time", -1)
        .limit(limit)
    )
    return list(reversed(await cursor.to_list(length=limit)))


async def _replace_cached_segment(sid: str, start_time: float, segment: dict) -> None:
    """Swap one segment in the Redis committed cache, keyed by its start_time score.

    Only refreshes a cache that already exists; seeding one here would leave a
    history holding this single segment and missing every other one.
    """
    zset_key = f"transcription:{sid}:list"
    if not await redis_client.exists(zset_key):
        return
    pipe = redis_client.pipeline()
    pipe.zremrangebyscore(zset_key, start_time, start_time)
    pipe.zadd(zset_key, {json.dumps(segment): start_time})
    pipe.expire(zset_key, TRANSCRIPTION_TTL)
    await pipe.execute()


async def _load_committed_segment_with_context(
    sid: str,
    start_time: float,
    context_size: int = 5,
) -> tuple[dict | None, list[dict]]:
    """Load one committed segment and the preceding committed translation context."""
    zset_key = f"transcription:{sid}:list"
    try:
        pipe = redis_client.pipeline()
        pipe.zrangebyscore(zset_key, start_time, start_time)
        pipe.zrevrangebyscore(
            zset_key,
            f"({start_time}",
            "-inf",
            start=0,
            num=context_size,
        )
        target_json, context_json = await pipe.execute()
        if target_json:
            target = json.loads(target_json[0])
            context = [json.loads(raw) for raw in reversed(context_json)]
            return target, context
    except Exception as e:
        log_exception(logger, e, f"Redis segment revision load failed for {_hash_token(sid)}")

    # Deliberately unprojected: _persist_segment_revision reuses the target's `_id`
    # to update that exact document instead of re-matching on (sid, start_time).
    target = await transcription_segments_collection.find_one(
        {"sid": sid, "start_time": start_time, "partial": {"$ne": True}}
    )
    if target is None:
        return None, []
    return target, await _query_committed_segments(sid, context_size, before=start_time)


async def _persist_segment_revision(sid: str, original: dict, revised: dict) -> None:
    """Atomically update one commit while preserving translations for inactive languages."""
    start_time = float(original["start_time"])
    # Sourced from the pre-revision document, which is what makes "only the result
    # changes" structurally true rather than incidentally true.
    preserved = {
        field: original[field]
        for field in ("text", "start_time", "end_time", "partial")
        if field in original
    }
    result = revised["result"]
    result["translated"] = {
        **((original.get("result") or {}).get("translated") or {}),
        **result["translated"],
    }
    set_fields = {
        **preserved,
        "result.corrected": result["corrected"],
        "result.translated": result["translated"],
    }
    if "_id" in original:
        await transcription_segments_collection.update_one(
            {"_id": original["_id"]},
            {"$set": set_fields},
        )
    else:
        # Loaded from Redis, so the queued initial write may not have landed yet;
        # upsert claims the document either way and the initial writer no-ops.
        await transcription_segments_collection.update_one(
            {"sid": sid, "start_time": start_time, "partial": {"$ne": True}},
            {
                "$set": set_fields,
                "$setOnInsert": {
                    "sid": sid,
                    "created_at": datetime.now(timezone.utc),
                },
            },
            upsert=True,
        )

    await _replace_cached_segment(sid, start_time, revised)


async def _retranslate_committed_segment(
    sid: str,
    start_time: float,
    corrected: str,
) -> dict:
    """Retranslate and persist one committed segment as an all-language revision.

    With no target languages the edited line is stored under `source`."""
    from .translation_service import get_session_languages, translate_transcription

    async def _translation_call(awaitable):
        """Map a provider/cache failure onto one 502, leaving stored state untouched."""
        try:
            return await awaitable
        except Exception as e:
            log_exception(logger, e, f"Segment retranslation failed for {_hash_token(sid)}")
            raise HTTPException(status_code=502, detail="Translation service failed") from e

    async with _get_or_create_lock(_segment_write_locks, _segment_lock_key(sid, start_time)):
        async with _broadcast_segment_editing(sid, start_time):
            languages = await _translation_call(get_session_languages(redis_client, sid))

            original, context = await _load_committed_segment_with_context(sid, start_time)
            if original is None:
                raise HTTPException(status_code=404, detail="Segment not found")

            # translate_transcription mutates and returns what it is handed, so it gets
            # wire-shaped copies rather than the loaded documents.
            translation_input = _segment_wire_shape(original)
            clean_context = [_segment_wire_shape(segment) for segment in context]
            revised = await _translation_call(
                translate_transcription(
                    sid,
                    translation_input,
                    {"transcriptions": clean_context},
                    redis_client,
                    skip_correction=True,
                    corrected_override=corrected,
                )
            )

            translated = ((revised or {}).get("result") or {}).get("translated") or {}
            failed_languages = [
                language
                for language in languages
                if not isinstance(translated.get(language), str)
                or not translated[language].strip()
            ]
            if failed_languages:
                raise HTTPException(
                    status_code=502,
                    detail=f"Translation failed for: {', '.join(failed_languages)}",
                )

            canonical = _segment_wire_shape(revised)
            await _persist_segment_revision(sid, original, canonical)
            await _publish_segment_updated(sid, canonical)
            return canonical


async def _update_committed_segment(
    sid: str,
    start_time: float,
    corrected: str | None,
    translated: dict | None,
) -> dict:
    """Store an operator's typed edit of one committed segment and publish it.

    Only the supplied fields change: an omitted `corrected` keeps the stored one
    and `translated` merges over the stored languages."""
    async with _get_or_create_lock(_segment_write_locks, _segment_lock_key(sid, start_time)):
        async with _broadcast_segment_editing(sid, start_time):
            original, _ = await _load_committed_segment_with_context(sid, start_time)
            if original is None:
                raise HTTPException(status_code=404, detail="Segment not found")

            stored = original.get("result") or {}
            revised = _segment_wire_shape(original)
            revised["result"] = {
                **stored,
                "corrected": corrected if corrected is not None else (stored.get("corrected") or original.get("text") or ""),
                "translated": {**(stored.get("translated") or {}), **(translated or {})},
            }
            await _persist_segment_revision(sid, original, revised)
            await _publish_segment_updated(sid, revised)
            return revised


async def _delete_committed_segment(sid: str, start_time: float) -> None:
    """Delete one committed segment from Mongo and the Redis cache, then publish it."""
    key = _segment_lock_key(sid, start_time)
    async with _get_or_create_lock(_segment_write_locks, key):
        async with _broadcast_segment_editing(sid, start_time):
            result = await transcription_segments_collection.delete_one(
                {"sid": sid, "start_time": start_time, "partial": {"$ne": True}}
            )
            # A just-committed line may exist only in the cache, its initial write
            # still queued; the tombstone makes that write a no-op.
            removed = await redis_client.zremrangebyscore(f"transcription:{sid}:list", start_time, start_time)
            if not result.deleted_count and not removed:
                raise HTTPException(status_code=404, detail="Segment not found")
            _deleted_segments[key] = True
            await _publish_segment_deleted(sid, start_time)


def _seconds_to_srt_timestamp(seconds: float) -> str:
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int(round((seconds % 1) * 1000))
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


# Language codes accepted in download routes and file names.
_LANG_CODE_RE = re.compile(r'^[a-zA-Z0-9_-]{1,32}$')


def _collect_srt_languages(segments: list) -> list[str]:
    seen: dict[str, None] = {}
    for seg in segments:
        translated = ((seg.get("result") or {}).get("translated") or {})
        for lang in translated.keys():
            if lang and lang not in seen:
                seen[lang] = None
    return list(seen.keys())


def _build_srt_for_language(segments: list, lang: str) -> str:
    if not segments:
        return ""
    epoch_offset = segments[0].get("start_time", 0) or 0
    parts: list[str] = []
    idx = 0
    for seg in segments:
        translated = ((seg.get("result") or {}).get("translated") or {})
        text = translated.get(lang)
        if not text:
            continue
        start = (seg.get("start_time") or 0) - epoch_offset
        end = max((seg.get("end_time") or seg.get("start_time") or 0), start + 0.5) - epoch_offset
        idx += 1
        parts.append(str(idx))
        parts.append(f"{_seconds_to_srt_timestamp(start)} --> {_seconds_to_srt_timestamp(end)}")
        parts.append(text)
        parts.append("")
    return "\n".join(parts) if idx > 0 else ""


def _segment_source_text(seg: dict) -> str:
    return (seg.get("result") or {}).get("corrected") or seg.get("text") or ""


def _build_txt_zip(sid: str, segments: list) -> bytes:
    """Zip one plain-text file per language, one line per segment: the source
    first, then every stored translation language."""
    def lines(texts) -> str:
        # Each segment stays on one line even if it was edited with line breaks.
        return "".join(" ".join(text.split()) + "\n" for text in texts if text and text.strip())

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{sid}.source.txt", lines(_segment_source_text(seg) for seg in segments))
        for lang in _collect_srt_languages(segments):
            # `source` is the corrected line itself in a room without targets, and
            # only codes valid for the SRT route are safe to use as file names.
            if lang == "source" or not _LANG_CODE_RE.match(lang):
                continue
            archive.writestr(
                f"{sid}.{lang}.txt",
                lines(((seg.get("result") or {}).get("translated") or {}).get(lang) for seg in segments),
            )
    return buffer.getvalue()


async def _save_segment_to_mongo(sid, segment, stream_start_time):
    """Insert one committed segment once and refresh session metadata."""
    start_time = float(segment["start_time"])
    async with _get_or_create_lock(_segment_write_locks, _segment_lock_key(sid, start_time)):
        if _segment_lock_key(sid, start_time) in _deleted_segments:
            return
        now = datetime.now(timezone.utc)
        await transcription_segments_collection.update_one(
            {"sid": sid, "start_time": start_time},
            {"$setOnInsert": {**segment, "sid": sid, "created_at": now}},
            upsert=True,
        )
        await transcription_store_collection.update_one(
            {"sid": sid},
            {"$set": {"stream_start_time": stream_start_time, "updated_at": now}},
            upsert=True,
        )


# FastAPI Routes
@app.get("/", response_class=HTMLResponse)
async def hello_world(request: Request):
    return templates.TemplateResponse("index.html", {"request": request, "email": _get_session_email(request)})

async def _load_owned_session_segments(request: Request, sid: str) -> tuple[list, dict | None]:
    """Load a session's committed segments for download: owners only once the room
    is claimed, 404 when there are none."""
    room, (segments, meta) = await asyncio.gather(
        rooms_collection.find_one({"sid": sid}, {"admin_email": 1, "admin_uid": 1, "co_owner_emails": 1}),
        _load_segments_from_db(sid),
    )
    if room:
        await _require_room_owner(request, room)
    if not segments:
        raise HTTPException(status_code=404, detail="Session not found")
    return segments, meta


@app.get("/download/{id}", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def download(request: Request, id: str):
    # Sanitize id parameter to prevent NoSQL injection
    id = sanitize_query_param(id, "session ID")
    segments, meta = await _load_owned_session_segments(request, id)

    updated_at = meta.get("updated_at") if meta else None
    data = {
        "sid": id,
        "transcriptions": segments,
        "stream_start_time": meta.get("stream_start_time") if meta else None,
        "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else None,
    }

    content = json.dumps(data, ensure_ascii=False, indent=2)
    return Response(content=content, media_type="application/json")

@app.get("/download/{id}/srt/{lang}", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def download_srt(request: Request, id: str, lang: str):
    id = sanitize_query_param(id, "session ID")
    if not _LANG_CODE_RE.match(lang):
        raise HTTPException(status_code=400, detail="Invalid language code")
    segments, _ = await _load_owned_session_segments(request, id)

    content = _build_srt_for_language(segments, lang)
    if not content:
        raise HTTPException(status_code=404, detail=f"No transcripts for language '{lang}'")

    filename = f"{id}.{lang}.srt"
    return Response(
        content=content,
        media_type="application/x-subrip; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@app.get("/download/{id}/txt", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def download_txt(request: Request, id: str):
    """A zip of plain-text transcripts: {id}.source.txt and {id}.{lang}.txt."""
    id = sanitize_query_param(id, "session ID")
    segments, _ = await _load_owned_session_segments(request, id)

    return Response(
        content=_build_txt_zip(id, segments),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{id}.txt.zip"'},
    )

@app.get("/api/session/{sid}/stream")
async def session_stream(request: Request, sid: str):
    sid = sanitize_query_param(sid, "session ID")
    last_event_id_raw = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
    last_event_id = None
    if last_event_id_raw:
        try:
            last_event_id = float(last_event_id_raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Last-Event-ID")

    return StreamingResponse(
        _session_sse_stream(
            request,
            sid,
            last_event_id,
            send_display_dictionary=request.query_params.get("dict") == "1",
            send_segment_snapshot=request.query_params.get("snapshot") == "1",
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

@app.get("/yt/{id}", response_class=HTMLResponse, dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def yt(request: Request, id: str):
    # Sanitize id parameter to prevent NoSQL injection
    id = sanitize_query_param(id, "session ID")

    data = await get_cached_transcription(id)
    # Note: This might overwrite stream_start_time in the display data, but not cache
    data["stream_start_time"] = await get_youtube_start_time(id) 
    return templates.TemplateResponse("yt.html", {"request": request, "id": id, "data": data})

@app.get("/rt-demo", response_class=HTMLResponse, dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def rt_demo(request: Request):
    """The RT viewer driven by a client-side fake feed.

    Same template and same render path as /rt/{id}; only the event source
    differs (static/js/rt_demo.js). Touches neither Redis nor Mongo, so it
    works for demos and for eyeballing viewer changes with no live session.
    """
    return templates.TemplateResponse(
        "rt.html",
        {
            "request": request,
            "id": "demo",
            "data": {"stream_start_time": None, "transcriptions": []},
            "language_maps": {},
            "demo": True,
        },
    )

@app.get("/rt/{id}", response_class=HTMLResponse, dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def rt(request: Request, id: str):
    # Sanitize id parameter to prevent NoSQL injection
    id = sanitize_query_param(id, "session ID")

    data = await get_cached_transcription(id)
    if not data:
        data = {
            "stream_start_time": None,
            "transcriptions": []
        }
    cleared_at = await _get_viewers_cleared_at(id)
    sliced_data = data.copy()
    sliced_data["transcriptions"] = [
        seg for seg in (sliced_data.get("transcriptions") or [])
        if (seg.get("start_time") or 0) >= cleared_at
    ][-50:]
    if isinstance(sliced_data.get("partial"), dict) and (sliced_data["partial"].get("start_time") or 0) < cleared_at:
        sliced_data.pop("partial", None)
    # Per-language replacement maps applied client-side at render time so rules
    # added mid-session also reflow lines already on screen (see rt.html).
    from .translation_service import get_language_maps
    language_maps = await get_language_maps(redis_client, id)
    logger.debug(
        "rt_view sid_hash=%s segment_count=%s",
        _hash_token(id),
        len(sliced_data["transcriptions"]),
    )
    # Set by /panel/{sid} when it sent a signed-out visitor here; shown once.
    owner_login = request.session.pop("panel_login_sid", None) == id
    return templates.TemplateResponse(
        "rt.html",
        {"request": request, "id": id, "data": sliced_data, "language_maps": language_maps,
         "owner_login": owner_login},
    )
  
@app.get("/panel/{sid}", response_class=HTMLResponse, dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def panel(request: Request, sid: str):
    # Sanitize sid parameter to prevent NoSQL injection
    sid = sanitize_query_param(sid, "session ID")

    user_uid = request.session.get("user_uid") or str(uuid.uuid4())
    request.session["user_uid"] = user_uid

    now = datetime.now(timezone.utc)
    ADMIN_TIMEOUT = 30

    current_email = _get_session_email(request)
    room = await rooms_collection.find_one({"sid": sid})
    if not room:
        # Opening a missing room's panel creates it, so it needs a signed-in
        # owner; the room is owned by its creator from the insert on.
        if not current_email:
            return RedirectResponse(url=f"/login?next={quote(f'/panel/{sid}')}", status_code=302)
        from pymongo.errors import DuplicateKeyError
        room = {
            "sid": sid,
            "secret_key": None,
            "admin_uid": None,
            "admin_email": current_email,
            "admin_last_heartbeat": None,
            "created_at": now,
            "extra": {},
        }
        try:
            await rooms_collection.insert_one(dict(room))
        except DuplicateKeyError:
            # Another request created it first: ownership below, not who
            # inserted first, decides whether this caller gets the panel.
            room = await rooms_collection.find_one({"sid": sid})
            if not room:
                raise HTTPException(status_code=409, detail="Session changed, please retry.")
        else:
            await _invalidate_owner_override_cache(sid)

    owner_email = await _get_room_owner_email(room)
    if not await _may_open_panel(request, room, owner_email):
        if not current_email:
            # rt.html offers a sign-in link back here, once; kept out of the URL so
            # it never leaks into a viewer link someone copies and shares.
            request.session["panel_login_sid"] = sid
        query = request.url.query
        viewer_url = f"/rt/{quote(sid, safe='')}" + (f"?{query}" if query else "")
        return RedirectResponse(url=viewer_url, status_code=302)

    admin_uid = room.get("admin_uid")
    admin_key = room.get("secret_key")

    if admin_uid and admin_key:
        last_heartbeat = room.get("admin_last_heartbeat")
        if last_heartbeat and last_heartbeat.tzinfo is None:
            last_heartbeat = last_heartbeat.replace(tzinfo=timezone.utc)
        admin_expired = not last_heartbeat or (now - last_heartbeat).total_seconds() > ADMIN_TIMEOUT

        if admin_expired:
            # Lock expired — clear the lock but preserve ownership.
            await rooms_collection.update_one(
                {"sid": sid},
                {"$set": {"secret_key": None, "admin_last_heartbeat": None, "updated_at": now}}
            )
            admin_key = None
        else:
            # Active lock — caller is already authorized as owner/co-owner above.
            # Share the existing secret_key with this caller so they can call
            # settings APIs and stay in sync with the active admin. The lock
            # itself stays single (admin_uid is unchanged); both users sharing
            # the key just means either can heartbeat.
            request.session["secret_key"] = admin_key
            await rooms_collection.update_one(
                {"sid": sid},
                {"$set": {"admin_last_heartbeat": now, "updated_at": now}}
            )

    if not admin_uid or not admin_key:
        session_secret_key = str(uuid.uuid4())
        # Only seed admin_email when the room has no primary owner yet — a
        # co-owner reclaiming an expired lock must NOT overwrite the owner. A
        # legacy room resolved through admin_uid keeps that owner, persisted
        # before admin_uid is handed to this lock holder.
        update_fields: dict = {
            "secret_key": session_secret_key,
            "admin_uid": user_uid,
            "admin_last_heartbeat": now,
            "updated_at": now,
        }
        room_filter: dict = {"sid": sid}
        if not room.get("admin_email"):
            update_fields["admin_email"] = owner_email or current_email
            room_filter["admin_email"] = {"$in": [None, ""]}
        result = await rooms_collection.update_one(room_filter, {"$set": update_fields})
        if "admin_email" in update_fields:
            if not result.matched_count:
                # Someone else claimed the unowned room since it was read; decide
                # again against its new owner.
                return await panel(request, sid)
            await _invalidate_owner_override_cache(sid)
        request.session["secret_key"] = session_secret_key
        user_secret_key = session_secret_key
        # Reflect the in-memory room dict so the template sees the updated owner.
        room.update(update_fields)
    else:
        # Reached only with the lock still active, which the branch above just
        # handed to this caller — no need to read it back out of the session.
        user_secret_key = admin_key

    owner_email = await _get_room_owner_email(room)
    is_primary_owner = bool(
        owner_email and current_email and current_email.lower() == owner_email.lower()
    )
    is_realtime_enabled = await is_realtime_authorized(request.session)
    response = templates.TemplateResponse("panel.html", {
        "request": request,
        "sid": sid,
        "user_secret_key": user_secret_key,
        "is_realtime_enabled": is_realtime_enabled,
        "email": current_email,
        "is_primary_owner": is_primary_owner,
    })
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response

@app.post("/heartbeat/{sid}", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def heartbeat(request: Request, sid: str):
    """Update admin heartbeat to maintain session lock"""
    sid = sanitize_query_param(sid, "session ID")
    # Heartbeat refreshes the single-holder lock, so it stays gated on the
    # lock's secret_key (not mere ownership) — only the active panel holds it.
    room = await _verify_session_lock_holder(request, sid)
    viewer_count = await _viewer_presence_op(sid, label="viewer count heartbeat")
    response: dict = {"status": "ok", "viewer_count": viewer_count}
    scribe_manager = active_scribe_managers.get(sid)
    if scribe_manager and scribe_manager.is_running:
        # Refresh the TTL so an active session is never evicted mid-recording.
        active_scribe_managers[sid] = scribe_manager
    translation_manager = active_translation_managers.get(sid)
    if translation_manager:
        # Refresh translation manager TTL alongside scribe manager to prevent
        # the 60s default expiry from evicting it mid-commit and silently
        # dropping committed translations.
        active_translation_managers[sid] = translation_manager
    # One critical section per session: the absolutes written to the room and the
    # delta written to the daily rollup must describe the same snapshot, and a
    # stale absolute must never land on top of a newer one.
    async with _get_or_create_lock(_usage_flush_locks, sid):
        now = datetime.now(timezone.utc)
        update = {"admin_last_heartbeat": now, "updated_at": now}
        if scribe_manager and scribe_manager.audio_bytes_total > 0:
            audio_fields = scribe_manager.get_usage_stats()
            update.update(audio_fields)
            response.update(audio_fields)
            # Split the same audio into the owner's per-day rollup. The room keeps
            # absolutes, so the two writes stay consistent: summing a room's daily
            # rows reproduces the room's counters.
            delta = scribe_manager.flush_usage_delta()
            if delta and not await _record_room_usage(room, delta, now):
                # The rollup did not take it and the room only stores absolutes,
                # so nothing would ever bill this audio again: un-reserve it and
                # let the next heartbeat retry.
                scribe_manager.rollback_usage_delta(delta)
        await rooms_collection.update_one({"sid": sid}, {"$set": update})
    # After the lock refresh: a slow users write must not delay renewal past ADMIN_TIMEOUT.
    await _touch_last_active(request.session.get("email"))
    return response

@app.delete("/api/sessions/{sid}", dependencies=[Depends(RateLimiter(times=100, seconds=10, identifier=_identifier))])
async def delete_session(request: Request, sid: str):
    """Release session ownership, removing it from the owner's My Sessions list.
    Once deleted, anyone can claim the session again. Primary owner only —
    co-owners cannot release the session out from under the owner."""
    sid = sanitize_query_param(sid, "session ID")
    _, room = await _require_session_primary_owner(request, sid)
    # Bill whatever the outgoing owner streamed since the last heartbeat and drop
    # the live manager before the room loses its owner — the next claimant must
    # not inherit its counters.
    await _release_session_usage(sid, room)
    await rooms_collection.update_one(
        {"sid": sid},
        {"$set": {
            "admin_uid": None,
            "admin_email": None,
            "secret_key": None,
            "admin_last_heartbeat": None,
            "co_owner_emails": [],
            "viewers_cleared_at": None,
            "updated_at": datetime.now(timezone.utc),
        }}
    )
    await _invalidate_owner_override_cache(sid)
    await _invalidate_session_cache([sid], ["viewers_cleared_at"])
    return {"status": "deleted"}

# Socket.IO Event Handlers
async def _auto_rejoin_from_auth(socket_id, auth) -> dict:
    """Pre-verify a panel socket from the `auth` payload supplied to `io()`.

    Returns the initial session dict to save. When the auth payload carries a
    valid (session_id, secret_key), the socket is marked verified and joined
    to its room immediately, so events fired before the frontend's explicit
    `join_session` round-trip don't race and see verified=False on reconnect.
    Without valid auth, returns an unverified session (viewers, fresh tabs).
    """
    session_data: dict = {'verified': False}
    if not isinstance(auth, dict):
        return session_data
    session_id = auth.get('session_id')
    api_key = auth.get('api_key')
    secret_key = auth.get('secret_key')

    # API-key clients (external transcribe/realtime senders) may not know the
    # room yet at connect time; stash the key so join_session can authorize it.
    if looks_like_api_key(api_key):
        session_data['api_key'] = api_key
        session_data['auth_via'] = 'api_key'
        if isinstance(session_id, str) and await _authorize_api_key_socket(socket_id, session_data, api_key, session_id):
            await sio.enter_room(socket_id, session_id)
            logger.info(
                "connect auto_rejoin_apikey sid_hash=%s socket_hash=%s",
                _hash_token(session_id), _hash_token(socket_id),
            )
        return session_data

    if not isinstance(session_id, str) or not isinstance(secret_key, str):
        return session_data
    sid_ok, _ = validate_query_param(session_id, "session_id")
    key_ok, _ = validate_query_param(secret_key, "secret_key")
    if not sid_ok or not key_ok:
        return session_data
    room = await rooms_collection.find_one({"sid": session_id, "secret_key": secret_key})
    if not room:
        logger.warning(
            "connect auto_rejoin_failed sid_hash=%s socket_hash=%s",
            _hash_token(session_id),
            _hash_token(socket_id),
        )
        return session_data
    session_data.update({
        'verified': True,
        'secret_key': secret_key,
        'session_id': session_id,
        'email': await _get_room_owner_email(room),
    })
    await sio.enter_room(socket_id, session_id)
    logger.info(
        "connect auto_rejoin sid_hash=%s socket_hash=%s",
        _hash_token(session_id),
        _hash_token(socket_id),
    )
    return session_data


_SESSION_COOKIE_MAX_AGE = 14 * 24 * 3600  # SessionMiddleware's default max_age


async def _socket_account(environ, auth) -> str:
    """The account behind a socket handshake, for the per-account cap: the
    signed-in user from the Starlette session cookie (decoded the way
    SessionMiddleware does), else the owner of an API key in `auth`. "" when
    neither resolves, which counts toward the anonymous cap."""
    try:
        morsel = SimpleCookie(environ.get("HTTP_COOKIE", "")).get("session")
        if morsel is not None:
            signer = itsdangerous.TimestampSigner(str(SETTINGS["SECRET_KEY"]))
            data = signer.unsign(morsel.value.encode("utf-8"), max_age=_SESSION_COOKIE_MAX_AGE)
            uid = json.loads(base64.b64decode(data)).get("user_uid")
            if isinstance(uid, str) and uid:
                return uid
    except Exception:
        pass
    try:
        api_key = auth.get("api_key") if isinstance(auth, dict) else None
        if looks_like_api_key(api_key):
            user = await _user_from_api_key(api_key)
            if user:
                return str(user.get("user_uid") or user.get("email") or "")
    except Exception as e:
        log_exception(logger, e, "Socket account lookup failed")
    return ""


def _refuse_connection() -> None:
    raise socketio.exceptions.ConnectionRefusedError(
        "Too many connections, try again later", {"code": "rate_limited"}
    )


async def _enforce_join_deadline(socket_id: str) -> None:
    """Disconnect a socket that has not joined a session in time, so idle
    handshakes cannot pin connection slots."""
    await asyncio.sleep(_JOIN_DEADLINE_SECS)
    # Unregistered first, so the disconnect handler below never cancels this task.
    _join_deadline_tasks.pop(socket_id, None)
    try:
        session = await sio.get_session(socket_id)
    except KeyError:
        return
    if not session.get("session_id"):
        logger.info("socket_join_deadline socket_hash=%s", _hash_token(socket_id))
        await sio.disconnect(socket_id)


def _cancel_join_deadline(socket_id: str) -> None:
    task = _join_deadline_tasks.pop(socket_id, None)
    if task is not None:
        task.cancel()


@sio.event
async def connect(socket_id, environ, auth):
    """Handle client connection.

    If `auth` includes a valid {session_id, secret_key}, the socket is
    pre-verified and joined to its room before any other event can arrive.
    The frontend still emits `join_session` as the canonical handshake
    (it's idempotent and triggers the joined_session UI update). A socket
    that has not joined within _JOIN_DEADLINE_SECS is disconnected.
    """
    if _shutting_down:
        raise socketio.exceptions.ConnectionRefusedError(
            "Server restarting, try again later", {"code": "service_restart"}
        )
    # engineio fills REMOTE_ADDR with a constant; the ASGI scope has the real
    # (proxy-resolved) client.
    network = client_network(((environ.get("asgi.scope") or {}).get("client") or [None])[0])
    if not _socket_upgrade_limiter.check(network):
        logger.warning("connect rate_limited network_hash=%s", _hash_token(network))
        _refuse_connection()
    account = await _socket_account(environ, auth)
    if not _operator_sockets.acquire(network, account):
        logger.warning("connect socket_cap network_hash=%s", _hash_token(network))
        _refuse_connection()
    _socket_slots[socket_id] = (network, account)
    try:
        session_data = await _auto_rejoin_from_auth(socket_id, auth)
        await sio.save_session(socket_id, session_data)
        logger.info(
            "client_connected socket_hash=%s verified=%s",
            _hash_token(socket_id),
            session_data['verified'],
        )
        await sio.emit('connected', {'status': 'connected', 'client_id': socket_id}, to=socket_id)
        if not session_data.get('session_id'):
            _join_deadline_tasks[socket_id] = asyncio.create_task(_enforce_join_deadline(socket_id))
    except BaseException:
        # A failed connect never gets a disconnect event, so free the slot here.
        _operator_sockets.release(network, account)
        _socket_slots.pop(socket_id, None)
        raise

@sio.event
async def time_sync(socket_id, data):
    """NTP-style clock handshake.

    Latency displays subtract a server-generated end_time from the viewer's
    local clock, so any skew between the browser and the (NTP-synced) server
    leaks directly into the number. The client times its own t0/rtt locally;
    we just return the server time t1 as an ack, from which the client derives
    offset = t1 - (t0 + rtt/2) to correct its own clock.
    """
    return {"t1": time.time() * 1000}

@sio.event
async def disconnect(socket_id):
    """Handle client disconnection"""
    _socket_limiter.cleanup(socket_id)
    slot = _socket_slots.pop(socket_id, None)
    if slot is not None:
        _operator_sockets.release(*slot)
    _cancel_join_deadline(socket_id)
    logger.info("client_disconnected socket_hash=%s", _hash_token(socket_id))
    # Admin lock is NOT cleared here: socket disconnect fires on page refresh
    # and transient network blips, not only on true tab-close. An abandoned lock is
    # reclaimed by the 30-second heartbeat timeout, evaluated on the next
    # /panel/{sid} load — see the heartbeat comment in templates/panel.html for why
    # that is the only cleanup path.

def _should_delete_partial(partial_json, commit_start: float) -> bool:
    """Whether a commit closing the segment at `commit_start` may clear the cached partial.

    Partials for the *next* segment are translated while the previous segment's
    commit is still in flight, so the commit can no longer clear the key blindly:
    the value sitting there may be the live caption line. A missing key needs no
    delete; an unreadable one is dropped so a corrupt value can't pin a stale
    partial for the rest of the session.
    """
    from .translation_service import segment_start

    if not partial_json:
        return False
    try:
        start = segment_start(json.loads(partial_json))
    except (AttributeError, TypeError, ValueError):
        return True
    return start is None or start <= commit_start


async def _process_transcription_update(session_id, sync_data):
    """Process a transcription update: cache, persist, broadcast. Hot path."""
    from .translation_service import carried_partial_result

    proc_start = time.perf_counter()
    redis_rtts = 0
    is_partial = sync_data.get("partial") is True

    list_key = f"transcription:{session_id}:list"
    meta_key = f"transcription:{session_id}:meta"
    partial_key = f"transcription:{session_id}:partial"

    manager = active_scribe_managers.get(session_id)
    yt_start_time = manager.yt_start_time if manager else await get_youtube_start_time(session_id)

    # Serialize the read-modify-write on partial_key per session so concurrent partials
    # (flow_only client vs scribe translation) and commits can't interleave across the
    # read->write await gap and stomp each other.
    async with _get_or_create_lock(_partial_rmw_locks, session_id):
        pipe = redis_client.pipeline()
        pipe.zrange(list_key, -1, -1)
        pipe.get(meta_key)
        pipe.get(partial_key)
        pipe.expire(list_key, TRANSCRIPTION_TTL)
        pipe.expire(meta_key, TRANSCRIPTION_TTL)
        try:
            last_json, meta_json, partial_json, *_ = await pipe.execute()
            redis_rtts += 1
        except Exception as e:
            log_exception(logger, e, "Redis pipeline error in _process_transcription_update (read)")
            last_json, meta_json, partial_json = [], None, None

        last_committed = json.loads(last_json[0]) if last_json else None
        stream_start_time = yt_start_time
        if not stream_start_time and meta_json:
            try:
                stream_start_time = json.loads(meta_json).get("stream_start_time")
            except (TypeError, ValueError):
                pass

        if is_partial:
            if last_committed and sync_data["start_time"] < last_committed["start_time"]:
                logger.debug(
                    "skip_older_partial sid_hash=%s incoming_start=%s last_committed_start=%s",
                    _hash_token(session_id),
                    sync_data.get("start_time"),
                    last_committed.get("start_time"),
                )
                return

            if sync_data.get("flow_only"):
                # Flow-only partials carry source text only: they keep the flow moving
                # between translated partials. Two rules make that safe —
                #  - inherit the cached partial's translation so viewers keep the line
                #    they have (carried_partial_result drops an older segment's);
                #  - never write partial_key, so it keeps holding the last *translated*
                #    partial, which is what the translator reads back as context.
                # `corrected` is deliberately not inherited: consumers fall back to the
                # new `text`, which is the whole point of the update.
                cached_partial = None
                if partial_json:
                    try:
                        cached_partial = json.loads(partial_json)
                    except (TypeError, ValueError):
                        pass
                translated = carried_partial_result(cached_partial, sync_data).get("translated")
                sync_data["result"] = {"translated": translated} if translated else {}
            else:
                try:
                    await redis_client.setex(partial_key, TRANSCRIPTION_TTL, json.dumps(sync_data))
                    redis_rtts += 1
                except Exception as e:
                    # Redis is a cache on this path. Keep the live broadcast moving
                    # instead of failing the caption delivery.
                    log_exception(
                        logger,
                        e,
                        "Redis partial write error in _process_transcription_update",
                    )
        else:
            pipe = redis_client.pipeline()
            pipe.zadd(list_key, {json.dumps(sync_data): sync_data["start_time"]})
            pipe.zremrangebyrank(list_key, 0, -(TRANSCRIPTION_ZSET_MAX + 1))
            pipe.expire(list_key, TRANSCRIPTION_TTL)
            # Skip meta write when we have no stream_start_time so a transient read
            # failure (which zeroes stream_start_time) doesn't stomp good meta.
            if stream_start_time is not None:
                pipe.setex(meta_key, TRANSCRIPTION_TTL, json.dumps({"stream_start_time": stream_start_time}))
            # partial_json was read in this same critical section, so comparing against
            # it and deleting here is race-free — this lock exists for exactly that.
            if _should_delete_partial(partial_json, sync_data["start_time"]):
                pipe.delete(partial_key)
            try:
                await pipe.execute()
                redis_rtts += 1
            except Exception as e:
                log_exception(logger, e, "Redis pipeline error in _process_transcription_update (write)")

            accepted = segment_write_queue.enqueue(session_id, sync_data, stream_start_time)
            if not accepted:
                logger.warning(
                    "segment_write_queue dropped incoming segment sid_hash=%s start=%s",
                    _hash_token(session_id),
                    sync_data.get("start_time"),
                )

    payload = sync_data.copy()

    proc_elapsed_ms = (time.perf_counter() - proc_start) * 1000

    async def _emit_now(p):
        latency = datetime.now(timezone.utc).timestamp() - sync_data['end_time']
        logger.info(
            "sync_update sid_hash=%s start=%s end=%s partial=%s latency=%.3fs redis_rtts=%s proc_ms=%.1f",
            _hash_token(session_id),
            sync_data.get("start_time"),
            sync_data.get("end_time"),
            is_partial,
            latency,
            redis_rtts,
            proc_elapsed_ms,
        )
        await sio.emit('transcription_update', p, room=session_id)
        if not (p.get("partial") is True and p.get("flow_only")):
            await _publish_transcription_update(session_id, p)

    async def _emit_partial(p):
        # Mark before awaiting I/O so concurrent updates observe the open window.
        _partial_last_emit_started[session_id] = time.monotonic()
        await _emit_now(p)

    if is_partial:
        # A newer partial supersedes whatever is still pending for this session.
        existing = _partial_debounce_tasks.pop(session_id, None)
        if existing and not existing.done():
            existing.cancel()

        last_emit = _partial_last_emit_started.get(session_id)
        if last_emit is None or (time.monotonic() - last_emit) >= _PARTIAL_DEBOUNCE_WINDOW:
            await _emit_partial(payload)
        else:
            async def _debounced(p):
                try:
                    await asyncio.sleep(_PARTIAL_DEBOUNCE_WINDOW)
                    await _emit_partial(p)
                finally:
                    # Do not let a cancelled task remove its replacement.
                    if _partial_debounce_tasks.get(session_id) is asyncio.current_task():
                        _partial_debounce_tasks.pop(session_id, None)

            _partial_debounce_tasks[session_id] = asyncio.create_task(_debounced(payload))
    else:
        # Committed segments broadcast immediately; cancel any pending partial debounce.
        existing = _partial_debounce_tasks.pop(session_id, None)
        if existing and not existing.done():
            existing.cancel()
        # The next partial belongs to a new segment and starts a fresh window.
        _partial_last_emit_started.pop(session_id, None)
        await _emit_now(payload)
    
@sio.event
async def sync(socket_id, data):
    """Handle WebSocket sync events"""
    if not _socket_limiter.check(socket_id, 'sync', 20, 1.0):
        return

    ok, schema_err = validate_sync_payload(data)
    if not ok:
        logger.warning("sync invalid_payload socket_hash=%s err=%s", _hash_token(socket_id), schema_err)
        await _emit_socket_error(socket_id, 'invalid_payload', schema_err)
        return

    session = await sio.get_session(socket_id)
    session_id = data['id']

    # Validate session_id against the stricter identifier rules (alnum/_/-).
    is_valid, error_msg = validate_query_param(session_id, "session ID")
    if not is_valid:
        await _emit_socket_error(socket_id, 'invalid_payload', error_msg)
        return

    # Only the session this socket joined; credentials in the payload cannot
    # open a second room.
    if session.get('session_id') != session_id:
        await _emit_unauthorized(socket_id)
        return

    secret_key = data.get('secret_key') or session.get('secret_key')
    if not await _verify_socket_credentials(socket_id, session, secret_key, session_id, api_key=data.get('api_key')):
        return

    sync_data = data.copy()
    sync_data.pop("id", None)
    await _process_transcription_update(session_id, sync_data)
    await _touch_socket_actor(session)

@sio.event
async def join_session(socket_id, data):
    """Handle an authenticated panel joining a session room."""
    if not _socket_limiter.check(socket_id, 'join_session', 5, 10.0):
        await _emit_socket_error(socket_id, 'rate_limited', 'Rate limit exceeded')
        return
    session_id = data.get('session_id')
    secret_key = data.get('secret_key')
    api_key = data.get('api_key')
    if not session_id or not (secret_key or api_key):
        await _emit_unauthorized(socket_id)
        return
    is_valid, error_msg = validate_query_param(session_id, "session ID")
    if not is_valid:
        await _emit_socket_error(socket_id, 'invalid_payload', error_msg)
        return

    session = await sio.get_session(socket_id)

    # API-key path: authorize by key + room ownership, then join.
    if api_key or session.get('auth_via') == 'api_key':
        try:
            authorized = await _authorize_api_key_socket(socket_id, session, api_key, session_id)
        except Exception as e:
            log_exception(logger, e, "join_session api_key verification lookup failed")
            await _emit_socket_error(socket_id, 'service_unavailable', 'Credentials could not be verified — please retry')
            await sio.disconnect(socket_id)
            return
        if not authorized:
            logger.warning(
                "join_session apikey_unauthorized sid_hash=%s socket_hash=%s",
                _hash_token(session_id), _hash_token(socket_id),
            )
            await _emit_unauthorized(socket_id)
            return
        await sio.enter_room(socket_id, session_id)
        viewer_count = await _viewer_presence_op(session_id, label="viewer count")
        await _emit_joined_session(socket_id, session_id, viewer_count)
        await _emit_viewer_count(session_id, viewer_count)
        _cancel_join_deadline(socket_id)
        # After joined_session, which repaints the client's indicator from scratch.
        await _replay_scribe_status(socket_id, session_id)
        logger.info(
            "join_session apikey_verified sid_hash=%s owner_email=%s socket_hash=%s",
            _hash_token(session_id), _mask_email(session.get("email")), _hash_token(socket_id),
        )
        return

    try:
        verified = await verify_socket_auth(socket_id, session_id, secret_key)
        room = await rooms_collection.find_one({"sid": session_id, "secret_key": secret_key}) if verified else None
        owner_email = await _get_room_owner_email(room) if room else None
    except Exception as e:
        log_exception(logger, e, "join_session credential lookup failed")
        await _emit_socket_error(socket_id, 'service_unavailable', 'Credentials could not be verified — please retry')
        await sio.disconnect(socket_id)
        return

    if not verified or not room:
        logger.warning(
            "join_session authentication_failed sid_hash=%s socket_hash=%s",
            _hash_token(session_id),
            _hash_token(socket_id),
        )
        await _emit_unauthorized(socket_id)
        return

    session['secret_key'] = secret_key
    session['verified'] = True
    session['session_id'] = session_id
    session['email'] = owner_email
    await sio.save_session(socket_id, session)
    await sio.enter_room(socket_id, session_id)
    logger.info(
        "join_session verified sid_hash=%s owner_email=%s socket_hash=%s",
        _hash_token(session_id),
        _mask_email(session.get("email")),
        _hash_token(socket_id),
    )
    viewer_count = await _viewer_presence_op(session_id, label="viewer count")
    await _emit_joined_session(socket_id, session_id, viewer_count)
    await _emit_viewer_count(session_id, viewer_count)
    _cancel_join_deadline(socket_id)
    # After joined_session, which repaints the client's indicator from scratch.
    await _replay_scribe_status(socket_id, session_id)

@sio.event
async def leave_session(socket_id, data):
    """Handle client leaving a session room"""
    session_id = data.get('session_id')
    if session_id:
        is_valid, error_msg = validate_query_param(session_id, "session ID")
        if not is_valid:
            await _emit_socket_error(socket_id, 'invalid_payload', error_msg)
            return
        await sio.leave_room(socket_id, session_id)
        session = await sio.get_session(socket_id)
        if session.get('session_id') == session_id:
            session.pop('session_id', None)
            session.pop('verified', None)
            await sio.save_session(socket_id, session)
        await sio.emit('left_session', {'session_id': session_id}, to=socket_id)
        logger.info(
            "leave_session sid_hash=%s socket_hash=%s",
            _hash_token(session_id),
            _hash_token(socket_id),
        )

async def on_translation_completed(session_id, sync_data):
    await _process_transcription_update(session_id, sync_data)

def on_scribe_transcription(session_id, transcription):
    """Submit a Scribe transcription to the per-session translation manager.

    Submission performs no I/O, so the provider receive loop stays responsive
    without creating one detached task per transcript.
    """
    manager = _get_or_create_translation_manager(session_id)
    manager.submit(session_id, transcription.copy(), redis_client)

@sio.event
async def realtime_connect(socket_id, data):
    """Handle client realtime_connect events"""
    session = await sio.get_session(socket_id)
    if not await _check_socket_already_verified(socket_id, session):
        return

    rooms = sio.rooms(socket_id)
    session_id = next((r for r in rooms if r != socket_id), None)

    if await is_realtime_authorized(session, session_id):
        _get_or_create_translation_manager(session_id)


@sio.event
async def mic_on(socket_id, data):
    """Start the scribe session when the panel mic is turned on."""
    session = await sio.get_session(socket_id)
    if not await _check_socket_already_verified(socket_id, session):
        return
    rooms = sio.rooms(socket_id)
    session_id = next((r for r in rooms if r != socket_id), None)
    if session_id and await is_realtime_authorized(session, session_id):
        await _get_or_create_scribe_manager(session_id)


@sio.event
async def mic_off(socket_id, data):
    """Finalize the scribe session in the background when the panel mic is turned off."""
    session = await sio.get_session(socket_id)
    if not await _check_socket_already_verified(socket_id, session, silent=True):
        return
    rooms = sio.rooms(socket_id)
    session_id = next((r for r in rooms if r != socket_id), None)
    if not session_id:
        return
    manager: ScribeSessionManager | None = active_scribe_managers.pop(session_id, None)
    if manager:
        logger.info("mic_off finalizing_scribe sid_hash=%s", _hash_token(session_id))
        manager.mark_superseded()
        asyncio.create_task(_finalize_scribe_on_mic_off(session_id, manager))


@sio.event
async def force_commit(socket_id, data):
    """End the room's open segment where the operator pressed (on hearing the sentence
    end); see ScribeSessionManager.force_commit. No reply: the commit arrives as a
    normal transcription update."""
    if not _socket_limiter.check(socket_id, 'force_commit', 5, 1.0):
        return
    session = await sio.get_session(socket_id)
    if not await _check_socket_already_verified(socket_id, session):
        return
    rooms = sio.rooms(socket_id)
    session_id = next((r for r in rooms if r != socket_id), None)
    manager: ScribeSessionManager | None = active_scribe_managers.get(session_id) if session_id else None
    if manager:
        manager.force_commit()


@sio.event
async def audio_buffer_append(socket_id, data):
    """Handle client audio buffer append events"""
    if not _socket_limiter.check(socket_id, 'audio_buffer_append', 30, 1.0):
        return

    ok, schema_err = validate_audio_buffer_append_payload(data)
    if not ok:
        logger.warning("audio_buffer_append invalid_payload socket_hash=%s err=%s", _hash_token(socket_id), schema_err)
        await _emit_socket_error(socket_id, 'invalid_payload', schema_err)
        return

    session = await sio.get_session(socket_id)

    session_id = session.get('session_id')

    if not session_id:
        logger.debug("audio_buffer_append no_session socket_hash=%s", _hash_token(socket_id))
        return

    # On every chunk after the first, skip all auth awaits: realtime_authorized
    # being True already implies verified is True (set together on first chunk).
    if not session.get('realtime_authorized'):
        secret_key = session.get('secret_key') or data.get('secret_key')
        if not await _verify_socket_credentials(socket_id, session, secret_key, session_id, api_key=data.get('api_key')):
            return
        if not await is_realtime_authorized(session, session_id):
            await _emit_socket_error(socket_id, 'realtime_token_required', 'Unauthorized: realtime token required')
            return
        session['realtime_authorized'] = True
        await sio.save_session(socket_id, session)

    base64_audio = data["audio"]

    manager = active_scribe_managers.get(session_id)
    if not manager or not manager.is_running:
        manager = await _get_or_create_scribe_manager(session_id)
    else:
        # Refresh TTL so a session with continuous audio is never evicted mid-stream.
        # cachetools' .get() does not reset TTL — only __setitem__ does.
        active_scribe_managers[session_id] = manager
        translation_manager = active_translation_managers.get(session_id)
        if translation_manager:
            active_translation_managers[session_id] = translation_manager
    # On first audio chunk of a new manager instance, restore previously saved usage from DB
    # so counts survive page refreshes. Flag is set before the await to prevent double-restore.
    if not manager._usage_restored:
        manager._usage_restored = True
        room_usage = await rooms_collection.find_one(
            {"sid": session_id}, {"_id": 0, "audio_bytes": 1, "audio_chunks": 1}
        )
        if room_usage and room_usage.get("audio_bytes"):
            manager.restore_usage(room_usage["audio_bytes"], room_usage.get("audio_chunks", 0))
    await manager.push_audio(base64_audio)
    # After the enqueue: the (rare) activity write must not let later chunks,
    # dispatched as concurrent tasks, overtake this one in the audio queue.
    # Long-lived broadcasters skip re-auth per chunk, so it is recorded here.
    await _touch_socket_actor(session)
    
