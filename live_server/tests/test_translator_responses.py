import unittest
from unittest.mock import AsyncMock, patch

from app.translators.providers import GeminiTranslator


_MISSING_CONTENT_RESPONSE = {
    "choices": [
        {
            "message": {"role": "assistant"},
            "finish_reason": "length",
        }
    ]
}


class MissingMessageContentTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.translator = GeminiTranslator({"GEMINI_API_KEY": "test-key"})

    async def test_correct_falls_back_to_transcript(self) -> None:
        with patch.object(
            self.translator,
            "_chat",
            AsyncMock(return_value=_MISSING_CONTENT_RESPONSE),
        ):
            corrected = await self.translator.correct(
                text="raw transcript",
                prev_corrected="",
                keywords="",
            )

        self.assertEqual(corrected, "raw transcript")

    async def test_translate_treats_missing_content_as_failure(self) -> None:
        with patch.object(
            self.translator,
            "_chat",
            AsyncMock(return_value=_MISSING_CONTENT_RESPONSE),
        ):
            translated = await self.translator.translate(
                text="raw transcript",
                language="English",
                context="",
                prev_translation="",
                keywords="",
            )

        self.assertIsNone(translated)


_OK_RESPONSE = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}


class RequestBodyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.translator = GeminiTranslator({"GEMINI_API_KEY": "test-key"})

    async def _body(self, method: str, commit: bool, **kwargs) -> dict:
        chat = AsyncMock(return_value=_OK_RESPONSE)
        with patch.object(self.translator, "_chat", chat):
            if method == "correct":
                await self.translator.correct(
                    text="hello", prev_corrected="", keywords="", commit=commit
                )
            else:
                await self.translator.translate(
                    text="hello", language=kwargs.get("language", "English"),
                    context=kwargs.get("context", ""),
                    prev_translation="", keywords=kwargs.get("keywords", ""), commit=commit,
                    terms=kwargs.get("terms", ""),
                )
        return chat.call_args.args[0]

    async def test_gemini_commits_reason_more_than_partials(self) -> None:
        for method in ("correct", "translate"):
            with self.subTest(method=method):
                partial = await self._body(method, commit=False)
                commit = await self._body(method, commit=True)
                self.assertEqual(partial["reasoning_effort"], "minimal")
                self.assertEqual(commit["reasoning_effort"], "low")
                self.assertEqual(partial["model"], commit["model"])
                self.assertEqual(partial["temperature"], commit["temperature"])

    async def test_translate_prompt_labels_keywords_as_reference_only(self) -> None:
        with_keywords = (await self._body("translate", False, keywords="A, B"))["messages"][0]["content"]
        self.assertIn(
            "Keywords (spelling reference for terms in <translate_this>; never output this list): A, B\n"
            "Previous translation:",
            with_keywords,
        )

        without = (await self._body("translate", False, keywords=""))["messages"][0]["content"]
        self.assertNotIn("Keywords", without)
        self.assertIn("the keyword list.\n\nPrevious translation:", without)

    async def test_translate_prompt_lists_fixed_terms_only_when_given(self) -> None:
        prompt = (await self._body(
            "translate", False, keywords="A", terms="Damn True Festival"
        ))["messages"][0]["content"]
        self.assertIn(
            "never output this list): A\n"
            "Fixed terms (names already in English; copy each exactly as written - never split, "
            "punctuate, add emphasis/Markdown, or reword it; never output this list): Damn True Festival\n"
            "Previous translation:",
            prompt,
        )

        without = (await self._body("translate", False))["messages"][0]["content"]
        self.assertNotIn("Fixed terms", without)

    async def test_translate_context_keeps_up_to_limit_trailing_chars(self) -> None:
        medium = "".join(str(i % 10) for i in range(200))
        medium_user = (await self._body("translate", False, context=medium))["messages"][1]["content"]
        self.assertIn(f"<context>{medium}</context>", medium_user)

        long_ctx = "".join(chr(ord("a") + (i % 26)) for i in range(500))
        long_user = (await self._body("translate", False, context=long_ctx))["messages"][1]["content"]
        self.assertIn(f"<context>{long_ctx[-300:]}</context>", long_user)

    async def test_translate_appends_language_guidance_with_bcp47_fallback(self) -> None:
        for lang in ("zh-Hant-TW", "en-US"):
            with self.subTest(language=lang):
                prompt = (await self._body("translate", False, language=lang))["messages"][0]["content"]
                self.assertIn("Target-language guidance:", prompt)

        for lang in ("zh-Hans-CN", "ja-JP"):
            with self.subTest(language=lang):
                prompt = (await self._body("translate", False, language=lang))["messages"][0]["content"]
                self.assertNotIn("Target-language guidance:", prompt)

        custom_guidance = {
            "en": "Generic English guidance.",
            "en-GB": "British English guidance.",
            "zh-Hant-TW": "Taiwan guidance.",
        }
        with patch("app.translators.providers._LANGUAGE_GUIDANCE", custom_guidance):
            for lang in ("en-US", "en-AU", "en"):
                with self.subTest(fallback_for=lang):
                    prompt = (await self._body("translate", False, language=lang))["messages"][0]["content"]
                    self.assertIn("Generic English guidance.", prompt)
                    self.assertNotIn("British English guidance.", prompt)

            en_gb = (await self._body("translate", False, language="en-GB"))["messages"][0]["content"]
            self.assertIn("British English guidance.", en_gb)
            self.assertNotIn("Generic English guidance.", en_gb)

            zh_cn = (await self._body("translate", False, language="zh-Hans-CN"))["messages"][0]["content"]
            self.assertNotIn("Target-language guidance:", zh_cn)


if __name__ == "__main__":
    unittest.main()
