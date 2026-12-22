# This file is part of g0v/OpenTransLive.
# Copyright (c) 2025 Sean Gau <rrtw0627@gmail.com>
# Licensed under the GNU AGPL v3.0
# See LICENSE for details.

import unittest
from unittest import mock

from app import scribe_manager
from app.scribe_manager import SCRIBE_MANAGERS, keep_partial


class KeepPartialTest(unittest.TestCase):
    def test_growing_partial_skips_match_key(self) -> None:
        prev = "我們今天要討論的是開源即時字幕系統"
        got = prev + "的架構"
        with mock.patch.object(scribe_manager, "_match_key", side_effect=AssertionError("should not run")):
            text, kept = keep_partial(prev, got)
        self.assertEqual((text, kept), (got, False))

    def test_short_prev_is_never_kept(self) -> None:
        self.assertEqual(keep_partial("我們今天", "今天"), ("今天", False))
        self.assertEqual(keep_partial("Good morning", "morning"), ("morning", False))

    def test_shrunk_partial_without_new_tail_keeps_prev(self) -> None:
        prev = "我們今天要討論的是開源即時字幕系統"
        self.assertEqual(keep_partial(prev, "字幕系統"), (prev, True))

    def test_shrunk_partial_dropping_head_appends_new_tail_cjk(self) -> None:
        prev = "我們今天要討論的是開源即時字幕系統"
        got = "字幕系統以及即時翻譯流程"
        self.assertEqual(keep_partial(prev, got), (prev + "以及即時翻譯流程", True))

    def test_shrunk_partial_dropping_head_appends_new_tail_english(self) -> None:
        prev = "Today we are going to talk about the open source caption system"
        got = "caption system and live translation pipeline"
        self.assertEqual(
            keep_partial(prev, got),
            (prev + " and live translation pipeline", True),
        )

    def test_trailing_punctuation_is_not_duplicated(self) -> None:
        prev_cjk = "我們今天要討論的是開源即時字幕系統。"
        self.assertEqual(
            keep_partial(prev_cjk, "字幕系統。"),
            (prev_cjk, True),
        )
        self.assertEqual(
            keep_partial(prev_cjk, "字幕系統。接下來看示範"),
            ("我們今天要討論的是開源即時字幕系統。接下來看示範", True),
        )
        prev_en = "Today we are going to talk about the open source caption system."
        self.assertEqual(
            keep_partial(prev_en, "caption system. Next up is the demo"),
            ("Today we are going to talk about the open source caption system. Next up is the demo", True),
        )

    def test_legitimate_slight_revision_is_accepted(self) -> None:
        prev = "我們今天要討論的是開源即時字幕系統的主要設計"
        got = "我們今天討論的是開源即時字幕系統的主要設計"
        self.assertEqual(keep_partial(prev, got), (got, False))

    def test_single_char_accidental_overlap_does_not_append(self) -> None:
        prev = "我們今天要討論的是開源即時字幕系統"
        # "統" overlaps the end of prev, but is only 1 char.
        self.assertEqual(keep_partial(prev, "統一發票"), (prev, True))

    def test_mid_word_latin_overlap_does_not_slice_inside_word(self) -> None:
        prev = "We should check how the speech recognition models work"
        # "work" (>= 4 chars) is the start of "working" in got; slicing after it yields "ing".
        self.assertEqual(keep_partial(prev, "working hard"), (prev, True))


class ScribeShrinkHandlingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        patcher = mock.patch.object(scribe_manager, "_MIN_COMMIT_WORDS", 6)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_manager(self, provider: str):
        out: list[dict] = []
        m = SCRIBE_MANAGERS[provider]("room", lambda _sid, t: out.append(t))
        self.addAsyncCleanup(m.stop)
        return m, out

    async def test_sandwiched_shrunk_partial_preserves_display_and_protects_final(self) -> None:
        m, out = self._make_manager("elevenlabs")
        full = "我們今天要討論的是開源即時字幕系統"
        await m.handle_transcript(full, True)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[-1]["text"], full)

        # Shrunk partial without new content keeps previous and does not re-emit.
        await m.handle_transcript("字幕系統", True)
        self.assertEqual(len(out), 1)
        self.assertEqual(m.last_partial_text, full)
        self.assertEqual(m._partial_keep_count, 1)

        # Next final also drops the head; the preserved interim protects it.
        await m.handle_transcript("字幕系統。", False)
        commits = [t["text"] for t in out if not t["partial"]]
        self.assertEqual(commits, [full])
        self.assertEqual(m._partial_keep_count, 0)

    async def test_fourth_consecutive_shrunk_partial_is_accepted(self) -> None:
        m, out = self._make_manager("elevenlabs")
        full = "我們今天要討論的是開源即時字幕系統"
        short = "字幕系統"
        await m.handle_transcript(full, True)

        for i in range(1, 4):
            await m.handle_transcript(short, True)
            self.assertEqual(m.last_partial_text, full)
            self.assertEqual(m._partial_keep_count, i)
            self.assertEqual(len(out), 1)

        # 4th consecutive shrunk partial trusts the provider correction.
        await m.handle_transcript(short, True)
        self.assertEqual(m.last_partial_text, short)
        self.assertEqual(m._partial_keep_count, 0)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[-1]["text"], short)

    async def test_growing_partial_resets_keep_count(self) -> None:
        m, out = self._make_manager("elevenlabs")
        full = "我們今天要討論的是開源即時字幕系統"
        await m.handle_transcript(full, True)
        await m.handle_transcript("字幕系統", True)
        await m.handle_transcript("字幕系統", True)
        self.assertEqual(m._partial_keep_count, 2)

        grown = full + "的架構"
        await m.handle_transcript(grown, True)
        self.assertEqual(m._partial_keep_count, 0)
        self.assertEqual(out[-1]["text"], grown)

    async def test_shrunk_final_with_new_tail_commits_combined_text(self) -> None:
        m, out = self._make_manager("elevenlabs")
        interim = "我們今天要討論的是開源即時字幕系統。"
        await m.handle_transcript(interim, True)
        await m.handle_transcript("字幕系統。接下來看示範。", False)
        commits = [t["text"] for t in out if not t["partial"]]
        self.assertEqual(commits, ["我們今天要討論的是開源即時字幕系統。接下來看示範。"])

    async def test_gemini_parse_message_shrunk_interim_then_final(self) -> None:
        m, out = self._make_manager("gemini")
        full = "我們今天要討論的是開源即時字幕系統"
        messages = [
            {"serverContent": {"interimInputTranscription": {"text": full}}},
            {"serverContent": {"interimInputTranscription": {"text": "字幕系統"}}},
            {"serverContent": {"interimInputTranscription": {"text": "字幕系統與翻譯功能"}}},
            {"serverContent": {"inputTranscription": {"text": "字幕系統與翻譯功能。"}}},
        ]
        for msg in messages:
            parsed = m._parse_message(msg)
            self.assertIsNotNone(parsed)
            await m.handle_transcript(*parsed)

        partials = [t["text"] for t in out if t["partial"]]
        commits = [t["text"] for t in out if not t["partial"]]
        self.assertEqual(partials, [full, full + "與翻譯功能"])
        self.assertEqual(commits, [full + "與翻譯功能"])


if __name__ == "__main__":
    unittest.main()
