import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import app
import app.translation_service as ts
from app.scribe_manager import SCRIBE_MANAGERS


def _manager(provider: str, keyterms=()):
    return SCRIBE_MANAGERS[provider]("room", lambda *_args: None, keyterms=keyterms)


class _SetupSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def recv(self) -> str:
        return json.dumps({"setupComplete": {}})


class ProviderKeytermsTest(unittest.IsolatedAsyncioTestCase):
    def test_elevenlabs_sends_each_pin_as_a_repeated_query_parameter(self) -> None:
        url, _ = _manager("elevenlabs", ["g0v", "台北市政府"])._connect_target()
        self.assertEqual(parse_qs(urlparse(url).query)["keyterms"], ["g0v", "台北市政府"])

    def test_elevenlabs_v2_drops_terms_past_its_limits_instead_of_truncating(self) -> None:
        exact, over = "a" * 20, "b" * 21
        terms = [exact, over, *(f"t{i}" for i in range(60))]
        sent = parse_qs(urlparse(_manager("elevenlabs-v2", terms)._connect_target()[0]).query)["keyterms"]
        self.assertEqual(len(sent), 50)
        self.assertEqual(sent[0], exact)
        self.assertNotIn(over, sent)
        self.assertNotIn(over[:20], sent)

    def test_elevenlabs_v3_takes_longer_and_more_terms(self) -> None:
        exact, over = "a" * 50, "b" * 51
        terms = [exact, over, *(f"t{i}" for i in range(120))]
        kept = _manager("elevenlabs", terms).keyterms
        self.assertEqual(len(kept), 100)
        self.assertEqual(kept[0], exact)
        self.assertNotIn(over, kept)

    def test_elevenlabs_v3_drops_terms_past_the_total_length(self) -> None:
        terms = [f"{i:02d}" + "x" * 38 for i in range(30)]  # 40 chars each
        kept = _manager("elevenlabs", terms).keyterms
        self.assertEqual(kept, terms[:25])
        self.assertEqual(sum(map(len, kept)), 1000)

    def test_without_pins_elevenlabs_omits_the_billed_parameter(self) -> None:
        url, _ = _manager("elevenlabs")._connect_target()
        self.assertNotIn("keyterms", parse_qs(urlparse(url).query))

    def test_malformed_stored_pins_do_not_break_the_manager(self) -> None:
        self.assertEqual(_manager("elevenlabs", [" g0v ", "g0v", 3, None, ""]).keyterms, ["g0v"])
        # A bare string must not become one keyterm per character.
        self.assertEqual(_manager("elevenlabs", "g0v").keyterms, [])

    async def test_gemini_sends_pins_as_custom_vocabulary(self) -> None:
        long_term = "x" * 40  # Gemini documents no per-term length
        ws = _SetupSocket()
        await _manager("gemini", ["Kubernetes", long_term])._handshake(ws)
        self.assertEqual(ws.sent[0]["setup"]["inputAudioTranscription"]["customVocabulary"],
                         ["Kubernetes", long_term])

    async def test_without_pins_gemini_setup_has_no_custom_vocabulary(self) -> None:
        ws = _SetupSocket()
        await _manager("gemini")._handshake(ws)
        self.assertNotIn("customVocabulary", ws.sent[0]["setup"]["inputAudioTranscription"])

    def test_set_keyterms_skips_duplicate_truncation_warnings_when_unchanged(self) -> None:
        terms = [f"t{i}" for i in range(60)]
        with self.assertLogs("app.scribe_manager", level="WARNING") as logs:
            manager = _manager("elevenlabs-v2", terms)
            # Repeating with identical resulting keyterms must not warn again.
            manager.set_keyterms(terms)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("capped at 50", logs.output[0])

        # Changing the kept list still emits a warning.
        changed = [f"u{i}" for i in range(60)]
        with self.assertLogs("app.scribe_manager", level="WARNING") as logs2:
            manager.set_keyterms(changed)
        self.assertEqual(len(logs2.output), 1)
        self.assertIn("capped at 50", logs2.output[0])


class _Request:
    def __init__(self, body: dict) -> None:
        self._body = body

    async def json(self) -> dict:
        return self._body


class KeywordsEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def _post(self, manager, body: dict, glossary=()) -> AsyncMock:
        get_or_create = AsyncMock()
        with (
            patch.object(app, "_require_session_owner", AsyncMock()),
            patch.object(app, "_emit_session_settings_update", AsyncMock()),
            patch.object(app, "_get_or_create_scribe_manager", get_or_create),
            patch.object(ts, "get_keywords_and_locked", AsyncMock(return_value=({}, []))),
            patch.object(ts, "save_locked_keywords", AsyncMock()),
            patch.object(ts, "save_current_keywords", AsyncMock()),
            patch.object(ts, "get_glossary", AsyncMock(return_value=list(glossary))),
            patch.dict(app.active_scribe_managers, {"room": manager}, clear=True),
        ):
            await app.update_session_keywords_endpoint(_Request(body), "room")
        return get_or_create

    async def test_new_pins_reach_the_live_manager_without_restarting_it(self) -> None:
        manager = _manager("elevenlabs", ["old"])
        with patch.object(manager, "stop", AsyncMock()) as stop:
            get_or_create = await self._post(
                manager, {"keywords": ["a", "pin"], "locked_keywords": ["pin"]})
        self.assertEqual(manager.keyterms, ["pin"])
        stop.assert_not_awaited()
        get_or_create.assert_not_awaited()
        # The next connection, whenever it happens, carries the new pins.
        url, _ = manager._connect_target()
        self.assertEqual(parse_qs(urlparse(url).query)["keyterms"], ["pin"])

    async def test_new_pins_keep_the_glossary_spellings_after_them(self) -> None:
        manager = SCRIBE_MANAGERS["elevenlabs"]("room", lambda *_args: None, language_code="zho")
        await self._post(manager, {"keywords": ["pin"], "locked_keywords": ["pin", "高聖"]},
                         glossary=[{"zh-Hant-TW": "高聖", "en-US": "Sean Gau", "ja": "ガウ"}])
        self.assertEqual(manager.keyterms, ["pin", "高聖", "Sean Gau"])

    async def test_unpinned_keywords_never_bias_recognition(self) -> None:
        manager = _manager("elevenlabs", ["pin"])
        await self._post(manager, {"keywords": ["a", "b"]})
        self.assertEqual(manager.keyterms, ["pin"])

    async def test_new_pins_order_glossary_by_keyword_scores(self) -> None:
        manager = SCRIBE_MANAGERS["elevenlabs"]("room", lambda *_args: None, language_code="eng")
        glossary = [{"en": "Cold", "fr": "Froid"}, {"en": "Hot", "fr": "Chaud"}]
        with (
            patch.object(app, "_require_session_owner", AsyncMock()),
            patch.object(app, "_emit_session_settings_update", AsyncMock()),
            patch.object(ts, "get_keywords_and_locked", AsyncMock(return_value=({"Hot": 9, "Cold": 1}, []))),
            patch.object(ts, "save_locked_keywords", AsyncMock()),
            patch.object(ts, "save_current_keywords", AsyncMock()),
            patch.object(ts, "get_glossary", AsyncMock(return_value=glossary)),
            patch.dict(app.active_scribe_managers, {"room": manager}, clear=True),
        ):
            await app.update_session_keywords_endpoint(
                _Request({"keywords": ["pin", "Hot", "Cold"], "locked_keywords": ["pin"]}), "room"
            )
        self.assertEqual(manager.keyterms, ["pin", "Hot", "Cold"])

    async def test_overlapping_pin_updates_leave_the_manager_on_the_saved_list(self) -> None:
        manager = _manager("elevenlabs")
        stored: list[list[str]] = []
        first_saved = asyncio.Event()
        release_first = asyncio.Event()

        async def save_locked(_redis, _sid, pins):
            stored.append(pins)
            if len(stored) == 1:
                # The first write has landed but its request has not updated the manager yet.
                first_saved.set()
                await release_first.wait()

        with (
            patch.object(app, "_require_session_owner", AsyncMock()),
            patch.object(app, "_emit_session_settings_update", AsyncMock()),
            patch.object(ts, "get_keywords_and_locked", AsyncMock(return_value=({}, []))),
            patch.object(ts, "save_locked_keywords", save_locked),
            patch.object(ts, "save_current_keywords", AsyncMock()),
            patch.object(ts, "get_glossary", AsyncMock(return_value=[])),
            patch.dict(app.active_scribe_managers, {"room": manager}, clear=True),
        ):
            first = asyncio.create_task(app.update_session_keywords_endpoint(
                _Request({"keywords": ["a"], "locked_keywords": ["a"]}), "room"))
            await first_saved.wait()
            second = asyncio.create_task(app.update_session_keywords_endpoint(
                _Request({"keywords": ["b"], "locked_keywords": ["b"]}), "room"))
            await asyncio.sleep(0)
            # The second request reaches the save without suspending, unless the lock
            # held by the first one keeps it out of persistence.
            self.assertEqual(stored, [["a"]])
            release_first.set()
            await asyncio.gather(first, second)
        self.assertEqual(stored, [["a"], ["b"]])
        self.assertEqual(manager.keyterms, ["b"])

    async def test_only_declared_new_keywords_are_seeded_and_kept_scores_survive(self) -> None:
        save = AsyncMock()
        with (
            patch.object(app, "_require_session_owner", AsyncMock()),
            patch.object(app, "_emit_session_settings_update", AsyncMock()),
            patch.object(ts, "get_keywords_and_locked", AsyncMock(return_value=({"kept": 7}, []))),
            patch.object(ts, "save_current_keywords", save),
        ):
            # "dropped" is absent from Redis but not declared new: a stale panel
            # list posting back a keyword rerank just pruned.
            await app.update_session_keywords_endpoint(_Request(
                {"keywords": ["kept", "ref", "dropped"], "seeded": ["ref", "kept"]}), "room")
        self.assertEqual(save.await_args.args[2], {"kept": 7, "ref": ts.KEYWORD_SEED_SCORE, "dropped": 1})


class GlossaryEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_saved_glossary_reaches_the_live_manager_after_the_pins(self) -> None:
        manager = SCRIBE_MANAGERS["elevenlabs"]("room", lambda *_args: None, language_code="cmn-Hant-TW",
                                                keyterms=["pin", "old term"])
        save = AsyncMock()
        with (
            patch.object(app, "_require_session_owner", AsyncMock()),
            patch.object(app, "_emit_session_settings_update", AsyncMock()),
            patch.object(app, "_get_or_create_scribe_manager", AsyncMock()) as get_or_create,
            patch.object(ts, "get_keywords_and_locked", AsyncMock(return_value=({"pin": 1, "ai": 9}, ["pin"]))),
            patch.object(ts, "save_glossary", save),
            patch.object(manager, "stop", AsyncMock()) as stop,
            patch.dict(app.active_scribe_managers, {"room": manager}, clear=True),
        ):
            await app.update_session_glossary_endpoint(_Request(
                {"glossary": [{"en-US": "Sean Gau", "zh-Hant-TW": "高聖", "ja": "ガウ"}]}), "room")
        save.assert_awaited_once()
        # Pins first, then the scribe language's and English spellings; Japanese stays out.
        self.assertEqual(manager.keyterms, ["pin", "Sean Gau", "高聖"])
        stop.assert_not_awaited()
        get_or_create.assert_not_awaited()

    async def test_saved_glossary_orders_spellings_by_keyword_scores(self) -> None:
        manager = SCRIBE_MANAGERS["elevenlabs"]("room", lambda *_args: None, language_code="eng")
        with (
            patch.object(app, "_require_session_owner", AsyncMock()),
            patch.object(app, "_emit_session_settings_update", AsyncMock()),
            patch.object(ts, "get_keywords_and_locked",
                         AsyncMock(return_value=({"pin": 1, "Late": 12, "Early": 1}, ["pin"]))),
            patch.object(ts, "save_glossary", AsyncMock()),
            patch.dict(app.active_scribe_managers, {"room": manager}, clear=True),
        ):
            await app.update_session_glossary_endpoint(
                _Request({"glossary": [
                    {"en": "Early", "fr": "Tot"},
                    {"en": "Late", "fr": "Tard"},
                ]}),
                "room",
            )
        self.assertEqual(manager.keyterms, ["pin", "Late", "Early"])


class KeywordsRerankedCallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_callback_updates_live_manager_with_current_pins_and_scores(self) -> None:
        manager = SCRIBE_MANAGERS["elevenlabs"]("room", lambda *_args: None, language_code="eng")
        glossary = [{"en": "Cold", "fr": "Froid"}, {"en": "Hot", "fr": "Chaud"}]
        with (
            patch.object(ts, "get_glossary", AsyncMock(return_value=glossary)),
            patch.object(ts, "get_keywords_and_locked",
                         AsyncMock(return_value=({"Hot": 8, "Cold": 1}, ["fresh_pin"]))),
            patch.dict(app.active_scribe_managers, {"room": manager}, clear=True),
        ):
            await app._on_keywords_reranked("room")
        self.assertEqual(manager.keyterms, ["fresh_pin", "Hot", "Cold"])

    async def test_callback_is_noop_without_manager_or_glossary(self) -> None:
        get_glossary = AsyncMock(return_value=[])
        with (
            patch.object(ts, "get_glossary", get_glossary),
            patch.dict(app.active_scribe_managers, {}, clear=True),
        ):
            await app._on_keywords_reranked("missing")
        get_glossary.assert_not_awaited()

        manager = SCRIBE_MANAGERS["elevenlabs"]("room", lambda *_args: None, keyterms=["keep"])
        with (
            patch.object(ts, "get_glossary", get_glossary),
            patch.dict(app.active_scribe_managers, {"room": manager}, clear=True),
        ):
            await app._on_keywords_reranked("room")
        self.assertEqual(manager.keyterms, ["keep"])


class ManagerCreationTest(unittest.IsolatedAsyncioTestCase):
    async def _create(self, language: str, pins: list[str], glossary: list[dict[str, str]]):
        with (
            patch.object(ts, "get_session_scribe_language", AsyncMock(return_value=language)),
            patch.object(ts, "get_session_partial_interval", AsyncMock(return_value=None)),
            patch.object(ts, "get_session_stt_provider", AsyncMock(return_value="elevenlabs")),
            patch.object(ts, "get_keywords_and_locked",
                         AsyncMock(return_value=({"unpinned": 5, **{p: 1 for p in pins}}, pins))),
            patch.object(ts, "get_glossary", AsyncMock(return_value=glossary)),
            patch.object(ts, "get_session_languages", AsyncMock(return_value=[])),
            patch.object(app, "get_youtube_start_time", AsyncMock(return_value=None)),
            patch.object(SCRIBE_MANAGERS["elevenlabs"], "start", AsyncMock()),
            patch.dict(app.active_scribe_managers, {}, clear=True),
        ):
            return await app._get_or_create_scribe_manager("room")

    async def test_new_manager_is_biased_by_pinned_keywords_only(self) -> None:
        manager = await self._create("", ["pin"], [])
        self.assertEqual(manager.keyterms, ["pin"])

    async def test_glossary_spellings_follow_the_pins_without_repeats(self) -> None:
        glossary = [
            {"en-US": "Beta", "zh-Hant-TW": "貝塔", "ja-JP": "ベータ"},
            {"en-US": "Lin Wei-ting", "zh-Hant-TW": "林偉庭", "ko-KR": "린웨이팅"},
        ]
        manager = await self._create("cmn-Hant-TW", ["Beta", "Alpha"], glossary)
        self.assertEqual(manager.keyterms, ["Beta", "Alpha", "貝塔", "Lin Wei-ting", "林偉庭"])

    async def test_new_manager_orders_glossary_by_keyword_scores(self) -> None:
        glossary = [
            {"en": "First", "fr": "Premier"},
            {"en": "Second", "fr": "Deuxieme"},
        ]
        with (
            patch.object(ts, "get_session_scribe_language", AsyncMock(return_value="eng")),
            patch.object(ts, "get_session_partial_interval", AsyncMock(return_value=None)),
            patch.object(ts, "get_session_stt_provider", AsyncMock(return_value="elevenlabs")),
            patch.object(ts, "get_keywords_and_locked",
                         AsyncMock(return_value=({"pin": 1, "Second": 10, "First": 2}, ["pin"]))),
            patch.object(ts, "get_glossary", AsyncMock(return_value=glossary)),
            patch.object(ts, "get_session_languages", AsyncMock(return_value=[])),
            patch.object(app, "get_youtube_start_time", AsyncMock(return_value=None)),
            patch.object(SCRIBE_MANAGERS["elevenlabs"], "start", AsyncMock()),
            patch.dict(app.active_scribe_managers, {}, clear=True),
        ):
            manager = await app._get_or_create_scribe_manager("room")
        self.assertEqual(manager.keyterms, ["pin", "Second", "First"])

    def test_pins_survive_the_provider_cap_ahead_of_the_glossary(self) -> None:
        pins = [f"pin{i}" for i in range(40)]
        glossary = [{"en": f"term{i}", "fr": f"terme{i}"} for i in range(40)]
        kept = SCRIBE_MANAGERS["elevenlabs-v2"](
            "room", lambda *_args: None, language_code="eng",
            keyterms=ts.with_glossary_keywords(pins, glossary, "eng")).keyterms
        self.assertEqual(kept, pins + [f"term{i}" for i in range(10)])


if __name__ == "__main__":
    unittest.main()
