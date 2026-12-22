import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import app
import app.translation_service as translation_service

SEGMENT = {
    "_id": "segment-id",
    "text": "raw",
    "start_time": 10.0,
    "end_time": 11.0,
    "partial": False,
    "result": {"corrected": "line", "translated": {"en": "line en"}},
}


class _Rooms:
    async def find_one(self, query):
        return {"sid": query["sid"], "secret_key": "holder-key"}


class _Segments:
    def __init__(self, *start_times: float) -> None:
        self.stored = set(start_times)

    async def delete_one(self, query: dict):
        start_time = query["start_time"]
        deleted = start_time in self.stored
        self.stored.discard(start_time)
        return SimpleNamespace(deleted_count=int(deleted))


class _Redis:
    def __init__(self, *cached: float) -> None:
        self.cached = set(cached)

    async def zremrangebyscore(self, _key: str, low: float, _high: float) -> int:
        removed = low in self.cached
        self.cached.discard(low)
        return int(removed)


class SegmentEditingLockTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.events: list[tuple[str, dict, str | None]] = []

        async def record_emit(event: str, payload: dict, room=None, **_kwargs) -> None:
            self.events.append((event, payload, room))

        self.emit = AsyncMock(side_effect=record_emit)
        self.publish_redis = AsyncMock()
        self.persist = AsyncMock()
        self.load = AsyncMock(return_value=(dict(SEGMENT), []))

        for target, name, value in (
            (app.sio, "emit", self.emit),
            (app, "_publish_transcription_update", self.publish_redis),
            (app, "_persist_segment_revision", self.persist),
            (app, "_load_committed_segment_with_context", self.load),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _editing_payload(self, editing: bool, sid: str = "room", start_time: float = 10.0) -> tuple[str, dict, str]:
        return ("segment_editing", {"session_id": sid, "start_time": start_time, "editing": editing}, sid)

    async def test_update_broadcasts_editing_lock_around_publish(self) -> None:
        await app._update_committed_segment("room", 10.0, "edited", {"en": "edited en"})

        self.assertEqual([e[0] for e in self.events], ["segment_editing", "segment_updated", "segment_editing"])
        self.assertEqual(self.events[0], self._editing_payload(True))
        self.assertEqual(self.events[2], self._editing_payload(False))
        self.assertEqual(self.events[1][2], "room")
        self.assertEqual(self.events[1][1]["segment"]["result"]["corrected"], "edited")

    async def test_retranslate_broadcasts_editing_lock_around_publish(self) -> None:
        async def translate(_sid, data, _cached, _redis, *, skip_correction, corrected_override):
            return {
                **data,
                "result": {
                    "corrected": corrected_override,
                    "translated": {"en": f"{corrected_override} en"},
                },
            }

        with (
            patch.object(translation_service, "get_session_languages", AsyncMock(return_value=["en"])),
            patch.object(translation_service, "translate_transcription", translate),
        ):
            await app._retranslate_committed_segment("room", 10.0, "revised")

        self.assertEqual([e[0] for e in self.events], ["segment_editing", "segment_updated", "segment_editing"])
        self.assertEqual(self.events[0], self._editing_payload(True))
        self.assertEqual(self.events[2], self._editing_payload(False))
        self.assertEqual(self.events[1][2], "room")
        self.assertEqual(self.events[1][1]["segment"]["result"]["corrected"], "revised")

    async def test_delete_broadcasts_editing_lock_around_delete_event(self) -> None:
        with (
            patch.object(app, "transcription_segments_collection", _Segments(10.0)),
            patch.object(app, "redis_client", _Redis(10.0)),
        ):
            await app._delete_committed_segment("room-del", 10.0)

        self.assertEqual(
            self.events,
            [
                self._editing_payload(True, sid="room-del"),
                ("segment_deleted", {"session_id": "room-del", "start_time": 10.0}, "room-del"),
                self._editing_payload(False, sid="room-del"),
            ],
        )

    async def test_404_paths_still_emit_editing_false(self) -> None:
        self.load.return_value = (None, [])

        for label, coro_fn in (
            ("update", lambda: app._update_committed_segment("room", 10.0, "x", None)),
            (
                "retranslate",
                lambda: app._retranslate_committed_segment("room", 10.0, "x"),
            ),
            ("delete", lambda: app._delete_committed_segment("room-missing", 10.0)),
        ):
            with self.subTest(label=label):
                self.events.clear()
                sid = "room-missing" if label == "delete" else "room"
                with (
                    patch.object(translation_service, "get_session_languages", AsyncMock(return_value=["en"])),
                    patch.object(app, "transcription_segments_collection", _Segments()),
                    patch.object(app, "redis_client", _Redis()),
                    self.assertRaises(HTTPException) as ctx,
                ):
                    await coro_fn()
                self.assertEqual(ctx.exception.status_code, 404)
                self.assertEqual(
                    self.events,
                    [
                        self._editing_payload(True, sid=sid),
                        self._editing_payload(False, sid=sid),
                    ],
                )

    async def test_retranslate_502_paths_emit_editing_false(self) -> None:
        with (
            patch.object(translation_service, "get_session_languages", AsyncMock(return_value=["en"])),
            patch.object(translation_service, "translate_transcription", AsyncMock(side_effect=RuntimeError("boom"))),
            self.assertRaises(HTTPException) as ctx,
        ):
            await app._retranslate_committed_segment("room", 10.0, "x")
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(self.events, [self._editing_payload(True), self._editing_payload(False)])

        self.events.clear()

        async def empty_translate(_sid, data, _cached, _redis, *, skip_correction, corrected_override):
            return {**data, "result": {"corrected": corrected_override, "translated": {"en": "   "}}}

        with (
            patch.object(translation_service, "get_session_languages", AsyncMock(return_value=["en"])),
            patch.object(translation_service, "translate_transcription", empty_translate),
            self.assertRaises(HTTPException) as ctx,
        ):
            await app._retranslate_committed_segment("room", 10.0, "x")
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(self.events, [self._editing_payload(True), self._editing_payload(False)])

    async def test_unexpected_persist_error_emits_editing_false(self) -> None:
        self.persist.side_effect = RuntimeError("db write failed")
        with self.assertRaises(RuntimeError):
            await app._update_committed_segment("room", 10.0, "edited", None)
        self.assertEqual(self.events, [self._editing_payload(True), self._editing_payload(False)])

    async def test_emit_false_error_does_not_mask_original_exception(self) -> None:
        self.persist.side_effect = RuntimeError("original failure")

        async def flaky_emit(event: str, payload: dict, room=None, **_kwargs) -> None:
            self.events.append((event, payload, room))
            if event == "segment_editing" and not payload["editing"]:
                raise RuntimeError("socket emit failed")

        self.emit.side_effect = flaky_emit
        with self.assertRaises(RuntimeError) as ctx:
            await app._update_committed_segment("room", 10.0, "edited", None)
        self.assertEqual(str(ctx.exception), "original failure")
        self.assertEqual(self.events, [self._editing_payload(True), self._editing_payload(False)])

    async def test_concurrent_mutations_serialize_lock_events(self) -> None:
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        calls = 0

        async def gated_persist(_sid, _original, _revised):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_entered.set()
                await release_first.wait()

        self.persist.side_effect = gated_persist

        first = asyncio.create_task(app._update_committed_segment("room", 10.0, "first", None))
        await asyncio.wait_for(first_entered.wait(), timeout=1)
        second = asyncio.create_task(app._update_committed_segment("room", 10.0, "second", None))
        await asyncio.sleep(0)

        # Second task must not emit segment_editing(True) until the first releases the lock.
        self.assertEqual(self.events, [self._editing_payload(True)])

        release_first.set()
        await asyncio.gather(first, second)

        self.assertEqual(
            [(e[0], e[1].get("editing")) for e in self.events],
            [
                ("segment_editing", True),
                ("segment_updated", None),
                ("segment_editing", False),
                ("segment_editing", True),
                ("segment_updated", None),
                ("segment_editing", False),
            ],
        )
        self.assertEqual(self.events[1][1]["segment"]["result"]["corrected"], "first")
        self.assertEqual(self.events[4][1]["segment"]["result"]["corrected"], "second")

    async def test_retranslate_language_endpoint_does_not_emit_segment_editing(self) -> None:
        request = SimpleNamespace(
            session={"secret_key": "holder-key"},
            headers={},
            json=AsyncMock(return_value={"start_time": 10.0, "corrected": "draft", "language": "de"}),
        )
        with (
            patch.object(app, "rooms_collection", _Rooms()),
            patch.object(translation_service, "translate_committed_language", AsyncMock(return_value="Entwurf")),
        ):
            result = await app.retranslate_segment_language_endpoint(request, "room")
        self.assertEqual(result, {"translation": "Entwurf"})
        self.assertEqual(self.events, [])


if __name__ == "__main__":
    unittest.main()
