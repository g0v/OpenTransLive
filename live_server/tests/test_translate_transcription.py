import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import app.translation_service as ts


class TranslateTranscriptionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.translator = MagicMock()
        self.translator.correct = AsyncMock(side_effect=lambda **kw: kw["text"])
        self.translator.translate = AsyncMock(side_effect=lambda **kw: "T:" + kw["text"])
        self.languages: list[str] = []
        self.rules: list[dict] = []
        self.keywords: tuple[dict, list] = ({}, [])

        stack = ExitStack()
        self.addCleanup(stack.close)
        patches = {
            "get_session_ai_provider": AsyncMock(return_value=""),
            "get_translator": MagicMock(return_value=self.translator),
            "get_session_languages": AsyncMock(side_effect=lambda *_: self.languages),
            "get_text_dictionary": AsyncMock(side_effect=lambda *_: self.rules),
            "get_keywords_and_locked": AsyncMock(side_effect=lambda *_: self.keywords),
            "get_session_translate_tone": AsyncMock(return_value=""),
            "get_session_scribe_language": AsyncMock(return_value=""),
            "get_glossary": AsyncMock(return_value=[]),
            "rerank_keywords": AsyncMock(),
        }
        for name, mock in patches.items():
            stack.enter_context(patch.object(ts, name, mock))
        self.rerank = patches["rerank_keywords"]

    async def _run(self, text: str, partial: bool = False, cached: dict | None = None) -> dict:
        data = {"text": text, "partial": partial, "start_time": 1.0, "end_time": 2.0}
        return await ts.translate_transcription(
            "room", data, cached or {"transcriptions": []}, None, skip_correction=False
        )

    async def test_only_partials_are_anchored_to_the_previous_correction(self) -> None:
        cached = {"transcriptions": [],
                  "partial": {"start_time": 1.0, "result": {"corrected": "hello Sean Gau"}}}
        await self._run("hello Jason and friends here", partial=True, cached=cached)
        self.assertEqual(self.translator.correct.call_args.kwargs["prev_corrected"], "hello Sean Gau")
        await self._run("hello Jason and friends here", partial=False, cached=cached)
        self.assertEqual(self.translator.correct.call_args.kwargs["prev_corrected"], "")

    async def test_corrector_gets_glossary_spellings_of_the_source_language_and_english(self) -> None:
        glossary = [{"zh-TW": "高聖", "en": "Sean Gau", "ja": "ガウ"}]
        with (patch.object(ts, "get_glossary", AsyncMock(return_value=glossary)),
              patch.object(ts, "get_session_scribe_language", AsyncMock(return_value="yue"))):
            await self._run("一段夠長的正式句子")
        self.assertEqual(self.translator.correct.call_args.kwargs["keywords"], "高聖, Sean Gau")

    async def test_corrector_ranks_glossary_using_full_keyword_scores_past_prompt_cap(self) -> None:
        scores = {f"kw{i}": 1000 - i for i in range(ts._KEYWORD_PROMPT_CAP + 5)}
        scores["LateTerm"] = 10  # ranked below _KEYWORD_PROMPT_CAP
        self.keywords = (scores, [])
        glossary = [
            {"en": "FirstUnmentioned", "fr": "Premier"},
            {"en": "LateTerm", "fr": "Tardif"},
        ]
        with (patch.object(ts, "get_glossary", AsyncMock(return_value=glossary)),
              patch.object(ts, "get_session_scribe_language", AsyncMock(return_value="eng"))):
            await self._run("a committed sentence here")
        kw_list = self.translator.correct.call_args.kwargs["keywords"].split(", ")
        glossary_part = kw_list[ts._KEYWORD_PROMPT_CAP:]
        self.assertEqual(glossary_part, ["LateTerm", "FirstUnmentioned"])

    async def test_room_without_target_languages_delivers_corrected_line_as_source(self) -> None:
        self.rules = [{"from": "Shaun", "to": "Sean", "target": ts.FLOW_TARGET}]

        out = await self._run("Shaun speaks")

        self.assertEqual(out["text"], "Sean speaks")
        self.assertEqual(out["result"]["translated"], {ts.SOURCE_LANGUAGE: "Sean speaks"})
        self.translator.correct.assert_awaited_once()
        self.translator.translate.assert_not_called()

    async def test_source_carries_the_correction_output(self) -> None:
        self.translator.correct = AsyncMock(side_effect=lambda **kw: "fixed " + kw["text"])

        out = await self._run("line")

        self.assertEqual(out["result"]["corrected"], "fixed line")
        self.assertEqual(out["result"]["translated"], {ts.SOURCE_LANGUAGE: "fixed line"})

    async def test_blank_text_without_target_languages_has_no_result(self) -> None:
        out = await self._run("  \n\t")

        self.assertNotIn("result", out)
        self.translator.correct.assert_not_called()

    async def test_blank_text_never_reaches_the_llm(self) -> None:
        self.languages = ["en-US"]
        self.rules = [{"from": "嗯", "to": "", "target": ts.FLOW_TARGET}]

        for text in ["  \n\t", "嗯 嗯"]:
            with self.subTest(text=text):
                out = await self._run(text)
                self.assertNotIn("result", out)

        self.translator.correct.assert_not_called()
        self.translator.translate.assert_not_called()

    async def test_short_partials_wait_but_short_commits_are_sent(self) -> None:
        self.languages = ["en-US"]
        with patch.object(ts, "_PARTIAL_MIN_WORDS", 2.5):
            for text in ["好的", "so we"]:
                with self.subTest(held=text):
                    self.assertNotIn("result", await self._run(text, partial=True))
            self.translator.translate.assert_not_called()

            self.assertIn("result", await self._run("好的我們", partial=True))
            self.assertIn("result", await self._run("好的", partial=False))

        self.assertEqual(self.translator.translate.call_count, 2)

    async def test_ranked_keywords_reach_prompts_and_translator_gets_mentioned_ones(self) -> None:
        self.languages = ["en-US"]
        self.keywords = (
            {"OpenTransLive": 5, "Sean Gau": 3, "caption": 2},
            ["OpenTransLive", "Sean Gau"],
        )

        await self._run("Sean Gau speaks")

        self.assertEqual(
            self.translator.correct.call_args.kwargs["keywords"], "OpenTransLive, Sean Gau, caption"
        )
        self.assertEqual(self.translator.translate.call_args.kwargs["keywords"], "Sean Gau")

    async def test_extraction_reference_is_the_prompt_sized_top_with_pins(self) -> None:
        scores = {f"kw{i}": 1000 - i for i in range(100)}
        scores["Pinned"] = -5
        self.keywords = (scores, ["Pinned"])

        await self._run("a committed line")

        reference = self.rerank.call_args.args[2]
        self.assertEqual(len(reference), ts._KEYWORD_PROMPT_CAP)
        self.assertIn("Pinned", reference)
        self.assertEqual(list(reference)[1:], [f"kw{i}" for i in range(ts._KEYWORD_PROMPT_CAP - 1)])

    async def test_translator_gets_glossary_spellings_the_line_contains_as_fixed_terms(self) -> None:
        self.languages = ["en-US"]
        self.keywords = ({"Damn True Festival": 5, "Sean Gau": 3}, ["Damn True Festival", "Sean Gau"])
        glossary = [
            {"zh-TW": "當真祭", "en-US": "Damn True Festival"},
            {"zh-TW": "高聖", "en-US": "Sean Gau"},
            {"zh-TW": "開放翻譯", "en-US": "OpenTransLive"},
        ]
        with patch.object(ts, "get_glossary", AsyncMock(return_value=glossary)):
            await self._run("歡迎來到當真祭 Sean Gau 說")
        kwargs = self.translator.translate.call_args.kwargs
        self.assertEqual(kwargs["text"], "歡迎來到Damn True Festival Sean Gau 說")
        # Swapped-in and already-target spellings count; an absent one doesn't.
        self.assertEqual(kwargs["terms"], "Damn True Festival, Sean Gau")
        # A keyword listed as a fixed term isn't repeated in the keyword line.
        self.assertEqual(kwargs["keywords"], "")

        with patch.object(ts, "get_glossary", AsyncMock(return_value=glossary)):
            await self._run("一段沒有詞條的句子")
        self.assertEqual(self.translator.translate.call_args.kwargs["terms"], "")

    async def _committed(self, language="de", context=None):
        return await ts.translate_committed_language(
            "room", "line", language, context or [], None
        )

    async def test_committed_language_ignores_the_session_language_list(self) -> None:
        context = [
            {"result": {"translated": {"de": "eins", "en": "one"}}},
            {"result": {"translated": {"en": "two"}}},
            {"result": {"translated": {"de": "drei"}}},
        ]
        with patch.object(ts, "get_session_languages", AsyncMock(side_effect=RuntimeError("unused"))):
            out = await self._committed("de", context)

        self.assertEqual(out, "T:line")
        kwargs = self.translator.translate.call_args.kwargs
        self.assertTrue(kwargs["commit"])
        self.assertEqual(kwargs["language"], "de")
        self.assertEqual(kwargs["context"], "eins drei")
        self.assertEqual(kwargs["prev_translation"], "")

    async def test_committed_language_failure_returns_none(self) -> None:
        self.translator.translate = AsyncMock(return_value=None)
        self.assertIsNone(await self._committed())

    async def test_committed_language_applies_the_language_dictionary(self) -> None:
        self.rules = [{"from": "T:", "to": "DE:", "target": "de"}]
        self.assertEqual(await self._committed("de"), "DE:line")



class GlossaryKeywordsTest(unittest.TestCase):
    ENTRIES = [{"zh-Hant-TW": "高聖", "en-US": "Sean Gau", "ja": "ガウ", "ko": "가우"}]

    def test_without_a_source_language_every_spelling_is_kept(self) -> None:
        self.assertEqual(ts.glossary_keywords(self.ENTRIES), ["高聖", "Sean Gau", "ガウ", "가우"])

    def test_source_language_codes_of_either_provider_filter_the_same_way(self) -> None:
        for source in ("zho", "cmn-Hant-TW", "yue", "zh"):
            self.assertEqual(ts.glossary_keywords(self.ENTRIES, source), ["高聖", "Sean Gau"], source)
        self.assertEqual(ts.glossary_keywords(self.ENTRIES, "jpn"), ["Sean Gau", "ガウ"])

    def test_unrecognised_source_language_keeps_every_spelling(self) -> None:
        self.assertEqual(len(ts.glossary_keywords(self.ENTRIES, "xx")), 4)

    def test_late_frequently_mentioned_entry_survives_cap(self) -> None:
        entries = [{"en": f"term{i}", "fr": f"terme{i}"} for i in range(120)]
        scores = {"term115": 10, "term105": 5}
        result = ts.glossary_keywords(entries, "eng", cap=100, scores=scores)
        self.assertEqual(len(result), 100)
        self.assertEqual(result[:2], ["term115", "term105"])
        self.assertNotIn("term99", result)
        self.assertNotIn("term98", result)
        self.assertIn("term97", result)

    def test_case_insensitive_matching_and_dedup_within_entry(self) -> None:
        entries = [
            {"en": "Alpha", "fr": "alpha"},  # duplicate spelling across languages
            {"en": "Beta", "zh-TW": "貝塔"},
        ]
        # Case variants in scores take max (not sum): Alpha gets max(3, 5) = 5, not 8 or 10.
        # Beta gets 4 + 2 = 6 across distinct spellings.
        scores = {"alpha": 3, "ALPHA": 5, "beta": 4, "貝塔": 2}
        result = ts.glossary_keywords(entries, "eng", scores=scores)
        self.assertEqual(result, ["Beta", "Alpha"])

    def test_multilingual_positive_sum_ignores_negative_spelling(self) -> None:
        entries = [
            {"en": "Single", "zh-TW": "單一"},
            {"en": "Multi", "zh-TW": "多語", "ja": "マルチ"},
        ]
        # Multi: positive spellings sum to 2 + 3 = 5; negative -50 must not offset them.
        # Single: 4.
        scores = {"Single": 4, "multi": 2, "多語": 3, "マルチ": -50}
        result = ts.glossary_keywords(entries, "eng", scores=scores)
        self.assertEqual(result, ["Multi", "Single"])

    def test_all_negative_falls_back_to_max_and_unmatched_scores_zero(self) -> None:
        entries = [
            {"en": "VeryStale", "zh-TW": "很舊"},
            {"en": "LessStale", "zh-TW": "較新"},
            {"en": "Unmatched", "zh-TW": "未出現"},
        ]
        scores = {"VeryStale": -20, "很舊": -15, "LessStale": -2, "較新": -30}
        result = ts.glossary_keywords(entries, "eng", scores=scores)
        # Unmatched=0 > LessStale=max(-2,-30)=-2 > VeryStale=max(-20,-15)=-15
        self.assertEqual(result, ["Unmatched", "LessStale", "VeryStale"])

    def test_ties_preserve_original_storage_order(self) -> None:
        entries = [
            {"en": "First"},
            {"en": "Second"},
            {"en": "Third"},
            {"en": "Fourth"},
        ]
        scores = {"Third": 3, "First": 3, "Fourth": 1, "Second": 1}
        result = ts.glossary_keywords(entries, "eng", scores=scores)
        self.assertEqual(result, ["First", "Third", "Second", "Fourth"])


if __name__ == "__main__":
    unittest.main()
