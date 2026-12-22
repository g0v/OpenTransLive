# This file is part of g0v/OpenTransLive.
# Copyright (c) 2025 Sean Gau <rrtw0627@gmail.com>
# Licensed under the GNU AGPL v3.0
# See LICENSE for details.
"""Streaming speech-to-text sessions.

`ScribeSessionManager` holds everything that is the same whatever transcribes the
audio — the reconnect loop, the segment/partial/commit state machine, the idle and
stall watchdogs, usage counting and the panel status — and leaves four hooks for the
provider: how to open the socket, what to hand it after it opens, how to frame an
audio chunk, and how to read a server message. `ElevenLabsScribeManager` and
`GeminiScribeManager` below fill those in.

"Scribe" is ElevenLabs' product name but it is also what this project has called the
transcription session since before there was a second provider — in Redis keys, the
`scribe_status` socket event and the /scribe-language endpoint. Renaming it would
break those wire contracts for nothing, so it stays the generic term here.
"""
import asyncio
import base64
import json
import math
import random
import re
import time
import unicodedata
import tiktoken
from urllib.parse import urlencode
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK
from datetime import datetime, timezone
from .config import REALTIME_SETTINGS, SCRIBE_SETTINGS
from .logger_config import setup_logger, log_exception
from .text_script import (approx_word_count, clean_transcript, dominant_script,
                          ends_sentence, should_force_traditional, to_taiwan_traditional)

logger = setup_logger(__name__)
encoding = tiktoken.get_encoding("o200k_base")

# No retry ceiling on purpose: as long as audio keeps arriving we keep trying to
# reconnect, because a session that silently stops transcribing mid-stream is worse
# than a long gap. Attempts back off at a configured rate, and only a connection
# that proves healthy clears the backoff.
_RECONNECT_BASE_DELAY = SCRIBE_SETTINGS["RECONNECT_BASE_DELAY_SECS"]
_RECONNECT_MAX_DELAY = SCRIBE_SETTINGS["RECONNECT_MAX_DELAY_SECS"]
_RECONNECT_JITTER_RATIO = SCRIBE_SETTINGS["RECONNECT_JITTER_RATIO"]
_MAX_BACKOFF_SHIFT = max(
    0, math.ceil(math.log2(_RECONNECT_MAX_DELAY / _RECONNECT_BASE_DELAY))
)
_STATUS_ALERT_ATTEMPT = SCRIBE_SETTINGS["STATUS_ALERT_ATTEMPT"]
_HEALTHY_CONNECTION_SECS = SCRIBE_SETTINGS["HEALTHY_CONNECTION_SECS"]
_WS_PING_INTERVAL = SCRIBE_SETTINGS["WEBSOCKET_PING_INTERVAL_SECS"]
_WS_PING_TIMEOUT = SCRIBE_SETTINGS["WEBSOCKET_PING_TIMEOUT_SECS"]
_RECV_POLL_INTERVAL = SCRIBE_SETTINGS["RECEIVE_POLL_INTERVAL_SECS"]
_OUTPUT_STALL_TIMEOUT = SCRIBE_SETTINGS["OUTPUT_STALL_TIMEOUT_SECS"]
_SEGMENT_START_OFFSET = SCRIBE_SETTINGS["SEGMENT_START_OFFSET_SECS"]
_IDLE_TIMEOUT_SECS = SCRIBE_SETTINGS["IDLE_TIMEOUT_SECS"]
_IDLE_CHECK_INTERVAL = SCRIBE_SETTINGS["IDLE_CHECK_INTERVAL_SECS"]
_MAX_SESSION_SECS = SCRIBE_SETTINGS["MAX_SESSION_SECS"]
_MAX_PARTIAL_TOKENS = SCRIBE_SETTINGS["MAX_PARTIAL_TOKENS"]
_SENTENCE_CUT_SECS = SCRIBE_SETTINGS["SENTENCE_CUT_SECS"]
_MAX_SEGMENT_SECS = SCRIBE_SETTINGS["MAX_SEGMENT_SECS"]
_MIN_COMMIT_WORDS = SCRIBE_SETTINGS["MIN_COMMIT_WORDS"]
_COMMIT_TIMEOUT_SECS = SCRIBE_SETTINGS["COMMIT_TIMEOUT_SECS"]
_MIN_ALPHABETIC_TRANSCRIPT_CHARS = SCRIBE_SETTINGS["MIN_ALPHABETIC_TRANSCRIPT_CHARS"]
_HALLUCINATION_MIN_TRANSCRIPT_CHARS = SCRIBE_SETTINGS["HALLUCINATION_MIN_TRANSCRIPT_CHARS"]
_HALLUCINATION_MIN_REPETITIONS = SCRIBE_SETTINGS["HALLUCINATION_MIN_REPETITIONS"]
_HALLUCINATION_MAX_UNIT_CHARS = SCRIBE_SETTINGS["HALLUCINATION_MAX_UNIT_CHARS"]

# Fixed wire format shared by both providers; unlike the operational thresholds
# above, changing these requires changing the provider protocol too.
_AUDIO_SAMPLE_RATE_HZ = 16000
_AUDIO_BYTES_PER_SAMPLE = 2
AUDIO_BYTES_PER_SEC = _AUDIO_SAMPLE_RATE_HZ * _AUDIO_BYTES_PER_SAMPLE
# How long finalize() gives the provider to answer speech already sent.
FINALIZE_TIMEOUT_SECS = 5.0
_FINALIZE_MARKER = object()
# 100 ms of silence that carries the commit flag when finalizing.
_FINALIZE_CHUNK = base64.b64encode(bytes(AUDIO_BYTES_PER_SEC // 10)).decode()
# How long force_commit() gives the provider to answer its commit request before
# the open segment is committed as it stands (a provider may ignore the request).
_FORCE_COMMIT_WAIT_SECS = 1.5
# A transcript repeating text force_commit() already committed is matched on a piece
# of that text's end, this many characters long, tried from its last characters back
# to this many characters before its end, and looked for in the transcript only
# within that many characters of where it sits in the committed text, so a reworded
# last word is skipped without matching the same words said again later.
_FORCED_ANCHOR_CHARS = 6
_FORCED_ANCHOR_SEARCH = 24


def _is_punct(ch: str) -> bool:
    return unicodedata.category(ch).startswith("P")


def _is_wide(ch: str) -> bool:
    """Chinese/Japanese text and full-width punctuation, which join without a space.
    Hangul is not one: Korean is written with spaces between words."""
    cp = ord(ch)
    return (0x3400 <= cp <= 0x4DBF or 0x4E00 <= cp <= 0x9FFF or 0xF900 <= cp <= 0xFAFF
            or 0x20000 <= cp <= 0x2FFFF          # Han
            or 0x3040 <= cp <= 0x30FF or 0x31F0 <= cp <= 0x31FF  # kana
            or 0x3000 <= cp <= 0x303F or 0xFF00 <= cp <= 0xFFEF)


def _is_unspaced(ch: str) -> bool:
    """Southeast Asian and Tibetan scripts, also written without spaces between words."""
    cp = ord(ch)
    return (0x0E00 <= cp <= 0x0EFF          # Thai, Lao
            or 0x0F00 <= cp <= 0x0FFF       # Tibetan
            or 0x1000 <= cp <= 0x109F       # Myanmar
            or 0x1780 <= cp <= 0x17FF)      # Khmer


def _is_word_char(ch: str) -> bool:
    """A letter or digit of a script that separates words with spaces."""
    return ch.isalnum() and not _is_wide(ch) and not _is_unspaced(ch)


def _match_key(text: str) -> tuple[str, list[int]] | None:
    """The comparable characters of `text` (no whitespace or punctuation, lower case,
    Taiwan Traditional) and, for each, the index in `text` just after it. None when
    script conversion changed the character count, which would break that mapping."""
    ends = [i + 1 for i, ch in enumerate(text) if not ch.isspace() and not _is_punct(ch)]
    key = "".join(ch.lower() for ch in to_taiwan_traditional(text)
                  if not ch.isspace() and not _is_punct(ch))
    return (key, ends) if len(key) == len(ends) else None


# A partial or final this much shorter than the interim it replaces (or whose head
# dropped at least that much of the interim while continuing its end) lost the
# turn's head rather than revised it. Interims shorter than the minimum are left
# alone: on a few words a legitimate re-recognition can easily halve the length.
_SHRUNK_RATIO = 0.5
_SHRUNK_MIN_INTERIM_WORDS = 6
_SHRUNK_PARTIAL_MAX_KEEPS = 3
_TRAILING_BOUNDARY_PUNCT = "。！？!?，、；,.;:…—- "


def _collapse_cjk_spaces(text: str) -> str:
    """Drop ASCII spaces providers insert between CJK characters."""
    return "".join(
        ch for i, ch in enumerate(text)
        if not (ch == " " and 0 < i < len(text) - 1
                and _is_wide(text[i - 1]) and _is_wide(text[i + 1]))
    )


def _append_tail(prev: str, raw_tail: str) -> str:
    """Append `raw_tail` onto `prev` without duplicating boundary punctuation."""
    if not any(not ch.isspace() and not _is_punct(ch) for ch in raw_tail):
        return prev
    base = prev.rstrip(_TRAILING_BOUNDARY_PUNCT)
    tail = _collapse_cjk_spaces(raw_tail.lstrip())
    if tail and _is_punct(tail[0]):
        return base + tail
    return _join_text(base, tail)


def keep_partial(prev: str, got: str) -> tuple[str, bool]:
    """Protect an open partial/final from a shrunk STT update.

    Returns ``(text, kept)`` where ``kept`` is True when ``prev`` was retained
    (possibly with ``got``'s new tail appended) and False when ``got`` is used
    as-is. Normal growing updates return before match-key conversion or LCS.
    """
    if not prev or not got:
        return got, False
    prev_words = approx_word_count(prev)
    if prev_words < _SHRUNK_MIN_INTERIM_WORDS:
        return got, False
    got_words = approx_word_count(got)
    if got_words >= prev_words:
        return got, False

    prev_matched = _match_key(prev)
    got_matched = _match_key(got)
    if prev_matched is None or got_matched is None or not prev_matched[0]:
        if got_words < prev_words * _SHRUNK_RATIO:
            return prev, True
        return got, False

    prev_key, _ = prev_matched
    got_key, got_ends = got_matched
    overlap_len = 0
    overlap_pos = -1
    for length in range(min(len(prev_key), len(got_key)), 1, -1):
        pos = got_key.find(prev_key[-length:])
        if pos >= 0:
            overlap_len = length
            overlap_pos = pos
            break

    valid_suffix_overlap = False
    if overlap_len >= 2:
        cut = got_ends[overlap_pos + overlap_len - 1]
        if approx_word_count(prev_key[-overlap_len:]) >= 0.8 and _word_start(got, cut) == cut:
            valid_suffix_overlap = True

    shrank = (
        got_words < prev_words * _SHRUNK_RATIO
        or (valid_suffix_overlap and overlap_pos == 0
            and len(prev_key) - overlap_len >= len(prev_key) * _SHRUNK_RATIO)
    )
    if not shrank:
        return got, False
    if valid_suffix_overlap and overlap_pos + overlap_len < len(got_key):
        return _append_tail(prev, got[cut:]), True
    return prev, True


def _committed_end(key: str, committed: str) -> int:
    """Position in `key` just after the committed text it repeats: the first
    occurrence, near where it sits in the committed text, of a piece of the committed
    end, tried from the very end backwards. 0 when none is found."""
    for back in range(min(_FORCED_ANCHOR_SEARCH, len(committed)) - _FORCED_ANCHOR_CHARS + 1):
        end = len(committed) - back
        start = end - _FORCED_ANCHOR_CHARS
        p = key.find(committed[start:end], max(0, start - _FORCED_ANCHOR_SEARCH),
                     end + _FORCED_ANCHOR_SEARCH)
        if p >= 0:
            return p + _FORCED_ANCHOR_CHARS
    return 0


def _word_start(text: str, i: int) -> int:
    """Move a cut at `text[i]` that falls inside a word of a space-separated script
    back to that word's start, so a fragment the committed text ended on ("to") is
    repeated whole ("tomorrow") instead of leaving its rest ("morrow"). In scripts
    written without spaces a word boundary is unknown, so the cut is kept."""
    def inside(j: int) -> bool:
        # An apostrophe joins a word only between letters ("don't").
        if _is_word_char(text[j]):
            return True
        return (text[j] in "'’" and 0 < j < len(text) - 1
                and _is_word_char(text[j - 1]) and _is_word_char(text[j + 1]))
    if not (0 < i < len(text) and inside(i - 1) and inside(i)):
        return i
    j = i
    while j > 0 and inside(j - 1):
        j -= 1
    return j


def _tidy_transcript(text: str) -> str:
    """Trim a transcript slice: separators at its start, spaces at both ends, and the
    spaces providers put between CJK characters."""
    i = 0
    while i < len(text) and (text[i].isspace() or _is_punct(text[i])):
        i += 1
    text = text[i:].strip()
    return _collapse_cjk_spaces(text)


def _prefix_or_anchor_end(key: str, prefix: str) -> int:
    """Locate `prefix` at the start of `key` (exact prefix, else via _committed_end)."""
    if not prefix:
        return 0
    if key.startswith(prefix):
        return len(prefix)
    return _committed_end(key, prefix)


def _strip_forced_head(transcript: str, forced_key: str) -> str:
    """Drop the head of `transcript` that repeats text force_commit() already
    committed (`forced_key` is its match key): an exact prefix, or else up to the last
    piece of its end found in the transcript, which tolerates a reworded word. A
    transcript that does not repeat it is returned as is."""
    matched = _match_key(transcript)
    if matched is None:
        return transcript
    key, ends = matched
    cut = _prefix_or_anchor_end(key, forced_key)
    if cut == 0:
        return transcript
    return _tidy_transcript(transcript[_word_start(transcript, ends[cut - 1]):])


def _join_text(a: str, b: str) -> str:
    """Concatenate two transcript fragments, omitting the space around CJK characters."""
    if not a:
        return b
    if not b:
        return a
    a = a.rstrip()
    b = b.lstrip()
    if not a or not b:
        return a or b
    if _is_wide(a[-1]) or _is_wide(b[0]):
        return a + b
    return a + " " + b


_SENTENCE_END_CHARS = frozenset("。！？!?")
_CLAUSE_ONLY_CHARS = frozenset("，、；")


def _clause_ends(s: str) -> list[tuple[int, int, bool]]:
    """Return (char_offset_after, match_key_len_before, is_sentence_end) for each
    sentence or clause end that already has spoken text after it."""
    last_word = -1
    for i in range(len(s) - 1, -1, -1):
        if not s[i].isspace() and not _is_punct(s[i]):
            last_word = i
            break
    if last_word < 0:
        return []
    ends: list[tuple[int, int, bool]] = []
    key = 0
    for i, ch in enumerate(s):
        if i >= last_word:
            break
        if not ch.isspace() and not _is_punct(ch):
            key += 1
            continue
        prev = s[i - 1] if i > 0 else ""
        spaced = s[i + 1].isspace()
        is_sentence = (
            ch in _SENTENCE_END_CHARS
            or (ch == "." and prev != "." and spaced)
        )
        if is_sentence or ch in _CLAUSE_ONLY_CHARS or (ch in (",", ";") and spaced):
            ends.append((i + 1, key, is_sentence))
    return ends


def _last_clause_end_mark(s: str) -> tuple[int, str | None]:
    """Return (match_key_len, match_key_prefix) for the last clause end in s."""
    ends = _clause_ends(s)
    if not ends:
        return 0, None
    at, key_pos, _ = ends[-1]
    matched = _match_key(s[:at])
    if matched is None:
        return key_pos, None
    return key_pos, matched[0]



class ScribeSessionManager:
    """Provider-agnostic transcription session. Subclass and fill in the hooks."""

    _BYTES_PER_SEC = AUDIO_BYTES_PER_SEC
    _LOG_INTERVAL_BYTES = (
        SCRIBE_SETTINGS["AUDIO_LOG_INTERVAL_SECS"] * AUDIO_BYTES_PER_SEC
    )
    _AUDIO_QUEUE_MAXSIZE = SCRIBE_SETTINGS["AUDIO_QUEUE_MAX_CHUNKS"]

    # ── Provider surface ──────────────────────────────────────────────────────
    PROVIDER = ""            # short id, matching the STT_PROVIDER setting
    API_KEY_SETTING = ""     # key in REALTIME_SETTINGS holding this provider's API key
    # Same as _OUTPUT_STALL_TIMEOUT but for the gaps between segments, where whether
    # anything arrives at all while nobody speaks is provider-specific. None means
    # "silence here is normal, don't watch for it".
    IDLE_OUTPUT_STALL_TIMEOUT: float | None = None
    # Recognition-biasing vocabulary limits as each provider documents them; None means
    # no documented limit. Terms beyond them are dropped, never truncated: a cut-off
    # term would bias the model toward a word nobody says.
    MAX_KEYTERMS: int | None = None
    MAX_KEYTERM_CHARS: int | None = None
    MAX_KEYTERMS_TOTAL_CHARS: int | None = None

    def _connect_target(self) -> tuple[str, dict]:
        """Return the (url, extra headers) this provider's socket is opened with."""
        raise NotImplementedError

    async def _handshake(self, ws) -> None:
        """Send whatever the provider needs before audio flows. Default: nothing."""

    async def _send_audio(self, ws, base64_audio: str, commit: bool) -> None:
        """Push one base64 PCM chunk. `commit` asks the server to close the current
        segment now (the partial has outgrown _MAX_PARTIAL_TOKENS)."""
        raise NotImplementedError

    def _parse_message(self, data: dict) -> tuple[str, bool] | None:
        """Turn one decoded server message into (text, is_partial), or None when it
        carries no transcript. Providers log their own errors here."""
        raise NotImplementedError

    def _is_turn_complete(self, data: dict) -> bool:
        """Whether this decoded server message closes the turn a commit asked for."""
        raise NotImplementedError

    def __init__(self, session_id, callback, language_code: str = "", partial_interval: float | None = None,
                 status_callback=None, keyterms=(), translate_languages=()):
        self.session_id = session_id
        # Optional async (session_id, status_dict) hook used to surface transcription
        # health to the panel. Always set so a missing-key start can report its failure.
        self.status_callback = status_callback
        self._status = None
        # The keys reported alongside that state (reason, attempt). Kept whole so the
        # replay path can forward exactly what the live broadcast sent, instead of
        # re-listing fields one at a time and silently dropping the rest.
        self._status_extra = {}
        # Initialize lifecycle state unconditionally so stop(), push_audio(), and usage
        # restoration stay safe even when start() rejects a missing provider API key.
        self.ws = None
        self.is_running = False
        self.audio_queue = asyncio.Queue(maxsize=self._AUDIO_QUEUE_MAXSIZE)
        self._stop_event = asyncio.Event()
        self.api_key = REALTIME_SETTINGS.get(self.API_KEY_SETTING, '')
        self.callback = callback
        self.language_code = language_code
        # The room's translation languages when the manager was built. ElevenLabs uses
        # them as secondary_languages next to a forced language; a later language edit
        # applies from the next manager, since it is only a recognition hint.
        self.translate_languages = list(translate_languages)
        # The provider's refusal message type ("auth_error", "quota_exceeded", …), set by
        # _parse_message when it refuses the session for good (credentials, quota, account
        # terms, invalid parameters); empty otherwise. Reconnecting would be refused the
        # same way, so start() stops instead and audio does not rebuild a refused manager
        # right away. Mic off/on or a provider/language change retries at once; with the
        # mic left on, the manager's cache eviction (5 min) lets the next chunk retry.
        self.rejected = ""
        self._keyterms_initialized = False
        self.keyterms: list[str] = []
        self.set_keyterms(keyterms)
        self.seg_start_time = None
        self.yt_start_time: float | None = None
        now = datetime.now(timezone.utc)
        self.last_partial_time = now
        self.last_partial_text = ""
        self._partial_keep_count = 0
        self.last_recv_mono = time.monotonic()  # last time any message arrived from Scribe
        self._connection_start_mono: float | None = None  # set on each successful ws connect
        self._intentional_restart = False  # set when we deliberately drop the ws to reconnect
        self.partial_interval = (
            partial_interval
            if partial_interval
            else SCRIBE_SETTINGS["PARTIAL_INTERVAL_SECS"]
        )
        self.should_commit = False
        # Prefix holding committed text from segments too short to stand alone.
        # Prepended to subsequent partials/commits so translation gets useful context.
        self.pending_commit_text = ""
        self._commit_timeout_task: asyncio.Task | None = None
        # force_commit(): the fallback that commits the open segment if the provider
        # does not answer in time, and the match key of the head of the provider's
        # current turn that fallback already committed (stripped from what follows).
        self._force_wait_task: asyncio.Task | None = None
        self._forced_key: str | None = None
        self._cap_wait: str | None = None
        self._cap_mark = 0
        self._cap_mark_key: str | None = None
        # Audio chunks that entered and left the queue (sent, dropped or drained), so
        # force_commit() can put the commit flag on the newest chunk queued at the click.
        self._audio_in = 0
        self._audio_out = 0
        self._commit_at_chunk: int | None = None
        # Usage tracking
        self.audio_bytes_total = 0
        self.audio_chunks = 0
        self._logged_at_bytes = 0
        self._usage_restored = False  # set to True after first DB restore attempt
        # Watermark of the counters already folded into the per-day usage rollup.
        # Deltas (not absolutes) are written there, so this must track exactly
        # what has been persisted, including restored values.
        self._usage_flushed_bytes = 0
        self._usage_flushed_chunks = 0
        # Set by finalize(): refuse new audio and let the provider answer what was sent.
        self._finalizing = False
        self._finalize_ws = None
        self._finalize_sent = False
        self._finalize_done = asyncio.Event()

    def restore_usage(self, audio_bytes: int, audio_chunks: int):
        """Restore usage counters from a previously saved DB value.

        Uses += so that any bytes already counted by concurrent push_audio calls
        during the async DB fetch are preserved rather than overwritten.
        """
        self.audio_bytes_total += audio_bytes
        self.audio_chunks += audio_chunks
        self._logged_at_bytes = self.audio_bytes_total
        # Restored bytes were already counted into the per-day rollup by the
        # heartbeat that persisted them; moving the watermark prevents a
        # page refresh from billing the same audio twice.
        self._usage_flushed_bytes += audio_bytes
        self._usage_flushed_chunks += audio_chunks

    def set_keyterms(self, terms) -> None:
        """Replace the biasing vocabulary. Both providers take it only when the socket
        opens, so it applies from the next connection; this deliberately does not
        reconnect, since a keyword edit is not worth a transcription gap.

        `terms` comes straight from stored JSON, so anything that is not a list of
        strings is skipped rather than allowed to break manager creation."""
        if not isinstance(terms, (list, tuple)):
            terms = ()
        kept: list[str] = []
        seen: set[str] = set()
        too_long = 0
        for term in terms:
            if not isinstance(term, str):
                continue
            term = term.strip()
            if not term or term in seen:
                continue
            if self.MAX_KEYTERM_CHARS is not None and len(term) > self.MAX_KEYTERM_CHARS:
                too_long += 1
                continue
            seen.add(term)
            kept.append(term)
        capped_count = 0
        if self.MAX_KEYTERMS is not None and len(kept) > self.MAX_KEYTERMS:
            capped_count = len(kept) - self.MAX_KEYTERMS
            kept = kept[:self.MAX_KEYTERMS]
        total_chars_dropped = 0
        if self.MAX_KEYTERMS_TOTAL_CHARS is not None:
            total = 0
            for i, term in enumerate(kept):
                total += len(term)
                if total > self.MAX_KEYTERMS_TOTAL_CHARS:
                    total_chars_dropped = len(kept) - i
                    kept = kept[:i]
                    break
        if self._keyterms_initialized and kept == self.keyterms:
            return
        if too_long:
            logger.warning(
                f"{self.PROVIDER}: {too_long} keyterm(s) over {self.MAX_KEYTERM_CHARS} "
                f"chars dropped for {self.session_id}"
            )
        if capped_count:
            logger.warning(
                f"{self.PROVIDER}: keyterms capped at {self.MAX_KEYTERMS} for "
                f"{self.session_id}; {capped_count} dropped"
            )
        if total_chars_dropped:
            logger.warning(
                f"{self.PROVIDER}: keyterms over {self.MAX_KEYTERMS_TOTAL_CHARS} "
                f"chars in total for {self.session_id}; {total_chars_dropped} dropped"
            )
        self.keyterms = kept
        self._keyterms_initialized = True

    def get_usage_stats(self) -> dict:
        """Return audio usage counters for this session."""
        return {
            "audio_bytes": self.audio_bytes_total,
            "audio_chunks": self.audio_chunks,
            "audio_duration_secs": round(self.audio_bytes_total / self._BYTES_PER_SEC, 1),
        }

    def flush_usage_delta(self) -> dict | None:
        """Return the usage accumulated since the last flush and advance the
        watermark, or None when nothing new arrived.

        The room document stores absolute counters; the per-day rollup needs
        increments, and only this object knows what has already been reported.
        Byte counts only: seconds are derived once, when a report is built, so
        rounding cannot accumulate across increments.
        """
        delta_bytes = self.audio_bytes_total - self._usage_flushed_bytes
        if delta_bytes <= 0:
            return None
        delta_chunks = self.audio_chunks - self._usage_flushed_chunks
        self._usage_flushed_bytes = self.audio_bytes_total
        self._usage_flushed_chunks = self.audio_chunks
        return {"audio_bytes": delta_bytes, "audio_chunks": delta_chunks}

    def rollback_usage_delta(self, delta: dict) -> None:
        """Un-reserve a delta whose persistence failed so the next flush retries it.

        Subtracts rather than restoring a snapshot: audio may have arrived while
        the failed write was in flight, and those bytes must stay unflushed too.
        """
        self._usage_flushed_bytes -= delta["audio_bytes"]
        self._usage_flushed_chunks -= delta["audio_chunks"]

    async def push_audio(self, base64_audio: str):
        """Called by socket.io to push audio from the client"""
        if self.is_running and not self._finalizing:
            self._last_audio_mono = time.monotonic()
            # base64: 4 chars encode 3 bytes
            decoded_bytes = len(base64_audio) * 3 // 4
            self.audio_bytes_total += decoded_bytes
            self.audio_chunks += 1
            # Periodic usage logging
            if self.audio_bytes_total - self._logged_at_bytes >= self._LOG_INTERVAL_BYTES:
                self._logged_at_bytes = self.audio_bytes_total
                duration_secs = self.audio_bytes_total / self._BYTES_PER_SEC
                logger.info(
                    f"[audio_usage] session={self.session_id} "
                    f"bytes={self.audio_bytes_total} "
                    f"duration={duration_secs:.1f}s "
                    f"chunks={self.audio_chunks}"
                )
            if self.audio_queue.full():
                try:
                    if isinstance(self.audio_queue.get_nowait(), str):
                        self._audio_out += 1
                    self.audio_queue.task_done()
                except asyncio.QueueEmpty:
                    pass
                logger.warning(
                    f"[audio_queue] queue full, dropped oldest chunk "
                    f"for session {self.session_id}"
                )
            self._audio_in += 1
            await self.audio_queue.put(base64_audio)

    @property
    def status(self) -> str | None:
        """Last transcription state successfully reported to the panel, or None if
        nothing has been reported yet. Read by the socket layer to replay the current
        state to a socket that (re)joins mid-outage."""
        return self._status

    @property
    def status_extra(self) -> dict:
        """Keys reported with `status`, replayed alongside it. See _status_extra."""
        return self._status_extra

    def mark_superseded(self):
        """Hand this session's panel status over to a replacement manager.

        Call it synchronously when restarting a session (e.g. an operator changing the
        detect language), before stop(). Otherwise this manager's terminal "stopped"
        still reaches the room, and because the replacement must prove itself before
        it reports "connected", the panel briefly paints Transcribe as disconnected
        over a restart that took under a second. Shutdown itself is unaffected — only
        the reporting stops.
        """
        self.status_callback = None

    async def _emit_status(self, state: str, **extra):
        """Report transcription health to the panel; deduped so repeated reconnect
        attempts don't spam the room. Never raises into the reconnect loop."""
        if state == self._status:
            return
        if self.status_callback:
            try:
                await self.status_callback(self.session_id, {"state": state, **extra})
            except Exception as e:
                log_exception(logger, e, f"Error emitting scribe status for {self.session_id}")
                # Leave _status untouched: recording a state we failed to deliver would
                # dedupe away every later attempt and the panel would never hear about it.
                return
        self._status = state
        self._status_extra = extra

    async def _maybe_confirm_connected(self):
        """Clear an outage alarm only once the current connection has proven itself.

        Reporting "connected" the moment the socket opens would flicker the panel green
        on every cycle of an accept-then-close failure, which is the false all-clear this
        status exists to prevent. Cheap enough for the receive path: the common case is
        one string compare.
        """
        if self._status == "connected" or self._connection_start_mono is None:
            return
        if time.monotonic() - self._connection_start_mono >= _HEALTHY_CONNECTION_SECS:
            await self._emit_status("connected")

    def _drain_audio_queue(self):
        """Discard queued audio chunks that accumulated while disconnected."""
        drained = 0
        while True:
            try:
                item = self.audio_queue.get_nowait()
                self.audio_queue.task_done()
                if isinstance(item, str):
                    self._audio_out += 1
                if item is not None:
                    drained += 1
            except asyncio.QueueEmpty:
                break
        if drained:
            logger.info(
                f"[reconnect] drained {drained} stale audio chunks for {self.session_id}"
            )

    def _clear_cap_wait(self) -> None:
        self._cap_wait = None
        self._cap_mark = 0
        self._cap_mark_key = None

    def _reset_segment_state(self):
        """Clear per-connection transcript state so a reconnect starts a clean segment.
        The audio that would have continued the open segment is drained on reconnect, so
        keeping seg_start_time / pending text around only leaks stale state into the new
        connection (and can false-trigger the output-stall watchdog)."""
        self.seg_start_time = None
        self.pending_commit_text = ""
        self.last_partial_text = ""
        self._partial_keep_count = 0
        self._clear_cap_wait()
        self.should_commit = False
        self._commit_at_chunk = None
        self._forced_key = None
        self._cancel_force_wait()
        self._cancel_commit_timeout()

    def _flush_pending(self, now: datetime, reason: str, cancel_timeout: bool = True):
        """Emit the buffered short-commit text as its own committed segment and close
        the segment behind it.

        Both callers need the identical four-field reset, so it is written once here.
        `cancel_timeout` is False for _commit_timeout_handler, which *is* the pending
        timeout task and must not cancel itself.
        """
        text = self.pending_commit_text.strip()
        transcription = self._build_transcription(text, False, now)
        self.pending_commit_text = ""
        self._clear_cap_wait()
        self.seg_start_time = None
        self.should_commit = False
        if cancel_timeout:
            self._cancel_commit_timeout()
        logger.info(f"{reason} for {self.session_id}, flushing: {repr(text)}")
        self.callback(self.session_id, transcription)

    def _cancel_commit_timeout(self):
        """Cancel the pending short-commit flush task, if any is scheduled."""
        if self._commit_timeout_task and not self._commit_timeout_task.done():
            self._commit_timeout_task.cancel()

    async def send_audio_loop(self):
        try:
            while True:
                base64_audio = await self.audio_queue.get()
                if base64_audio is None:
                    self.audio_queue.task_done()
                    break

                if base64_audio is _FINALIZE_MARKER:
                    ws = self.ws
                    if ws is not None and ws is self._finalize_ws:
                        await self._send_audio(ws, _FINALIZE_CHUNK, True)
                        self.should_commit = False
                        self._finalize_sent = True
                    else:
                        self._finalize_done.set()  # the socket asked to finalize is gone
                    self.audio_queue.task_done()
                    continue
                self._audio_out += 1
                if self._commit_at_chunk is not None and self._audio_out >= self._commit_at_chunk:
                    # The newest chunk queued when force_commit() was pressed (or a
                    # later one, should that chunk have been dropped as the oldest).
                    self._commit_at_chunk = None
                    self.should_commit = True
                if self.ws:
                    await self._send_audio(self.ws, base64_audio, self.should_commit)
                    self.should_commit = False
                self.audio_queue.task_done()
        except (asyncio.CancelledError, ConnectionClosed, ConnectionClosedOK):
            pass
        except Exception as e:
            log_exception(logger, e, "Error in send_audio_loop")

    async def receive_messages_loop(self):
        try:
            while True:
                if not self.ws:
                    await asyncio.sleep(0.1)
                    continue

                await self._maybe_confirm_connected()

                try:
                    message = await asyncio.wait_for(self.ws.recv(), timeout=_RECV_POLL_INTERVAL)
                except asyncio.TimeoutError:
                    # No message this interval. If audio is still arriving but the server
                    # has gone silent for longer than it ever legitimately does, the socket
                    # is wedged (keepalive can stay green) — return to force a clean
                    # reconnect. Deliberately not gated on an open segment: the wedge is
                    # just as likely to start right after a commit, and that state used to
                    # be invisible here until the configured max-session restart.
                    now_mono = time.monotonic()
                    stall_timeout = (_OUTPUT_STALL_TIMEOUT if self.seg_start_time is not None
                                     else self.IDLE_OUTPUT_STALL_TIMEOUT)
                    if (stall_timeout is not None
                            and now_mono - self.last_recv_mono >= stall_timeout
                            and now_mono - self._last_audio_mono < _RECV_POLL_INTERVAL * 2):
                        logger.warning(
                            f"Scribe output stalled ({now_mono - self.last_recv_mono:.0f}s) "
                            f"for {self.session_id}, forcing reconnect"
                        )
                        self._intentional_restart = True
                        return
                    continue

                self.last_recv_mono = time.monotonic()
                # Snapshot before parsing: a final already in flight before the
                # marker was sent cannot acknowledge it.
                after_finalize = self._finalize_sent and self.ws is self._finalize_ws
                data = json.loads(message)
                parsed = self._parse_message(data)
                if parsed is not None:
                    await self.handle_transcript(*parsed)
                if self.rejected:
                    return
                if after_finalize and self._is_turn_complete(data):
                    self._finalize_done.set()
        except (asyncio.CancelledError, ConnectionClosed, ConnectionClosedOK):
            pass
        except Exception as e:
            log_exception(logger, e, "Error in receive_messages_loop")
        finally:
            # Signal send_audio_loop to exit so the TaskGroup can complete.
            try:
                if self.audio_queue.full():
                    try:
                        if isinstance(self.audio_queue.get_nowait(), str):
                            self._audio_out += 1
                        self.audio_queue.task_done()
                    except asyncio.QueueEmpty:
                        pass
                self.audio_queue.put_nowait(None)
            except Exception:
                pass

    def _build_transcription(self, text: str, partial: bool, end_time: datetime) -> dict:
        if self.seg_start_time is None: return {}
        if should_force_traditional(self.language_code):
            # to_taiwan_traditional leaves Japanese alone. That guard matters even when
            # the operator forced 'zho': kana in the output means this line was not
            # Chinese, whatever the setting says.
            text = to_taiwan_traditional(text)
        return {
            "text": text,
            "partial": partial,
            "start_time": self.seg_start_time.timestamp() - _SEGMENT_START_OFFSET,
            "end_time": end_time.timestamp(),
        }

    @staticmethod
    def _is_hallucination(text: str) -> bool:
        """Detect ASR hallucinations made from a short repeated pattern."""
        if len(text) < _HALLUCINATION_MIN_TRANSCRIPT_CHARS:
            return False

        lower = text.lower().replace(" ", "")

        # Detect repetitive unit patterns: hahahaha, lalalala, hmm hmm hmm hmm, etc.
        max_unit_chars = min(
            len(lower) // _HALLUCINATION_MIN_REPETITIONS,
            _HALLUCINATION_MAX_UNIT_CHARS,
        )
        for unit_len in range(1, max_unit_chars + 1):
            unit = lower[:unit_len]
            reps = len(lower) // unit_len
            if (
                reps >= _HALLUCINATION_MIN_REPETITIONS
                and lower.startswith(unit * reps)
            ):
                return True

        return False

    def _cut_at_new_clause_end(self, transcript: str, now: datetime) -> bool:
        """Commit the open segment through the first sentence or clause end a partial
        shows past `_cap_mark`, keeping the tail open as the next segment. The provider's
        turn continues with the committed head stripped on later messages."""
        ends = _clause_ends(transcript)
        mark = self._cap_mark
        if self._cap_mark_key:
            matched = _match_key(transcript)
            if matched is not None:
                pos = _prefix_or_anchor_end(matched[0], self._cap_mark_key)
                if pos > 0:
                    mark = pos
                    for _, key_pos, _ in ends:
                        if key_pos >= pos:
                            mark = key_pos
                            break
        sentence_only = self._cap_wait == "sentence"
        cut_at = 0
        for at, key_pos, is_sentence in ends:
            if key_pos > mark and (not sentence_only or is_sentence):
                cut_at = at
                break
        if cut_at == 0:
            return False
        matched_head = _match_key(transcript[:cut_at])
        if matched_head is None:
            return False
        head = clean_transcript(_join_text(self.pending_commit_text, transcript[:cut_at]))
        tail = _tidy_transcript(transcript[cut_at:])
        kind = "sentence" if sentence_only else "clause"
        logger.info(
            f"Cap cut at next {kind} end for {self.session_id}: "
            f"committed={head!r}, open={tail!r}"
        )
        self.callback(self.session_id, self._build_transcription(head, False, now))
        self._forced_key = (self._forced_key or "") + matched_head[0]
        self._clear_cap_wait()
        self.pending_commit_text = ""
        self._cancel_commit_timeout()
        self.seg_start_time = now if tail else None
        self.last_partial_text = tail
        self._partial_keep_count = 0
        self.last_partial_time = now
        if tail:
            self.callback(self.session_id, self._build_transcription(tail, True, now))
        return True

    async def handle_transcript(self, transcript: str, partial: bool):
        try:
            # The interim this final replaces, read before the forced path clears it.
            interim = self.last_partial_text
            # A final that ends a sentence was not cut mid-speech or mid-sentence.
            sentence_end = not partial and ends_sentence(transcript)
            # Strip trailing clause/hesitation punctuation while keeping a sentence-final
            # "。" or single "."; a lone "。" carries no content.
            transcript = clean_transcript(transcript)
            # Any final while force_commit() waits is the provider's answer: it ends the
            # sentence where the operator pressed the button, however short it is. It
            # closes the turn even when dropped below as noise: the fallback must not
            # later commit the stale partial of a finished turn, and a commit flag still
            # queued would cut the next sentence instead.
            forced = not partial and self._force_wait_task is not None
            if forced:
                self._cancel_force_wait()
                self._commit_at_chunk = None
                self.should_commit = False
                self.last_partial_text = ""
            # The final that closes a turn whose head force_commit() or a cap cut already
            # committed is held like a short commit unless it ends a sentence, so it
            # joins the next sentence instead of standing alone as a second cut.
            closes_forced_turn = not partial and self._forced_key is not None and not sentence_end
            if self._forced_key is not None:
                # The operator already committed the head of the provider's current turn.
                transcript = _strip_forced_head(transcript, self._forced_key)
                if not partial:
                    self._forced_key = None  # the provider closed that turn
            if not transcript:
                return
            if partial and self._partial_keep_count >= _SHRUNK_PARTIAL_MAX_KEEPS:
                self._partial_keep_count = 0
            else:
                kept_text, kept = keep_partial(interim, transcript)
                self._partial_keep_count = self._partial_keep_count + 1 if (partial and kept) else 0
                if kept:
                    kind = (f"Partial ({self._partial_keep_count}/{_SHRUNK_PARTIAL_MAX_KEEPS})"
                            if partial else "Final")
                    logger.warning(
                        f"{kind} much shorter than interim for {self.session_id}, keeping "
                        f"interim: got={transcript!r}, interim={interim!r}, kept={kept_text!r}"
                    )
                    transcript = kept_text
            # A minimum length only means something where a single character is not a
            # word: a very short alphabetic fragment is almost always ASR noise, while
            # one or two Han/kana/Hangul characters can be a complete reply. Longer
            # junk is still caught by _is_hallucination below.
            if (
                len(transcript.rstrip("。.")) < _MIN_ALPHABETIC_TRANSCRIPT_CHARS
                and dominant_script(transcript) not in ("han", "kana", "hangul")
            ):
                return

            now = datetime.now(timezone.utc)

            if self._is_hallucination(transcript):
                logger.warning(f"Hallucination detected, dropping: {repr(transcript)}")
                return
            delta_t = (now - self.last_partial_time).total_seconds()
            if partial and transcript == self.last_partial_text:
                return
            # A partial landing inside partial_interval isn't worth an LLM call, but it
            # still carries new source text: emit it as flow-only so the panel's flow
            # shows every partial while translation stays on the interval.
            flow_only = partial and delta_t < self.partial_interval

            # A short commit parked in pending_commit_text belongs to whatever language
            # was being spoken then. When the writing system flips, merging the two would
            # hand the corrector and translator one mixed-language segment, so close the
            # pending text out on its own and let this transcript open a fresh segment.
            if self.pending_commit_text and self.seg_start_time is not None:
                pending_script = dominant_script(self.pending_commit_text)
                new_script = dominant_script(transcript)
                # "other" means no letters at all (a bare number). That is not evidence
                # of a language change, and treating it as one would cut a sentence in
                # half every time someone says a figure.
                if (pending_script != new_script
                        and "other" not in (pending_script, new_script)):
                    self._flush_pending(now, f"Script boundary ({pending_script} -> {new_script})")

            # A held commit that already crossed a cap with no follow-up partial on screen
            # closes on its own before a new turn joins it.
            if self.pending_commit_text and self.seg_start_time is not None and not self.last_partial_text:
                pending_over_age = (
                    _MAX_SEGMENT_SECS > 0
                    and (now - self.seg_start_time).total_seconds() >= _MAX_SEGMENT_SECS
                )
                if pending_over_age or len(encoding.encode(self.pending_commit_text)) >= _MAX_PARTIAL_TOKENS:
                    self._flush_pending(now, "Pending commit cap reached")

            if self.seg_start_time is None:
                self.seg_start_time = now

            if partial and self._cap_wait and self._cut_at_new_clause_end(transcript, now):
                return

            combined_text = _join_text(self.pending_commit_text, transcript)
            # Judged on the buffered pending text plus this one, so it asks whether the
            # whole candidate segment says enough to stand alone.
            emit_partial = partial or (not forced and (
                closes_forced_turn or approx_word_count(combined_text) < _MIN_COMMIT_WORDS))

            if emit_partial:
                transcription = self._build_transcription(combined_text, True, now)
                if flow_only:
                    transcription["flow_only"] = True
                else:
                    # The interval counts from the last partial actually sent for
                    # translation, so a flow-only one must not advance the clock.
                    self.last_partial_time = now
                if partial:
                    self.last_partial_text = transcript
                else:
                    # Short commit: keep segment open and accumulate as prefix. The
                    # interim it finalizes is now part of that prefix, so stop() must
                    # not append it again.
                    self.pending_commit_text = combined_text
                    self.last_partial_text = ""
                    self._cap_mark = 0
                    self._cap_mark_key = None
                    if self._commit_timeout_task is None or self._commit_timeout_task.done():
                        self._commit_timeout_task = asyncio.create_task(self._commit_timeout_handler())
                # Only the partial/pending path can outgrow the cap; a committed segment
                # closes out below regardless of size. Wait for the next clause end its
                # partials show instead of asking the provider to split mid-word.
                tokens = len(encoding.encode(combined_text))
                age = (now - self.seg_start_time).total_seconds()
                over_age = _MAX_SEGMENT_SECS > 0 and age >= _MAX_SEGMENT_SECS
                over_sentence_age = _SENTENCE_CUT_SECS > 0 and age >= _SENTENCE_CUT_SECS
                new_wait = (
                    "clause" if (tokens > _MAX_PARTIAL_TOKENS or over_age)
                    else ("sentence" if over_sentence_age else None)
                )
                if (new_wait == "clause" and self._cap_wait != "clause") or (
                    new_wait == "sentence" and self._cap_wait is None
                ):
                    self._cap_wait = new_wait
                    if partial:
                        self._cap_mark, self._cap_mark_key = _last_clause_end_mark(transcript)
                    else:
                        self._cap_mark = 0
                        self._cap_mark_key = None
                elif self._cap_wait == "clause" and partial and (
                    tokens >= _MAX_PARTIAL_TOKENS * 2
                    or (_MAX_SEGMENT_SECS > 0 and age >= _MAX_SEGMENT_SECS * 1.5)
                ):
                    # Hard-cut fallback when unpunctuated speech never offers a clause boundary.
                    self._clear_cap_wait()
                    self.should_commit = True
                self.callback(self.session_id, transcription)
            else:
                transcription = self._build_transcription(combined_text, False, now)
                self.pending_commit_text = ""
                self.last_partial_text = ""
                self._clear_cap_wait()
                self.seg_start_time = None
                self.should_commit = False
                self._cancel_commit_timeout()
                self.callback(self.session_id, transcription)

        except Exception as e:
            log_exception(logger, e, "Error handling transcript")

    async def _commit_timeout_handler(self):
        """Force-flush pending_commit_text after _COMMIT_TIMEOUT_SECS so short
        commits don't sit indefinitely when no follow-up arrives. A partial that
        followed it joins the segment instead of being cut off mid-speech."""
        try:
            await asyncio.sleep(_COMMIT_TIMEOUT_SECS)
            if (
                self.pending_commit_text
                and self.seg_start_time is not None
                and not self.last_partial_text
            ):
                self._flush_pending(
                    datetime.now(timezone.utc), "Commit timeout reached",
                    cancel_timeout=False,
                )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log_exception(logger, e, "Error in commit timeout handler")

    def force_commit(self) -> None:
        """End the open segment where the operator pressed the button, which they do
        on hearing the sentence end. The provider is asked to close its turn right
        after the newest audio received, and its final is committed whatever its
        length: unlike the partial on screen, it includes the last words still being
        recognized. A buffered short commit with nothing heard after it is committed
        at once."""
        if (self._stop_event.is_set() or self._finalizing or self.seg_start_time is None
                or self._force_wait_task is not None):
            return  # nothing open, or the provider is already asked
        if not self.last_partial_text:
            if self.pending_commit_text.strip():
                self._flush_pending(datetime.now(timezone.utc), "Commit requested")
            return
        if self._audio_in > self._audio_out:
            self._commit_at_chunk = self._audio_in
        else:
            self.should_commit = True  # nothing queued: the next chunk carries it
        self._force_wait_task = asyncio.create_task(self._force_commit_fallback())

    async def _force_commit_fallback(self):
        """Commit the open segment as it stands when the provider has not answered
        force_commit() within _FORCE_COMMIT_WAIT_SECS. Its late transcripts repeat the
        committed words: they are stripped until its final, and what that final adds
        is held for the next sentence."""
        try:
            await asyncio.sleep(_FORCE_COMMIT_WAIT_SECS)
        except asyncio.CancelledError:
            return
        self._force_wait_task = None
        try:
            if self._stop_event.is_set() or self.seg_start_time is None:
                return
            matched = _match_key(self.last_partial_text)
            if matched and matched[0]:
                # A turn already partly forced keeps its earlier head: the provider
                # still repeats it, before the newly committed words.
                self._forced_key = (self._forced_key or "") + matched[0]
            self._commit_open_segment("Commit requested, provider did not answer in time")
            self.last_partial_text = ""
            # The open segment is committed; a flag not yet sent would cut the
            # provider's turn partway into the next sentence.
            self._commit_at_chunk = None
            self.should_commit = False
            self._cancel_commit_timeout()
        except Exception as e:
            log_exception(logger, e, "Error in force commit fallback")

    def _cancel_force_wait(self):
        if self._force_wait_task is not None:
            self._force_wait_task.cancel()
            self._force_wait_task = None

    def _commit_open_segment(self, reason: str) -> None:
        """Emit the buffered short commit plus the last partial as a committed segment."""
        final_text = _join_text(self.pending_commit_text, self.last_partial_text).strip()
        if not final_text or self.seg_start_time is None:
            return
        transcription = self._build_transcription(final_text, False, datetime.now(timezone.utc))
        self.seg_start_time = None
        self.pending_commit_text = ""
        self._partial_keep_count = 0
        self._clear_cap_wait()
        logger.info(f"{reason} for {self.session_id}: {repr(final_text)}")
        self.callback(self.session_id, transcription)

    async def idle_watchdog_loop(self):
        """Watchdog: stop the session after _IDLE_TIMEOUT_SECS with no audio, and
        proactively restart a still-active connection older than _MAX_SESSION_SECS."""
        while self.is_running:
            if await self._reconnect_delay(_IDLE_CHECK_INTERVAL):
                break  # stop_event fired — session is already stopping
            now_mono = time.monotonic()
            idle_secs = now_mono - self._last_audio_mono
            if idle_secs >= _IDLE_TIMEOUT_SECS:
                logger.info(
                    f"Scribe idle timeout ({idle_secs:.0f}s) for {self.session_id}, stopping"
                )
                await self.stop()
                break
            # Audio still flowing but this connection has run too long: close it so the
            # start() loop reconnects with a fresh ElevenLabs session.
            if (self.ws is not None and self._connection_start_mono is not None
                    and now_mono - self._connection_start_mono >= _MAX_SESSION_SECS):
                logger.info(
                    f"Scribe max session ({now_mono - self._connection_start_mono:.0f}s) "
                    f"for {self.session_id}, restarting connection"
                )
                self._intentional_restart = True
                try:
                    await self.ws.close()
                except Exception:
                    pass

    def _next_retry_count(self, retry_count: int) -> int:
        """Advance the retry counter for the connection that just ended.

        Only a connection that lived at least _HEALTHY_CONNECTION_SECS resets the
        backoff (to 1, i.e. one immediate retry). A socket that was accepted and closed
        right away is a failed attempt, not a success, so it keeps the counter climbing.
        """
        lived = (
            time.monotonic() - self._connection_start_mono
            if self._connection_start_mono is not None else 0.0
        )
        return 1 if lived >= _HEALTHY_CONNECTION_SECS else retry_count + 1

    async def _reconnect_delay(self, delay: float) -> bool:
        """Sleep for `delay` seconds, or return early if stop() was called.
        Returns True if we should stop, False if we should continue."""
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            return True  # stop event fired
        except asyncio.TimeoutError:
            return False  # normal timeout, continue

    async def start(self):
        if not self.api_key:
            # A manager may still be created so the status callback can report the
            # deployment error to the panel, but it must never enter the retry loop.
            logger.error(f"Scribe not starting for {self.session_id}: missing {self.API_KEY_SETTING}")
            await self._emit_status("stopped", reason="misconfigured")
            return

        # stop() may win the scheduling race against the create_task(start()) call.
        # A stopped manager is never reused, so do not clear and resurrect it.
        if self._stop_event.is_set():
            return
        self.is_running = True
        self._last_audio_mono = time.monotonic()
        logger.info(f"Starting Scribe session for {self.session_id}")

        watchdog_task = asyncio.create_task(self.idle_watchdog_loop())
        retry_count = 0

        try:
            while self.is_running:
                if retry_count > 0:
                    # The audio that would continue the open segment is drained below,
                    # so commit what was heard instead of dropping it with the socket.
                    self._commit_open_segment("Committing open segment before reconnect")
                    # First reconnect is immediate to minimize the transcription gap after
                    # a server-initiated close (queue_overflow / idle drop); later attempts
                    # back off exponentially.
                    delay = 0.0 if retry_count == 1 else min(
                        _RECONNECT_BASE_DELAY * (2 ** min(retry_count - 2, _MAX_BACKOFF_SHIFT)),
                        _RECONNECT_MAX_DELAY,
                    )
                    if delay:
                        # Symmetric jitter keeps sessions dropped together from reconnecting in lockstep.
                        delay *= (
                            1 - _RECONNECT_JITTER_RATIO
                            + random.random() * 2 * _RECONNECT_JITTER_RATIO
                        )
                        logger.warning(
                            f"[reconnect] waiting {delay:.1f}s before attempt "
                            f"{retry_count} for {self.session_id}"
                        )
                    if retry_count >= _STATUS_ALERT_ATTEMPT:
                        # The immediate retry already failed, so the gap is now long enough
                        # for the operator to notice. Routine intentional restarts
                        # (_MAX_SESSION_SECS) reconnect on attempt 1 and stay silent.
                        await self._emit_status("reconnecting", attempt=retry_count)
                    # delay==0 still yields control; a concurrent stop() is caught by the
                    # is_running check below (stop() clears it before setting _stop_event).
                    should_stop = await self._reconnect_delay(delay)
                    if should_stop or not self.is_running:
                        break
                    # Discard audio that piled up while we were disconnected, and reset the
                    # open segment so stale state doesn't leak into the new connection.
                    self._drain_audio_queue()
                    self._reset_segment_state()

                try:
                    # Cleared per attempt so a failed ws_connect can't be mistaken for the
                    # previous (possibly long-lived) connection when scoring health below.
                    self._connection_start_mono = None
                    url, headers = self._connect_target()

                    async with ws_connect(
                        url,
                        additional_headers=headers,
                        ping_interval=_WS_PING_INTERVAL,
                        ping_timeout=_WS_PING_TIMEOUT,
                    ) as ws:
                        await self._handshake(ws)
                        self.ws = ws
                        now_mono = time.monotonic()
                        self.last_recv_mono = now_mono          # fresh baseline for stall detection
                        self._connection_start_mono = now_mono  # fresh baseline for max-session restart
                        if retry_count > 0:
                            logger.info(
                                f"Reconnected to Scribe for {self.session_id} "
                                f"(after {retry_count} attempt(s))"
                            )
                        else:
                            logger.info(f"Connected to Scribe for session {self.session_id}")
                        # Neither retry_count nor the panel status is cleared here: an
                        # accepted socket is not yet a working one. See _next_retry_count
                        # and _maybe_confirm_connected.

                        async with asyncio.TaskGroup() as tg:
                            tg.create_task(self.send_audio_loop())
                            tg.create_task(self.receive_messages_loop())

                    # TaskGroup exited — both loops are done.
                    self.ws = None
                    if self.is_running and not self._stop_event.is_set() and not self.rejected:
                        retry_count = self._next_retry_count(retry_count)
                        if self._intentional_restart:
                            self._intentional_restart = False
                            logger.info(f"Scribe reconnecting for {self.session_id} (intentional restart)")
                        else:
                            logger.warning(
                                f"Scribe WebSocket closed unexpectedly for {self.session_id}"
                            )

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    log_exception(logger, e, f"Scribe connection error for {self.session_id}")
                    self.ws = None
                    retry_count = self._next_retry_count(retry_count)
                if self._finalizing:
                    # A connection that ends while finalizing cannot answer the
                    # marker; never reconnect for it.
                    self._finalize_done.set()
                    break
                if self.rejected:
                    # After both the clean and the failing exit of a connection, so no
                    # path reconnects into the same refusal.
                    logger.error(
                        f"Scribe refused the session for {self.session_id}; "
                        "stopping without reconnecting"
                    )
                    break

        finally:
            watchdog_task.cancel()
            try:
                await watchdog_task
            except asyncio.CancelledError:
                pass

        self.is_running = False
        self.ws = None
        if self.rejected:
            await self._emit_status("stopped", reason="rejected", refusal=self.rejected)
        else:
            await self._emit_status("stopped")
        logger.info(f"Scribe session ended for {self.session_id}")

    async def finalize(self, timeout: float = FINALIZE_TIMEOUT_SECS) -> None:
        """End the session without losing speech already sent: refuse new audio, send
        every queued chunk, then the commit marker, and wait (bounded by `timeout`)
        for the provider's final answer before stop() commits the open segment."""
        self._finalizing = True
        ws = self.ws if self.is_running else None
        if ws is not None:
            self._finalize_ws = ws
            try:
                async with asyncio.timeout(timeout):
                    # put(), not put_nowait: the marker must not evict queued speech.
                    await self.audio_queue.put(_FINALIZE_MARKER)
                    await self._finalize_done.wait()
            except TimeoutError:
                logger.warning(f"Finalize timed out before the provider caught up for {self.session_id}")
        await self.stop()

    async def stop(self):
        self.is_running = False
        self._stop_event.set()
        self._cancel_commit_timeout()
        self._cancel_force_wait()
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass
        self.ws = None
        logger.info(f"Scribe session stopped for {self.session_id}")

        # Commit any pending partial / buffered short commit so they are not
        # lost on stop/mic-off.
        try:
            self._commit_open_segment("Committing last partial on stop")
        except Exception as e:
            log_exception(logger, e, "Error committing last partial on stop")


# ISO 639-1 (and macrolanguage member) codes -> the ISO 639-3 code Scribe takes, for
# the languages the panel offers for ElevenLabs (panel.html ELEVENLABS_LANGUAGES).
# Members fold into the code the panel uses ("cmn" -> "zho", "nb" -> "nor").
_ELEVENLABS_LANGUAGES = {
    "zh": "zho", "cmn": "zho",
    "en": "eng", "ja": "jpn", "ko": "kor", "es": "spa", "fr": "fra",
    "de": "deu", "pt": "por", "ar": "ara", "th": "tha", "vi": "vie",
    "id": "ind", "ru": "rus", "it": "ita", "tr": "tur", "pl": "pol",
    "nl": "nld", "hi": "hin", "bn": "ben", "uk": "ukr", "sv": "swe",
    "no": "nor", "nb": "nor", "nn": "nor", "da": "dan", "fi": "fin",
    "cs": "ces", "ro": "ron", "ms": "msa", "tl": "fil",
    "el": "ell", "he": "heb", "fa": "fas",
    "ta": "tam", "te": "tel", "kn": "kan", "ml": "mal", "gu": "guj",
    "mr": "mar", "ur": "urd", "sr": "srp", "hr": "hrv", "bg": "bul",
    "sk": "slk", "hu": "hun", "ca": "cat", "yue": "yue",
}
_ELEVENLABS_LANGUAGES.update({code: code for code in list(_ELEVENLABS_LANGUAGES.values())})


def elevenlabs_language(tag: str) -> str | None:
    """Scribe's ISO 639-3 code for a code or BCP-47 tag ("zh-Hant-TW", "jpn"), or None."""
    normalized = normalize_language_code(tag or "")
    if not normalized:
        return None
    return _ELEVENLABS_LANGUAGES.get(normalized.split("-", 1)[0])


def scribe_secondary_languages(language_code: str, translate_languages) -> list[str]:
    """The secondary_languages a Scribe session with a forced language sends: the
    room's other translation languages as Scribe codes, deduplicated in order and
    without the forced language. Auto-detect sends none (Scribe takes them only next
    to language_code); unmapped languages are skipped."""
    if not (language_code or "").strip():
        return []
    primary = elevenlabs_language(language_code)
    out: list[str] = []
    for tag in translate_languages:
        code = elevenlabs_language(tag)
        if code and code != primary and code not in out:
            out.append(code)
    return out


# Scribe's previous_text limit, in characters.
_SCRIBE_PREVIOUS_TEXT_CHARS = 50

# Server messages that refuse the session for good: credentials, quota, account terms,
# or connection parameters. A reconnect would be refused the same way.
_SCRIBE_REFUSALS = frozenset({
    "auth_error", "quota_exceeded", "quota_exceeded_error", "unaccepted_terms", "invalid_request",
})
# Errors the server follows by closing the socket, which the reconnect path recovers.
_SCRIBE_ERRORS = frozenset({
    "error", "transcriber_error", "input_error", "chunk_size_exceeded", "commit_throttled",
    "queue_overflow", "resource_exhausted", "rate_limited", "session_time_limit_exceeded",
    "insufficient_audio_activity",
})
# Documented events of options this session does not enable; the plain partial and
# committed transcripts already carry the text.
_SCRIBE_IGNORED = frozenset({
    "final_transcript", "final_transcript_with_timestamps", "committed_transcript_with_timestamps",
    "committed_transcript_entities", "edited_transcript", "redacted_transcript",
})


class ElevenLabsScribeManager(ScribeSessionManager):
    """ElevenLabs Scribe v3 Live (wss://api.elevenlabs.io/v1/speech-to-text/realtime)."""

    PROVIDER = "elevenlabs"
    MODEL_ID = "scribe_v3_live"
    API_KEY_SETTING = "ELEVENLABS_API_KEY"
    # While audio flows but nobody speaks, Scribe's only output is a periodic empty
    # committed_transcript, measured at ~36s intervals against the live API. The
    # threshold has to clear that heartbeat with margin, otherwise every quiet stretch
    # would force a reconnect.
    IDLE_OUTPUT_STALL_TIMEOUT = SCRIBE_SETTINGS[
        "ELEVENLABS_IDLE_OUTPUT_STALL_TIMEOUT_SECS"
    ]
    # Scribe v3 Live keyterm prompting (billed as an add-on per audio hour). Measured
    # against the live API: past these limits the session is refused (invalid_request).
    MAX_KEYTERMS = 100
    MAX_KEYTERM_CHARS = 50
    MAX_KEYTERMS_TOTAL_CHARS = 1000
    # The latest partial of the open segment and the latest non-empty commit, kept so
    # a reconnected socket can be handed the text the previous one ended on; and that
    # previous_text itself, sent with the first audio chunk of the new socket.
    _interim = ""
    _committed = ""
    _context = ""

    def _connect_target(self):
        params_dict = {
            "model_id": self.MODEL_ID,
            "audio_format": f"pcm_{_AUDIO_SAMPLE_RATE_HZ}",
            "commit_strategy": "vad",
            "vad_silence_threshold_secs": SCRIBE_SETTINGS[
                "ELEVENLABS_VAD_SILENCE_THRESHOLD_SECS"
            ],
            "vad_threshold": SCRIBE_SETTINGS["ELEVENLABS_VAD_THRESHOLD"],
            "min_speech_duration_ms": SCRIBE_SETTINGS[
                "ELEVENLABS_MIN_SPEECH_DURATION_MS"
            ],
            "min_silence_duration_ms": SCRIBE_SETTINGS[
                "ELEVENLABS_MIN_SILENCE_DURATION_MS"
            ],
            "include_timestamps": "false",
            "enable_logging": "false",
            "disable_logging": "true"
        }
        if self.language_code:
            params_dict["language_code"] = self.language_code
            secondary = scribe_secondary_languages(self.language_code, self.translate_languages)
            if secondary:
                params_dict["secondary_languages"] = secondary
            logger.info(f"Scribe forced language: {self.language_code} "
                        f"(secondary {secondary}) for {self.session_id}")
        if self.keyterms:
            # Repeated query parameter: keyterms=A&keyterms=B.
            params_dict["keyterms"] = self.keyterms
        return ("wss://api.elevenlabs.io/v1/speech-to-text/realtime?"
                f"{urlencode(params_dict, doseq=True)}"), {"xi-api-key": self.api_key}

    async def _handshake(self, ws):
        # A new socket is a fresh Scribe session: hand it the text the previous one
        # ended on (an open partial, else the last commit) so casing and punctuation
        # continue across the reconnect. Runs after the previous socket's loops ended.
        self._context = (self._interim or self._committed).strip()[-_SCRIBE_PREVIOUS_TEXT_CHARS:].strip()
        self._interim = ""

    async def _send_audio(self, ws, base64_audio: str, commit: bool):
        frame = (
            '{"message_type":"input_audio_chunk","audio_base_64":"'
            + base64_audio
            + f'","sample_rate":{_AUDIO_SAMPLE_RATE_HZ},"commit":'
            + str(commit).lower()
        )
        if self._context:
            frame += ',"previous_text":' + json.dumps(self._context, ensure_ascii=False)
            self._context = ""
        await ws.send(frame + '}')

    def _is_turn_complete(self, data: dict) -> bool:
        return data.get("message_type") == "committed_transcript"

    def _parse_message(self, data: dict):
        msg_type = data.get("message_type")
        if msg_type == "partial_transcript":
            self._interim = data.get("text", "")
            return self._interim, True
        if msg_type == "committed_transcript":
            text = data.get("text", "")
            if text.strip():
                self._committed = text
            self._interim = ""
            return text, False
        if msg_type == "session_started":
            logger.info(f"Scribe session started for {self.session_id}")
        elif msg_type in _SCRIBE_REFUSALS:
            logger.error(f"Scribe refused the session for {self.session_id}: "
                         f"{msg_type} {data.get('error')}")
            self.rejected = msg_type
        elif msg_type in _SCRIBE_ERRORS:
            logger.warning(f"Scribe {msg_type} for {self.session_id}: {data.get('error')}")
        elif msg_type == "warning":
            logger.warning(f"Scribe warning for {self.session_id}: {data.get('warning')}")
        elif msg_type in _SCRIBE_IGNORED:
            logger.debug(f"Scribe event ignored for {self.session_id}: {msg_type}")
        else:
            logger.warning(f"Scribe unknown message type for {self.session_id}: {msg_type}")
        return None


class GeminiScribeManager(ScribeSessionManager):
    """Gemini Live Transcribe, over the raw BidiGenerateContent WebSocket.

    Not google-genai: the socket is four message shapes wide and this class already
    inherits the reconnect loop, watchdogs and segment state the SDK would duplicate.
    Docs: https://ai.google.dev/gemini-api/docs/live-api/live-transcribe
    """

    PROVIDER = "gemini"
    API_KEY_SETTING = "GEMINI_API_KEY"
    # Live Transcribe says nothing at all between segments — no equivalent of Scribe's
    # empty-commit heartbeat — so silence there is normal and there is nothing to watch
    # for. Keepalive pings and the _MAX_SESSION_SECS restart still catch a dead socket.
    IDLE_OUTPUT_STALL_TIMEOUT = None
    # customVocabulary; no per-term length is documented.
    MAX_KEYTERMS = 1000

    _SETUP_TIMEOUT_SECS = SCRIBE_SETTINGS["GEMINI_SETUP_TIMEOUT_SECS"]

    def _connect_target(self):
        # The key goes in the query string: that is the documented auth for this socket.
        return ("wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage"
                f".v1beta.GenerativeService.BidiGenerateContent?key={self.api_key}", {})

    async def _handshake(self, ws):
        """Send the setup frame and wait for setupComplete; nothing may be sent before it."""
        codes = [self.language_code] if self.language_code else []  # empty = auto-detect
        transcription = {"languageCodes": codes}
        if self.keyterms:
            transcription["customVocabulary"] = self.keyterms
        await ws.send(json.dumps({"setup": {
            "model": "models/gemini-3.5-transcribe-live",
            "generationConfig": {"responseModalities": ["TEXT"]},
            "inputAudioTranscription": transcription,
        }}))
        if self.language_code:
            logger.info(f"Gemini forced language: {self.language_code} for {self.session_id}")

        # Setup is answered by exactly one message. Anything other than setupComplete is
        # the reason the session will not work (bad key, unknown model, malformed
        # config); raise instead of streaming audio into a socket that is about to close.
        raw = await asyncio.wait_for(ws.recv(), timeout=self._SETUP_TIMEOUT_SECS)
        if "setupComplete" not in json.loads(raw):
            raise RuntimeError(f"Gemini setup rejected for {self.session_id}: {raw}")
        logger.info(f"Gemini transcribe session started for {self.session_id}")

    async def _send_audio(self, ws, base64_audio: str, commit: bool):
        await ws.send(json.dumps({"realtimeInput": {
            "audio": {
                "data": base64_audio,
                "mimeType": f"audio/pcm;rate={_AUDIO_SAMPLE_RATE_HZ}",
            },
        }}))
        if commit:
            # audioStreamEnd is Live Transcribe's "finalize this turn now" — the same
            # signal hybrid VAD sends on client-detected silence, so it is meant to
            # recur within a session and the stream continues with the next chunk.
            await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))

    def _is_turn_complete(self, data: dict) -> bool:
        content = data.get("serverContent") or {}
        return "inputTranscription" in content or content.get("turnComplete") is True

    def _parse_message(self, data: dict):
        if "serverContent" in data:
            content = data["serverContent"] or {}
            # Both fields can arrive on one message. The final is authoritative for the
            # segment the interim was guessing at, so it wins. Presence decides, not
            # text: an empty final is a turn that carried no speech, not a reason to
            # fall back to the interim (handle_transcript drops the empty string).
            for field, partial in (("inputTranscription", False),
                                   ("interimInputTranscription", True)):
                if field in content:
                    return (content[field] or {}).get("text", ""), partial
            return None  # turnComplete / generationComplete and friends

        if "goAway" in data:
            # The server is about to close this session (it does so before the hard
            # 10-minute cap). Drop the socket ourselves so the reconnect is immediate
            # and logged as intentional.
            logger.info(f"Gemini goAway for {self.session_id}, reconnecting")
            self._intentional_restart = True
            if self.ws:
                asyncio.create_task(self.ws.close())
        elif "error" in data:
            logger.error(f"Gemini Error for {self.session_id}: {data['error']}")
        elif "usageMetadata" not in data and "setupComplete" not in data:
            logger.warning(f"Gemini unknown message for {self.session_id}: {list(data)}")
        return None


class ElevenLabsV2ScribeManager(ElevenLabsScribeManager):
    """ElevenLabs Scribe v2 realtime fallback, kept so a room can switch back."""

    PROVIDER = "elevenlabs-v2"
    MODEL_ID = "scribe_v2_realtime"
    MAX_KEYTERMS = 50
    MAX_KEYTERM_CHARS = 20
    MAX_KEYTERMS_TOTAL_CHARS = None


SCRIBE_MANAGERS = {
    c.PROVIDER: c
    for c in (ElevenLabsScribeManager, ElevenLabsV2ScribeManager, GeminiScribeManager)
}
_DEFAULT_PROVIDER = ElevenLabsScribeManager.PROVIDER


def same_stt_language_codes(a: str, b: str) -> bool:
    """Whether two STT provider ids share the same forced detect-language codes."""
    return a in ("elevenlabs", "elevenlabs-v2") and b in ("elevenlabs", "elevenlabs-v2")


def configured_stt_providers() -> list[str]:
    """STT providers whose API key is set, in SCRIBE_MANAGERS order."""
    return [p for p, cls in SCRIBE_MANAGERS.items() if REALTIME_SETTINGS.get(cls.API_KEY_SETTING)]


def create_scribe_manager(provider: str, *args, **kwargs) -> ScribeSessionManager:
    """Build the session manager for `provider`, falling back to the deployment's
    STT_PROVIDER (and then to ElevenLabs) for an empty or unknown value."""
    name = (provider or REALTIME_SETTINGS.get("STT_PROVIDER", "") or "").strip().lower()
    cls = SCRIBE_MANAGERS.get(name)
    if cls is None:
        if name:
            logger.warning(f"Unknown STT provider {name!r}, falling back to {_DEFAULT_PROVIDER}")
        cls = SCRIBE_MANAGERS[_DEFAULT_PROVIDER]
    return cls(*args, **kwargs)


# Both an ISO 639-1/639-3 code (ElevenLabs: "en", "zho") and a BCP-47 tag with an
# optional script and region (Gemini: "cmn-Hant-TW", "es-419", "pa-Guru-IN"). Matched
# case-insensitively and re-cased canonically, so an operator or API caller can send
# "CMN-hant-tw" without it reaching the provider that way.
_LANGUAGE_CODE_RE = re.compile(r'([A-Za-z]{2,3})(?:-([A-Za-z]{4}))?(?:-([A-Za-z]{2}|[0-9]{3}))?$')


def normalize_language_code(raw: str) -> str | None:
    """Canonicalise a forced detect-language code, or None if it is not one."""
    m = _LANGUAGE_CODE_RE.fullmatch(raw.strip())
    if not m:
        return None
    language, script, region = m.groups()
    parts = [language.lower()]
    if script:
        parts.append(script.title())
    if region:
        parts.append(region.upper())
    return "-".join(parts)
