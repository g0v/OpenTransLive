# This file is part of g0v/OpenTransLive.
# Copyright (c) 2025 Sean Gau <rrtw0627@gmail.com>
# Licensed under the GNU AGPL v3.0
# See LICENSE for details.
import asyncio
from collections.abc import Mapping
import json
import re
from functools import lru_cache
from .config import REALTIME_SETTINGS, SCRIBE_SETTINGS
from .http_client import DURABLE_READ_TIMEOUT
from .database import rooms_collection, users_collection
from .logger_config import setup_logger, log_exception
from .socket_schema import is_finite_number
from .text_script import approx_word_count, should_force_traditional, to_simplified, to_taiwan_traditional
from .translators import get_translator
from .scribe_manager import elevenlabs_language

logger = setup_logger(__name__)


def _normalize_chinese_output(text: str, language: str) -> str:
    """Normalize Chinese translation output to match the target script.

    LLMs sometimes mix Simplified and Traditional Chinese; OpenCC enforces
    consistency based on the BCP-47 target language (e.g. zh-Hant-TW, zh-Hans-CN).
    """
    if not text or not language:
        return text
    lang = language.lower()
    if "hant" in lang or lang.endswith("-tw"):
        return to_taiwan_traditional(text)
    if "hans" in lang or lang.endswith("-cn"):
        return to_simplified(text)
    return text

_KEYWORD_PROMPT_CAP = 30  # pinned plus best-scored unpinned keywords sent to prompts (pins never capped)
# Kept in Redis after each rerank (pins are never dropped). Only the top
# _KEYWORD_PROMPT_CAP reach any prompt, so the rest is a cheap reserve
# low-frequency words can climb back from.
_KEYWORD_STORE_CAP = 150
# Score of a keyword the panel adds from reference text: rerank decays an
# unmentioned unpinned keyword by 1 per commit while transcript extractions
# start at 1, so from here it outranks them for about this many lines.
KEYWORD_SEED_SCORE = 50
_PARTIAL_MIN_WORDS = SCRIBE_SETTINGS["PARTIAL_MIN_WORDS"]
# Skip translating a partial when its source text has grown by fewer than this
# many chars since the last dispatched partial. Re-translating tiny extensions
# wastes calls and is a major source of caption flicker; the LLM tends to
# rewrite the whole sentence even when only one word was added.
_MIN_PARTIAL_DELTA_CHARS = 4
# Fixed local budget for one caption's cache write, broadcast and publish, so a
# blackholed Redis cannot park a lane (or shutdown) forever.
_DELIVERY_TIMEOUT_SECS = 10.0
# Budget for a commit's LLM stages (correction + translation), measured from when
# correction starts. Without it a hung provider holds one commit for every retry
# of every stage (minutes), and the unbounded commit queue behind it never
# drains. Correction is capped at _COMMIT_CORRECT_SECS so translation keeps at
# least one full durable attempt; a stage that overruns falls back exactly like a
# failed call (raw transcript / last partial translation). The Redis/Mongo context
# lookups around these stages are bounded by their clients' own timeouts, not here.
_COMMIT_CORRECT_SECS = 20.0
_COMMIT_LLM_BUDGET_SECS = 2 * DURABLE_READ_TIMEOUT
# How long stop() waits for accepted commits: the in-flight commit's LLM budget
# plus its delivery (its context lookups are extra, see above). A deeper backlog
# is dropped and logged rather than holding shutdown open.
_COMMIT_DRAIN_SECS = _COMMIT_LLM_BUDGET_SECS + _DELIVERY_TIMEOUT_SECS
# Commit backlog depth worth a warning: translation is falling behind speech.
# Doubles after each warning until the backlog empties.
_COMMIT_BACKLOG_WARN = 20
# Longest the translated-partial lane waits behind outstanding commits, counted
# from its first park since the last dispatch. Neither a newer partial replacing
# the parked one nor a commit closing its segment restarts the clock, so a model
# that stays slower than speech still gets a translated partial out this often.
_PARTIAL_PARK_MAX_SECS = 3.0


# Outcomes of TranslationQueueManager.classify(): translate it, broadcast the source
# text alone (the flow shows every partial, translation stays on its own interval),
# or drop it because its segment is already closed.
GATE_DISPATCH = "dispatch"
GATE_FLOW_ONLY = "flow_only"
GATE_DROP = "drop"


def segment_start(transcription) -> float | None:
    """Identity of the segment a transcription belongs to, or None if unusable.

    scribe clears seg_start_time on every commit, so all partials of a segment
    and the commit that closes it share one start_time, and each segment scribe
    opens gets a strictly larger one. That makes start_time the segment id, and
    `a <= b` read as "segment a is the same as, or older than, segment b".
    """
    start = (transcription or {}).get("start_time")
    return float(start) if is_finite_number(start) else None


def carried_partial_result(cached_partial, transcription) -> dict:
    """The cached partial's result, but only if it belongs to `transcription`'s segment.

    An older segment's result must not carry over: as translator context it asks the
    LLM to continue a sentence that already ended, and on the broadcast path it would
    show that translation twice (parked line + live line).
    """
    cached_partial = cached_partial or {}
    if segment_start(cached_partial) != segment_start(transcription):
        return {}
    return cached_partial.get("result") or {}


# ---------------------------------------------------------------------------
# MongoDB helpers
# ---------------------------------------------------------------------------

async def _save_room_field_to_mongo(session_id: str, field: str, value):
    try:
        await rooms_collection.update_one({"sid": session_id}, {"$set": {field: value}})
    except Exception as e:
        log_exception(logger, e, f"MongoDB set {field} error")


# ---------------------------------------------------------------------------
# Session: languages
# ---------------------------------------------------------------------------

async def get_session_languages(redis_client, session_id) -> list[str]:
    """Return the session's effective translate languages.

    Stored list (an empty list included) falls back to MongoDB, and only a
    missing value falls back to config. It is capped to the owner's per-session
    language limit (the first N win) so every consumer - translation,
    retranslation, glossary lookup, the panel - sees the same set.
    """
    languages = await _get_stored_session_languages(redis_client, session_id)
    limit = await get_session_max_languages(redis_client, session_id)
    return languages[:limit] if limit else languages


async def _get_stored_session_languages(redis_client, session_id) -> list[str]:
    try:
        raw = await redis_client.get(f"languages:{session_id}")
        if raw:
            return json.loads(raw)
    except Exception as e:
        log_exception(logger, e, "Redis get languages error")

    try:
        room = await rooms_collection.find_one({"sid": session_id}, {"languages": 1})
        langs = (room or {}).get("languages")
        if isinstance(langs, list):
            await redis_client.set(f"languages:{session_id}", json.dumps(langs), ex=86400)
            return langs
    except Exception as e:
        log_exception(logger, e, "MongoDB get languages error")

    languages_env = REALTIME_SETTINGS.get('TRANSLATE_LANGUAGES', '')
    return [lang.strip() for lang in languages_env.split(',') if lang.strip()]


async def save_session_languages(redis_client, session_id, languages: list[str]):
    """Persist translate languages for a session in Redis and MongoDB."""
    try:
        await redis_client.set(f"languages:{session_id}", json.dumps(languages), ex=86400)
    except Exception as e:
        log_exception(logger, e, "Redis set languages error")
    asyncio.create_task(_save_room_field_to_mongo(session_id, "languages", languages))


# ---------------------------------------------------------------------------
# Session: string field helpers (Redis + MongoDB)
# ---------------------------------------------------------------------------

async def _get_session_string_field(redis_client, session_id, field: str) -> str:
    key = f"{field}:{session_id}"
    try:
        raw = await redis_client.get(key)
        if raw is not None:
            return raw.decode() if isinstance(raw, bytes) else raw
    except Exception as e:
        log_exception(logger, e, f"Redis get {field} error")

    value = ""
    try:
        room = await rooms_collection.find_one({"sid": session_id}, {field: 1})
        value = (room or {}).get(field) or ""
    except Exception as e:
        log_exception(logger, e, f"MongoDB get {field} error")

    try:
        await redis_client.set(key, value, ex=86400)
    except Exception:
        pass

    return value


async def _get_session_json_field(redis_client, session_id, field: str, normalize) -> list:
    """Read a JSON-encoded session field, normalizing whatever shape is stored.

    Redis is the live copy; MongoDB is the durable fallback that re-warms it.
    `normalize` owns format migration, so a legacy document is upgraded on read.
    """
    key = f"{field}:{session_id}"
    try:
        raw = await redis_client.get(key)
        if raw:
            return normalize(json.loads(raw))
    except Exception as e:
        log_exception(logger, e, f"Redis get {field} error")

    try:
        room = await rooms_collection.find_one({"sid": session_id}, {field: 1})
        if room and room.get(field) is not None:
            value = normalize(room[field])
            await redis_client.set(key, json.dumps(value), ex=86400)
            return value
    except Exception as e:
        log_exception(logger, e, f"MongoDB get {field} error")

    return []


async def _save_session_json_field(redis_client, session_id, field: str, value):
    try:
        await redis_client.set(f"{field}:{session_id}", json.dumps(value), ex=86400)
    except Exception as e:
        log_exception(logger, e, f"Redis set {field} error")
    asyncio.create_task(_save_room_field_to_mongo(session_id, field, value))


async def _save_session_string_field(redis_client, session_id, field: str, value: str):
    key = f"{field}:{session_id}"
    try:
        if value:
            await redis_client.set(key, value, ex=86400)
        else:
            await redis_client.delete(key)
    except Exception as e:
        log_exception(logger, e, f"Redis set {field} error")
    asyncio.create_task(_save_room_field_to_mongo(session_id, field, value))


async def get_session_auto_keywords(redis_client, session_id) -> bool:
    """Whether AI keyword extraction from committed lines is enabled (default True)."""
    key = f"auto_keywords:{session_id}"
    try:
        raw = await redis_client.get(key)
        if raw is not None:
            text = raw.decode() if isinstance(raw, bytes) else str(raw)
            if text in ("0", "false", "False"):
                return False
            if text in ("1", "true", "True"):
                return True
    except Exception as e:
        log_exception(logger, e, "Redis get auto_keywords error")

    enabled = True
    try:
        room = await rooms_collection.find_one({"sid": session_id}, {"auto_keywords": 1})
        if room and isinstance(room.get("auto_keywords"), bool):
            enabled = room["auto_keywords"]
    except Exception as e:
        log_exception(logger, e, "MongoDB get auto_keywords error")

    try:
        await redis_client.set(key, "1" if enabled else "0", ex=86400)
    except Exception:
        pass

    return enabled


async def save_session_auto_keywords(redis_client, session_id, enabled: bool):
    """Persist the per-session auto_keywords switch in Redis and MongoDB."""
    enabled = bool(enabled)
    try:
        await redis_client.set(f"auto_keywords:{session_id}", "1" if enabled else "0", ex=86400)
    except Exception as e:
        log_exception(logger, e, "Redis set auto_keywords error")
    asyncio.create_task(_save_room_field_to_mongo(session_id, "auto_keywords", enabled))


# ---------------------------------------------------------------------------
# Session: scribe language
# ---------------------------------------------------------------------------

async def get_session_scribe_language(redis_client, session_id) -> str:
    return await _get_session_string_field(redis_client, session_id, "scribe_language")


async def save_session_scribe_language(redis_client, session_id, language: str):
    await _save_session_string_field(redis_client, session_id, "scribe_language", language)


# ---------------------------------------------------------------------------
# Session: speech-to-text provider
# ---------------------------------------------------------------------------

async def get_session_stt_provider(redis_client, session_id) -> str:
    """Which engine transcribes this session ('' = the deployment's STT_PROVIDER)."""
    return await _get_session_string_field(redis_client, session_id, "stt_provider")


async def save_session_stt_provider(redis_client, session_id, provider: str):
    await _save_session_string_field(redis_client, session_id, "stt_provider", provider)


# ---------------------------------------------------------------------------
# Session: per-account overrides (ai_provider, partial_interval, max_languages)
# ---------------------------------------------------------------------------

# Owner overrides cached per session in Redis (key "<field>:<sid>"). The admin
# settings endpoint deletes these keys when it changes the matching field.
CACHED_OWNER_OVERRIDES = ("ai_provider", "max_languages")


async def _resolve_owner_overrides(session_id) -> dict:
    """Resolve the room owner's per-account override fields from the users
    collection. Returns {} when there is no room/owner."""
    try:
        room = await rooms_collection.find_one(
            {"sid": session_id}, {"admin_email": 1, "admin_uid": 1}
        )
        if not room:
            return {}
        email = room.get("admin_email")
        if not email and room.get("admin_uid"):
            doc = await users_collection.find_one({"user_uid": room["admin_uid"]}, {"email": 1})
            email = doc.get("email") if doc else None
        if not email:
            return {}
        user = await users_collection.find_one(
            {"email": email.lower()}, {"ai_provider": 1, "partial_interval": 1, "max_languages": 1}
        )
        return user or {}
    except Exception as e:
        log_exception(logger, e, "Resolve owner overrides error")
        return {}


async def get_session_ai_provider(redis_client, session_id) -> str:
    """Return the owner's AI provider override for the session ('' = use default).
    Cached in Redis to keep the translation hot path off MongoDB."""
    key = f"ai_provider:{session_id}"
    try:
        cached = await redis_client.get(key)
        if cached is not None:
            return cached
    except Exception:
        pass
    provider = (await _resolve_owner_overrides(session_id)).get("ai_provider") or ""
    try:
        await redis_client.set(key, provider, ex=86400)
    except Exception:
        pass
    return provider


async def get_session_partial_interval(session_id) -> float | None:
    """Return the owner's partial-transcript interval override (None = config default)."""
    pi = (await _resolve_owner_overrides(session_id)).get("partial_interval")
    return pi if isinstance(pi, (int, float)) and not isinstance(pi, bool) else None


async def get_session_max_languages(redis_client, session_id) -> int:
    """Return the owner's max translate languages per session (0 = unlimited).
    Cached in Redis because get_session_languages runs on the translation hot path."""
    key = f"max_languages:{session_id}"
    try:
        cached = await redis_client.get(key)
        if cached is not None:
            return max(int(cached), 0)
    except Exception:
        pass  # Redis down or a malformed value: re-resolve from the owner below
    limit = (await _resolve_owner_overrides(session_id)).get("max_languages")
    limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else 0
    try:
        await redis_client.set(key, limit, ex=86400)
    except Exception:
        pass
    return limit


# ---------------------------------------------------------------------------
# Session: translate tone
# ---------------------------------------------------------------------------

async def get_session_translate_tone(redis_client, session_id) -> str:
    return await _get_session_string_field(redis_client, session_id, "translate_tone")


async def save_session_translate_tone(redis_client, session_id, tone: str):
    await _save_session_string_field(redis_client, session_id, "translate_tone", tone)


# ---------------------------------------------------------------------------
# Session: keywords
# ---------------------------------------------------------------------------

def _default_keywords() -> dict[str, int]:
    common_prompt = REALTIME_SETTINGS.get('COMMON_PROMPT', '')
    return {k.strip(): 1 for k in common_prompt.split(',') if k.strip()}


async def save_current_keywords(redis_client, session_id, keywords: dict[str, int]):
    try:
        await redis_client.set(f"keywords:{session_id}", json.dumps(keywords), ex=86400)
    except Exception as e:
        log_exception(logger, e, "Redis set keywords error")
    asyncio.create_task(_save_room_field_to_mongo(session_id, "keywords", keywords))


async def get_keywords_and_locked(redis_client, session_id) -> tuple[dict[str, int], list[str]]:
    """Fetch current keywords and locked keywords in a single Redis round-trip via mget."""
    try:
        kw_raw, locked_raw = await redis_client.mget(
            f"keywords:{session_id}",
            f"locked_keywords:{session_id}",
        )
        if kw_raw or locked_raw:
            locked = json.loads(locked_raw) if locked_raw else []
            if kw_raw:
                data = json.loads(kw_raw)
                keywords = data if isinstance(data, dict) else {kw: 1 for kw in data if isinstance(kw, str)}
            else:
                keywords = _default_keywords()
                if not locked:
                    locked = list(keywords.keys())
            return keywords, locked
    except Exception as e:
        log_exception(logger, e, "Redis mget keywords error")

    try:
        room = await rooms_collection.find_one({"sid": session_id}, {"keywords": 1, "locked_keywords": 1})
        if room and (room.get("keywords") or room.get("locked_keywords")):
            keywords_raw = room.get("keywords") or {}
            keywords = keywords_raw if isinstance(keywords_raw, dict) else {kw: 1 for kw in keywords_raw if isinstance(kw, str)}
            locked = room.get("locked_keywords") or []
            await redis_client.mset({
                f"keywords:{session_id}": json.dumps(keywords),
                f"locked_keywords:{session_id}": json.dumps(locked),
            })
            await redis_client.expire(f"keywords:{session_id}", 86400)
            await redis_client.expire(f"locked_keywords:{session_id}", 86400)
            return keywords, locked
    except Exception as e:
        log_exception(logger, e, "MongoDB get keywords error")

    defaults = _default_keywords()
    return defaults, list(defaults.keys())


async def save_locked_keywords(redis_client, session_id, locked_keywords: list[str]):
    """Persist the locked keywords list for a session."""
    try:
        await redis_client.set(f"locked_keywords:{session_id}", json.dumps(locked_keywords), ex=86400)
    except Exception as e:
        log_exception(logger, e, "Redis set locked_keywords error")
    asyncio.create_task(_save_room_field_to_mongo(session_id, "locked_keywords", locked_keywords))


# ---------------------------------------------------------------------------
# Session: text dictionary (user-defined direct replacements)
# ---------------------------------------------------------------------------

# Reserved target meaning "replace in the source transcript"; never a language code.
FLOW_TARGET = "flow"
# Carries the corrected line when the room has no target languages.
SOURCE_LANGUAGE = "source"

def normalize_text_dictionary(data) -> list[dict[str, str]]:
    """Normalize stored text-dictionary data into a rule list.

    Each rule is ``{"from", "to", "target"}`` where ``target`` is
    ``FLOW_TARGET`` (replace in the source transcript) or a language code
    (replace in that language's translated output). Accepts the legacy
    ``{from: to}`` dict format and migrates it to flow-scoped rules.
    """
    out: list[dict[str, str]] = []
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(k, str) and isinstance(v, str) and k:
                out.append({"from": k, "to": v, "target": FLOW_TARGET})
    elif isinstance(data, list):
        for e in data:
            if not isinstance(e, dict):
                continue
            src, dst, target = e.get("from"), e.get("to"), e.get("target", FLOW_TARGET)
            if isinstance(src, str) and isinstance(dst, str) and src and isinstance(target, str):
                out.append({"from": src, "to": dst, "target": target or FLOW_TARGET})
    return out


def split_text_dictionary(rules: list[dict[str, str]]) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Partition rules into a flow map (source text) and per-language maps."""
    flow_map: dict[str, str] = {}
    by_lang: dict[str, dict[str, str]] = {}
    for r in rules:
        src = r.get("from") or ""
        dst = r.get("to") or ""
        target = r.get("target") or FLOW_TARGET
        if not src:
            continue
        if target == FLOW_TARGET:
            flow_map[src] = dst
        else:
            by_lang.setdefault(target, {})[src] = dst
    return flow_map, by_lang


async def get_text_dictionary(redis_client, session_id) -> list[dict[str, str]]:
    """Return the user-defined text replacement rules for a session."""
    return await _get_session_json_field(
        redis_client, session_id, "text_dictionary", normalize_text_dictionary
    )


async def get_language_maps(redis_client, session_id) -> dict[str, dict[str, str]]:
    """Per-language replacement maps for a session (flow/source rules dropped)."""
    _flow_map, by_lang = split_text_dictionary(await get_text_dictionary(redis_client, session_id))
    return by_lang


async def save_text_dictionary(redis_client, session_id, rules: list[dict[str, str]]):
    """Persist the user-defined text replacement rules for a session."""
    await _save_session_json_field(redis_client, session_id, "text_dictionary", rules)


def apply_text_dictionary(text: str, mapping: dict[str, str]) -> str:
    """Apply user-defined direct text replacements. Longer keys win on overlap."""
    if not text or not mapping:
        return text
    for src in sorted(mapping.keys(), key=len, reverse=True):
        if src:
            text = text.replace(src, mapping[src])
    return text


# ---------------------------------------------------------------------------
# Session: glossary (multilingual term table)
# ---------------------------------------------------------------------------
#
# A glossary entry is one term written in several languages, e.g.
#   {"en-US": "example", "zh-Hant-TW": "範例", "ja-JP": "例文"}
# Before translating into language L, every other spelling in the entry is
# swapped for L's spelling in the *source text handed to the LLM*, so the model
# sees the wanted term already in place. This is deliberately separate from the
# text dictionary: that one rewrites the translated output, which can never fire
# for a cross-language term (the English word is long gone by then), and running
# both over the same string would double-apply (`str.replace` is not idempotent).

GLOSSARY_MAX_ENTRIES = 500      # API cap; panel.html mirrors it to reject before POSTing
GLOSSARY_MAX_LANGS = 20         # spellings per entry
GLOSSARY_MAX_TERM_LEN = 200     # per language code and per spelling
_GLOSSARY_KEYWORD_CAP = 100     # max glossary spellings added to the correction prompt and STT keyterms

# Shape of a BCP-47 code (en-US, zh-Hant-TW). Only applied to machine-generated
# entries: hand-written and imported ones are the user's business, and a typo
# there already shows up in the panel as an `unused` badge.
LANGUAGE_CODE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8}){0,4}$")


def normalize_glossary(data) -> list[dict[str, str]]:
    """Normalize stored glossary data into a list of term entries.

    Each entry maps a language code to that language's spelling. Entries with
    fewer than two non-empty spellings are dropped: with only one there is
    nothing to replace.
    """
    out: list[dict[str, str]] = []
    if not isinstance(data, list):
        return out
    for e in data:
        if not isinstance(e, dict):
            continue
        entry = {
            k: v.strip()
            for k, v in e.items()
            if isinstance(k, str) and k and isinstance(v, str) and v.strip()
        }
        if len(entry) >= 2:
            out.append(entry)
    return out


def normalize_generated_glossary_entry(entry) -> dict[str, str]:
    """Clean one machine-generated entry down to what the glossary can store.

    Stricter than `normalize_glossary`, which trusts that a human wrote the file:
    keys here must look like language codes, because a model that finds nothing
    sometimes keys a spelling by the term itself. The caps that `POST /glossary`
    would reject outright are trimmed instead — a chatty answer should not make
    the user's whole save fail later.
    """
    cleaned = normalize_glossary([entry])
    if not cleaned:
        return {}
    out: dict[str, str] = {}
    for lang, spelling in cleaned[0].items():
        if not LANGUAGE_CODE_RE.match(lang) or len(spelling) > GLOSSARY_MAX_TERM_LEN:
            continue
        out[lang] = spelling
        if len(out) >= GLOSSARY_MAX_LANGS:
            break
    return out


async def get_glossary(redis_client, session_id) -> list[dict[str, str]]:
    """Return the multilingual glossary entries for a session."""
    return await _get_session_json_field(redis_client, session_id, "glossary", normalize_glossary)


async def save_glossary(redis_client, session_id, entries: list[dict[str, str]]):
    """Persist the multilingual glossary entries for a session."""
    await _save_session_json_field(redis_client, session_id, "glossary", entries)


def build_glossary_map(entries: list[dict[str, str]], language: str) -> dict[str, str]:
    """Source-spelling -> target-spelling map for one target language.

    Every other language's spelling in an entry becomes a source, so a mixed-
    language speaker is covered without having to declare which language the
    audio is in. First entry wins on a collision, so import order can't make an
    already-working term start resolving somewhere else.
    """
    mapping: dict[str, str] = {}
    for entry in entries:
        dst = entry.get(language)
        if not dst:
            continue
        for lang, src in entry.items():
            if lang == language or not src or src == dst:
                continue
            mapping.setdefault(src, dst)
    return mapping


def glossary_entry_is_inert(entry: dict[str, str]) -> bool:
    """True when an entry can never swap anything, so storing it is pointless.

    `build_glossary_map` skips a source spelling equal to its target, so an entry
    down to one spelling, or one whose languages all write the term the same way,
    produces an empty map for every target language.
    """
    return len({spelling.casefold() for spelling in entry.values()}) < 2


def _glossary_language_family(tag: str) -> str | None:
    """The language a glossary key or scribe language belongs to, for matching
    the two; Cantonese counts as Chinese, since both are written in Han."""
    code = elevenlabs_language(tag)
    return "zho" if code == "yue" else code


def _glossary_entry_score(entry: dict[str, str], folded_scores: dict[str, int]) -> int:
    """Score a glossary entry from case-folded keyword scores.

    Positive scores across distinct spellings of the entry are summed so mentions
    in multiple languages combine. If no spelling has a positive score, fall back
    to the highest matched score (decayed negative) so unmentioned spellings do
    not pull down mentioned ones; unmatched entries score 0.
    """
    unique_keys = {term.casefold() for term in entry.values() if term}
    matched = [folded_scores[k] for k in unique_keys if k in folded_scores]
    if not matched:
        return 0
    positives = [s for s in matched if s > 0]
    return sum(positives) if positives else max(matched)


def glossary_keywords(entries: list[dict[str, str]], source_language: str = "",
                      cap: int = _GLOSSARY_KEYWORD_CAP,
                      scores: Mapping[str, int] | None = None) -> list[str]:
    """Glossary spellings for the correction pass, deduped in priority order.

    When `scores` is provided, entries are stably sorted by descending
    `_glossary_entry_score` so frequently mentioned terms survive the cap and
    ties keep their original storage order.

    Fed to the correction pass: a glossary swap is a literal match, so a name the
    ASR mangles ("Shaun Gow" for "Sean Gau") never matches and the term silently
    does nothing. Showing the corrector the wanted spellings gives it the chance
    to fix the name first, which is what the swap then keys off.

    With a forced source language, only that language's spellings and English
    ones are kept: the corrector would otherwise rewrite the source line into a
    target language's spelling. An unrecognised source language keeps them all.
    """
    folded_scores: dict[str, int] = {}
    if scores:
        for kw, score in scores.items():
            key = kw.casefold()
            if key not in folded_scores or score > folded_scores[key]:
                folded_scores[key] = score
    ordered_entries = (
        sorted(entries, key=lambda e: _glossary_entry_score(e, folded_scores), reverse=True)
        if folded_scores else entries
    )
    source = _glossary_language_family(source_language)
    keep = {source, "eng"} if source else None
    out: list[str] = []
    seen: set[str] = set()
    for entry in ordered_entries:
        for lang, term in entry.items():
            if keep is not None and _glossary_language_family(lang) not in keep:
                continue
            if term in seen:
                continue
            seen.add(term)
            out.append(term)
            if len(out) >= cap:
                return out
    return out


def with_glossary_keywords(keywords, entries: list[dict[str, str]], source_language: str = "",
                           scores: Mapping[str, int] | None = None) -> list[str]:
    """`keywords` followed by the glossary spellings for `source_language` they
    do not already hold.

    Used for the corrector's keyword list and for STT keyterms. The providers cap
    keyterms, so the keywords (pins) come first and glossary spellings fill what
    room is left.
    """
    out = list(keywords)
    return out + [t for t in glossary_keywords(entries, source_language, scores=scores) if t not in out]


@lru_cache(maxsize=64)
def _compile_glossary(items: tuple[tuple[str, str], ...]):
    """Compile a glossary map into (pattern, casefolded lookup).

    Longest source first so `AI Agent` wins over `AI`. Sources that start/end
    with an ASCII alphanumeric get word-boundary lookarounds (`example` must not
    match inside `examples`); CJK has no word boundaries, so those stay plain
    substrings.
    """
    parts = []
    lookup: dict[str, str] = {}
    for src, dst in sorted(items, key=lambda kv: len(kv[0]), reverse=True):
        lookup.setdefault(src.casefold(), dst)
        p = re.escape(src)
        if src[0].isascii() and src[0].isalnum():
            p = r"(?<![A-Za-z0-9_])" + p
        if src[-1].isascii() and src[-1].isalnum():
            p = p + r"(?![A-Za-z0-9_])"
        parts.append(p)
    return re.compile("|".join(parts), re.IGNORECASE), lookup


def apply_glossary(text: str, mapping: dict[str, str]) -> str:
    """Replace glossary source spellings in `text` with the target spellings.

    One single-pass regex rather than repeated `str.replace`, so a replacement
    can never be re-matched by a later rule (`{A: B, B: C}` turns A into B, not C).
    """
    if not text or not mapping:
        return text
    # build_glossary_map walks the entries in a fixed order, so the plain items
    # tuple is already a stable cache key — no need to sort it on every partial.
    pattern, lookup = _compile_glossary(tuple(mapping.items()))
    return pattern.sub(lambda m: lookup.get(m.group(0).casefold(), m.group(0)), text)


# ---------------------------------------------------------------------------
# Keyword reranking (background task)
# ---------------------------------------------------------------------------

def rank_keywords(keywords: dict[str, int], locked_list: list[str], cap: int) -> dict[str, int]:
    """
    Order keywords pinned-first, then by score descending, capped to `cap`.
    Only the unpinned tail is trimmed, so a pin is never dropped by the cap.
    Keyed off locked_list rather than the score map so a freshly pinned keyword
    that has not been scored yet is restored instead of lost.
    """
    pinned = {kw: keywords.get(kw, 1) for kw in locked_list}
    unpinned = sorted(
        ((kw, v) for kw, v in keywords.items() if kw not in pinned),
        key=lambda x: x[1], reverse=True,
    )
    return {
        **dict(sorted(pinned.items(), key=lambda x: x[1], reverse=True)),
        **dict(unpinned[:max(0, cap - len(pinned))]),
    }


_on_keywords_reranked = None


def set_keywords_reranked_callback(callback) -> None:
    """Register an async callback invoked after `rerank_keywords` saves scores."""
    global _on_keywords_reranked
    _on_keywords_reranked = callback


async def rerank_keywords(
    redis_client,
    session_id,
    extraction_context: dict[str, int] | None,
    recent_text: str,
    provider: str | None = None,
    extract: bool | None = None,
):
    """
    When `extract` is enabled (or unset and the session setting is enabled),
    extract new special nouns/names from recent_text; always increment/decrement
    keyword counts by presence in text. A mentioned keyword with a negative score
    is reset to 0 before the increment, so only a keyword left unmentioned for 100
    consecutive rounds gets dropped. `extraction_context` is the caller's
    keyword snapshot, used only to prime extraction; the state that gets rewritten
    is re-read from Redis. Locked keywords are always preserved: they never decay
    and are never trimmed.
    """
    if extract is None:
        extract = await get_session_auto_keywords(redis_client, session_id)
    new_kws = []
    if extract:
        translator = get_translator(provider)
        try:
            new_kws = await translator.extract_keywords(recent_text, extraction_context or {})
        except Exception as e:
            log_exception(logger, e, "Keyword extraction error")

    # Re-read instead of writing back the caller's snapshot: extraction and the
    # translation before it take seconds, and the panel may have added, removed
    # or pinned keywords meanwhile. Saving the stale snapshot would drop those.
    keywords, locked_list = await get_keywords_and_locked(redis_client, session_id)
    locked_set = set(locked_list)

    for kw in new_kws:
        if isinstance(kw, str) and kw not in keywords:
            keywords[kw] = 1

    recent_lower = recent_text.lower()
    for kw in list(keywords.keys()):
        if kw.lower() in recent_lower:
            keywords[kw] = max(keywords[kw], 0) + 1
        elif kw not in locked_set:
            # Pinned keywords never decay: going unmentioned is not evidence
            # against a keyword the user explicitly asked us to keep.
            keywords[kw] -= 1

    kept = {kw: v for kw, v in keywords.items() if v > -100 or kw in locked_set}
    trimmed_final = rank_keywords(kept, locked_list, _KEYWORD_STORE_CAP)
    await save_current_keywords(redis_client, session_id, trimmed_final)
    logger.debug("keywords saved (%d, %d pinned): %s", len(trimmed_final), len(locked_list), trimmed_final)
    if _on_keywords_reranked is not None:
        try:
            await _on_keywords_reranked(session_id)
        except Exception as e:
            log_exception(logger, e, "Keywords reranked callback error")


# ---------------------------------------------------------------------------
# Main translation entry point
# ---------------------------------------------------------------------------

async def translate_line(
    translator,
    *,
    text: str,
    language: str,
    context: str,
    prev_translation: str,
    keywords,
    tone: str,
    scribe_language: str,
    glossary: list,
    lang_map: dict | None,
    commit: bool,
    deadline: float | None = None,
) -> str | None:
    """Translate one corrected line into `language`. Returns None on failure.

    `keywords` are the ranked (pinned) keywords; only those the line mentions
    reach the translator. `deadline` is an event-loop time (asyncio.timeout_at).
    """
    # Apply language-scoped replacements to the prior committed context and
    # previous partial too, so the LLM sees consistent terms (and won't "undo"
    # the replacement).
    if lang_map:
        prev_translation = apply_text_dictionary(prev_translation, lang_map)
        context = apply_text_dictionary(context, lang_map)
    # Glossary swaps happen only on the text handed to the LLM: the source
    # transcript and the shared corrected line stay untouched, so the flow panel
    # and keyword reranking still see what was actually said.
    src_text = apply_glossary(text, build_glossary_map(glossary, language))
    # The translator only sees keywords and glossary terms the line mentions: a
    # list unrelated to the input is what models echo back instead of
    # translating it. The swapped-in spellings are listed as fixed terms, or a
    # name like "Damn True Festival" reads as an interjection and gets
    # punctuated or reworded; a keyword already listed there isn't repeated.
    src_lower = src_text.lower()
    terms: list[str] = []
    for entry in glossary:
        dst = entry.get(language)
        if dst and dst not in terms and dst.lower() in src_lower:
            terms.append(dst)
    mentioned = ", ".join(kw for kw in keywords if kw not in terms and kw.lower() in src_lower)
    try:
        async with asyncio.timeout_at(deadline):
            out = await translator.translate(
                text=src_text,
                language=language,
                context=context,
                prev_translation=prev_translation,
                keywords=mentioned,
                terms=", ".join(terms),
                tone=tone,
                commit=commit,
                source=scribe_language,
            )
    except Exception as e:
        log_exception(logger, e, f"Translation error for {language}")
        return None
    if out is None:
        return None
    out_text = _normalize_chinese_output(out, language)
    if lang_map:
        out_text = apply_text_dictionary(out_text, lang_map)
    return out_text


async def translate_committed_language(
    session_id: str,
    corrected: str,
    language: str,
    context_segments: list[dict],
    redis_client,
) -> str | None:
    """Translate an edited committed line into one language, which need not be
    one of the session's active languages. Persists nothing and does not rerank
    keywords; the caller decides what to do with the text."""
    provider = await get_session_ai_provider(redis_client, session_id) or None
    translator = get_translator(provider)
    text_dict, (current_keywords, locked_list), tone, scribe_language, glossary = await asyncio.gather(
        get_text_dictionary(redis_client, session_id),
        get_keywords_and_locked(redis_client, session_id),
        get_session_translate_tone(redis_client, session_id),
        get_session_scribe_language(redis_client, session_id),
        get_glossary(redis_client, session_id),
    )
    _, lang_maps = split_text_dictionary(text_dict)
    # Earlier lines in this language only; a line without one adds nothing.
    context = " ".join(
        text
        for seg in context_segments
        if (text := ((seg.get("result") or {}).get("translated") or {}).get(language, ""))
    ).strip()
    return await translate_line(
        translator,
        text=corrected,
        language=language,
        context=context,
        prev_translation="",
        keywords=rank_keywords(current_keywords, locked_list, _KEYWORD_PROMPT_CAP),
        tone=tone,
        scribe_language=scribe_language,
        glossary=glossary,
        lang_map=lang_maps.get(language),
        commit=True,
        deadline=asyncio.get_running_loop().time() + _COMMIT_LLM_BUDGET_SECS,
    )


async def translate_transcription(
    session_id,
    data: dict,
    cached_data: dict,
    redis_client,
    skip_correction,
    *,
    corrected_override: str | None = None,
):
    """
    data: the new transcription segment, e.g. {"partial": True, "text": "..."}
    cached_data: the history `{"transcriptions": [...]}`
    """
    provider = await get_session_ai_provider(redis_client, session_id) or None
    translator = get_translator(provider)

    languages = await get_session_languages(redis_client, session_id)

    authoritative_correction = corrected_override is not None
    partial = False if authoritative_correction else data.get("partial") is True
    text = data.get("text", None)
    if not text:
        return data

    text_dict = await get_text_dictionary(redis_client, session_id)
    flow_map, lang_maps = split_text_dictionary(text_dict)
    if flow_map and not authoritative_correction:
        text = apply_text_dictionary(text, flow_map)
        data["text"] = text

    # Blank text (whitespace from STT, or a flow rule that removes the whole
    # line) never reaches the LLM: with nothing to correct or translate, models
    # answer with prompt content such as the keyword list. Very short partials do
    # the same, so they wait for more text; a commit of any length is sent.
    llm_input = corrected_override if authoritative_correction else text
    if not llm_input.strip() or (partial and approx_word_count(text) < _PARTIAL_MIN_WORDS):
        return data

    (current_keywords, locked_list), tone, scribe_language, glossary = await asyncio.gather(
        get_keywords_and_locked(redis_client, session_id),
        get_session_translate_tone(redis_client, session_id),
        get_session_scribe_language(redis_client, session_id),
        get_glossary(redis_client, session_id),
    )
    # Pinned keywords first, then the best-scored AI-extracted ones up to
    # _KEYWORD_PROMPT_CAP (pins are never capped). The translator further keeps
    # only those its input mentions.
    ranked = rank_keywords(current_keywords, locked_list, _KEYWORD_PROMPT_CAP)
    # Glossary spellings join only the corrector's keywords: the translator gets
    # the term swapped into its input and listed as a fixed term (translate_line),
    # so repeating the other languages' spellings there would just be noise.
    correct_keywords = ', '.join(
        with_glossary_keywords(ranked, glossary, scribe_language, scores=current_keywords)
    )

    translated_lists = {language: [] for language in languages}
    for transcription in cached_data.get("transcriptions", []):
        if "result" in transcription:
            translated_dict = transcription["result"].get("translated", {})
            for language in languages:
                translated_lists[language].append(translated_dict.get(language, ""))

    translated_context = {lang: ' '.join(translated_lists[lang]) for lang in languages}
    # Previous partial's result, so the in-progress line stays consistent instead of
    # being re-edited on each partial. Translation always uses it; correction only
    # on partials (see prev_corrected below).
    partial_result = carried_partial_result(cached_data.get("partial"), data)
    # A commit is corrected afresh: anchoring it to the partial's correction would
    # keep a name an early partial misheard and forced onto a keyword.
    prev_corrected = partial_result.get("corrected", "") if partial else ""

    result = {"corrected": corrected_override.strip() if authoritative_correction else text}

    # Partials need no deadline: they already fail fast on the hot-path budget.
    # Started here, after the context lookups, so correction's cap always fits.
    llm_deadline = None if partial else asyncio.get_running_loop().time() + _COMMIT_LLM_BUDGET_SECS

    # 1. Correction — skipped entirely for an authoritative source edit, which is
    # already the corrected line by definition.
    if not authoritative_correction:
        try:
            if not skip_correction:
                async with asyncio.timeout(None if partial else _COMMIT_CORRECT_SECS):
                    result["corrected"] = await translator.correct(
                        text=text,
                        prev_corrected=prev_corrected,
                        keywords=correct_keywords,
                        commit=not partial,
                    )
            else:
                result["corrected"] = text.strip()
        except Exception as e:
            log_exception(logger, e, "Correction error")

    # The correction LLM can reintroduce Simplified characters even when scribe
    # already handed us Traditional; re-apply the same s2tw gate scribe uses so
    # the flow (source) panel stays consistent downstream (translate + rerank).
    if not authoritative_correction and should_force_traditional(scribe_language):
        result["corrected"] = to_taiwan_traditional(result["corrected"])

    # 2. Parallel translations
    translated = {}

    async def _translation_worker(language):
        lang_map = lang_maps.get(language)
        pt_trans = partial_result.get("translated", {}).get(language, "")
        out_text = await translate_line(
            translator,
            text=result["corrected"],
            language=language,
            context=translated_context[language],
            prev_translation=pt_trans,
            keywords=ranked,
            tone=tone,
            scribe_language=scribe_language,
            glossary=glossary,
            lang_map=lang_map,
            commit=not partial,
            deadline=llm_deadline,
        )
        if out_text is None:
            # Invariant: must not write source-language text into translated[language].
            # Fall back to the last partial translation (with the language's
            # replacements, so it inherits the mapped text); for a committed segment
            # with no prior partial this is empty, which the viewer renders as a gap
            # marker rather than dropping the line entirely.
            if not partial:
                logger.warning(
                    "Commit translation unrecovered for %s (start=%s); storing last partial translation or empty",
                    language, data.get("start_time"),
                )
            if lang_map:
                pt_trans = apply_text_dictionary(pt_trans, lang_map)
            translated[language] = pt_trans or ""
            return
        translated[language] = out_text

    await asyncio.gather(*[_translation_worker(lang) for lang in languages])
    if not languages:
        # Transcription-only room: viewers, SRT export and the editor discover
        # languages from the translated keys, so the corrected line rides along.
        translated[SOURCE_LANGUAGE] = result["corrected"]

    if not partial and not authoritative_correction:
        # Only the prompt-sized top of the list is extraction reference, so its
        # prompt does not grow with the stored list.
        asyncio.create_task(
            rerank_keywords(redis_client, session_id, ranked, result["corrected"], provider)
        )

    result["translated"] = translated
    data["result"] = result
    return data


# ---------------------------------------------------------------------------
# Queue manager
# ---------------------------------------------------------------------------

class TranslationQueueManager:
    """Per-session translation lanes.

    Commits are durable history, so they own the provider first: while any commit
    is queued or translating, translated partials of later segments wait in their
    one replaceable slot (flow-only source updates keep broadcasting). On a slow
    model this lets the closing segment finish before the next one starts
    competing for the same backend. The wait is capped at _PARTIAL_PARK_MAX_SECS
    so a sustained backlog cannot silence translated partials until it drains.
    """

    def __init__(self, callback, cache_loader):
        self.callback = callback
        self.cache_loader = cache_loader
        self.partial_task = None
        self.flow_task = None
        # Each partial lane has one replaceable pending slot. This keeps input
        # bounded while preserving translated partial cadence separately from the
        # higher-frequency source-only flow updates.
        self._pending_partial = None
        self._pending_flow = None
        # Unbounded on purpose: an accepted commit is durable history, so a slow
        # model must back the queue up rather than evict a segment never stored.
        self.commit_queue = asyncio.Queue()
        # Commits queued or translating; translated partials park while non-zero.
        self._commits_outstanding = 0
        # Backlog depth that triggers the next "falling behind" warning.
        self._backlog_warn_at = _COMMIT_BACKLOG_WARN
        # When the partial lane first parked since its last dispatch (kept across
        # replacements and stale drops), and the timer that dispatches it at the cap.
        self._partial_parked_at: float | None = None
        self._park_timer: asyncio.TimerHandle | None = None
        # Most recently dispatched partial. Its text gates tiny extensions that would
        # only cause LLM rewrites without giving the reader new content; its segment
        # decides whether a commit gets to drop the claim.
        self._claimed_partial = None
        # Segment of each in-flight partial lane, so a commit tears down only work it
        # supersedes instead of killing the live segment's updates.
        self._inflight_partial_start: float | None = None
        self._inflight_flow_start: float | None = None
        # Segment of the newest commit accepted into the queue: everything at or
        # before it is superseded. Later segments' partials park until it is
        # translated (at most _PARTIAL_PARK_MAX_SECS), while their flow-only source
        # updates keep broadcasting.
        self._committed_through = float("-inf")
        self.is_running = False
        self.task = None

    def start(self):
        if self.is_running:
            return
        self.is_running = True
        self.task = asyncio.create_task(self._loop(), name="translation-commit-worker")

    async def stop(self):
        # Clearing is_running blocks new submissions and stops either lane from
        # rescheduling its pending item, so the drain below cannot be extended.
        self.is_running = False
        self._pending_partial = None
        self._clear_park()
        self._pending_flow = None
        self._claimed_partial = None
        self._inflight_partial_start = None
        self._inflight_flow_start = None
        self._committed_through = float("-inf")

        # Commits are history, and Scribe submits its last open segment from its own
        # stop(), so accepted commits are finished before the worker is cancelled.
        # Partials are replaceable snapshots and are dropped instead. Gated on the
        # outstanding count, not queue emptiness: the worker has already taken the
        # commit it is translating off the queue. The drain is bounded: it covers the
        # commit in flight (its LLM stages capped at _COMMIT_LLM_BUDGET_SECS), and
        # whatever backlog does not fit is dropped and logged rather than holding shutdown.
        if self.task is not None and self._commits_outstanding:
            try:
                async with asyncio.timeout(_COMMIT_DRAIN_SECS):
                    await self.commit_queue.join()
            except TimeoutError:
                logger.error(
                    "commit_queue drain timed out after %.1fs; dropping %d unstored commits",
                    _COMMIT_DRAIN_SECS,
                    self._commits_outstanding,
                )

        tasks = [
            task for task in (self.partial_task, self.flow_task, self.task)
            if task is not None
        ]
        self.partial_task = None
        self.flow_task = None
        self.task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        # A stopped manager is never restarted. Release queued commits immediately
        # instead of retaining their transcription data until garbage collection.
        while True:
            try:
                self.commit_queue.get_nowait()
                self.commit_queue.task_done()
            except asyncio.QueueEmpty:
                break

    def _superseded(self, start: float | None) -> bool:
        """True when a commit we already accepted closed the segment at `start`."""
        return start is not None and start <= self._committed_through

    def _stale(self, sync_data) -> bool:
        """True when this transcription's segment has already been committed."""
        return self._superseded(segment_start(sync_data))

    def _claimed_text(self) -> str:
        return (self._claimed_partial or {}).get("text", "") or ""

    def classify(self, sync_data):
        """Classify and claim a transcription in one event-loop step."""
        if sync_data.get("partial") is not True:
            return GATE_DISPATCH
        if self._stale(sync_data):
            return GATE_DROP
        if sync_data.get("flow_only"):
            return GATE_FLOW_ONLY
        new_text = sync_data.get("text", "") or ""
        delta = len(new_text) - len(self._claimed_text())
        # A shrinking text (negative delta) means ASR corrected itself, which is
        # always worth retranslating; only small growth is throttled.
        if 0 <= delta < _MIN_PARTIAL_DELTA_CHARS:
            return GATE_FLOW_ONLY
        self._claimed_partial = sync_data
        return GATE_DISPATCH

    def submit(self, session_id, sync_data, redis_client):
        """Accept an event without awaiting I/O.

        The caller is the Scribe receive loop, so submission must stay synchronous.
        Each partial lane keeps at most one in-flight and one pending item; commits
        are queued without eviction.
        """
        if not self.is_running:
            return

        decision = self.classify(sync_data)
        if decision == GATE_DROP:
            return

        if decision == GATE_FLOW_ONLY:
            flow_data = {**sync_data, "flow_only": True}
            item = (session_id, flow_data)
            if self.flow_task and not self.flow_task.done():
                self._pending_flow = item
            else:
                self._inflight_flow_start = segment_start(flow_data)
                self.flow_task = asyncio.create_task(
                    self._process_flow(*item), name=f"translation-flow-{session_id}"
                )
            return

        item = (session_id, sync_data, redis_client)
        if sync_data.get("partial") is True:
            self._pending_partial = item
            self._start_pending_partial()
            return

        start = segment_start(sync_data)
        if start is not None:
            self._committed_through = max(self._committed_through, start)

        if (self.partial_task and not self.partial_task.done()
                and self._superseded(self._inflight_partial_start)):
            self.partial_task.cancel()
        if (self.flow_task and not self.flow_task.done()
                and self._superseded(self._inflight_flow_start)):
            self.flow_task.cancel()
        # The park clock survives this: under a backlog, short segments would
        # otherwise each restart it and never get a translated partial out.
        if self._pending_partial is not None and self._stale(self._pending_partial[1]):
            self._pending_partial = None
        if self._pending_flow is not None and self._stale(self._pending_flow[1]):
            self._pending_flow = None
        if self._stale(self._claimed_partial):
            self._claimed_partial = None

        self._commits_outstanding += 1
        self.commit_queue.put_nowait(item)
        depth = self.commit_queue.qsize()
        if depth >= self._backlog_warn_at:
            logger.warning(
                "[commit_queue] %d commits waiting for session %s; translation is behind speech",
                depth,
                session_id,
            )
            self._backlog_warn_at *= 2

    def _clear_park(self):
        self._partial_parked_at = None
        if self._park_timer is not None:
            self._park_timer.cancel()
            self._park_timer = None

    def _park_expired(self):
        self._park_timer = None
        self._start_pending_partial()

    def _start_pending_partial(self):
        """Dispatch the parked partial once no partial is in flight and either no
        commit is outstanding or the lane has waited _PARTIAL_PARK_MAX_SECS since
        it last dispatched. Newer partials replace the parked one without
        restarting that clock; only a dispatch or an idle commit lane resets it."""
        pending = self._pending_partial
        if pending is None:
            if not self._commits_outstanding:
                self._clear_park()
            return
        loop = asyncio.get_running_loop()
        if self._partial_parked_at is None:
            self._partial_parked_at = loop.time()
        if self.partial_task is not None and not self.partial_task.done():
            return
        if self._commits_outstanding and self.is_running:
            wait = self._partial_parked_at + _PARTIAL_PARK_MAX_SECS - loop.time()
            if wait > 0:
                if self._park_timer is None:
                    self._park_timer = loop.call_later(wait, self._park_expired)
                return
        self._pending_partial = None
        if not self.is_running or self._stale(pending[1]):
            self.partial_task = None
            return
        self._clear_park()
        self._inflight_partial_start = segment_start(pending[1])
        self.partial_task = asyncio.create_task(
            self._process_partial(*pending), name=f"translation-partial-{pending[0]}"
        )

    async def _load_context(self, session_id):
        return await self.cache_loader(session_id, num_committed=5)

    async def _deliver(self, session_id, result_data):
        try:
            async with asyncio.timeout(_DELIVERY_TIMEOUT_SECS):
                await self.callback(session_id, result_data)
        except TimeoutError:
            logger.error(
                "Transcription delivery timed out after %.1fs for session %s",
                _DELIVERY_TIMEOUT_SECS,
                session_id,
            )
        except Exception as e:
            log_exception(logger, e, f"Transcription delivery error for session {session_id}")

    async def _loop(self):
        # Runs until cancelled by stop(), which drains accepted commits first.
        while True:
            item = await self.commit_queue.get()
            try:
                session_id, sync_data, redis_client = item
                cached_data = await self._load_context(session_id)
                await self._process(session_id, sync_data, cached_data, redis_client)
            except Exception as e:
                log_exception(logger, e, "Queue loop error")
            finally:
                self.commit_queue.task_done()
                self._commits_outstanding -= 1
                if not self._commits_outstanding:
                    self._backlog_warn_at = _COMMIT_BACKLOG_WARN
                self._start_pending_partial()

    async def _process_flow(self, session_id, sync_data):
        try:
            await self._deliver(session_id, sync_data)
        finally:
            pending, self._pending_flow = self._pending_flow, None
            self._inflight_flow_start = None
            if pending is not None and self.is_running and not self._stale(pending[1]):
                self._inflight_flow_start = segment_start(pending[1])
                self.flow_task = asyncio.create_task(
                    self._process_flow(*pending), name=f"translation-flow-{pending[0]}"
                )
            else:
                self.flow_task = None

    async def _process_partial(self, session_id, sync_data, redis_client):
        try:
            cached_data = await self._load_context(session_id)
            await self._process(session_id, sync_data, cached_data, redis_client)
        except Exception as e:
            log_exception(logger, e, f"Partial queue error for session {session_id}")
        finally:
            self._inflight_partial_start = None
            self.partial_task = None
            self._start_pending_partial()

    async def _process(self, session_id, sync_data, cached_data, redis_client):
        try:
            result_data = await translate_transcription(
                session_id,
                sync_data,
                cached_data,
                redis_client,
                skip_correction=REALTIME_SETTINGS.get("SKIP_CORRECTION", False),
            )
        except Exception as e:
            log_exception(logger, e, f"Process translation error for session {session_id}")
            return None

        await self._deliver(session_id, result_data)
        return result_data
