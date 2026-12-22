from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import threading
import unittest
from urllib.parse import urlparse

from jinja2 import Environment, FileSystemLoader

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

APP_DIR = Path(__file__).resolve().parents[1] / "app"
TEMPLATES_DIR = APP_DIR / "templates"
UQR_JS = (APP_DIR / "static" / "js" / "uqr.js").read_bytes()

_QR_SPY_SCRIPT = """
window.__qrUrls = [];
let _uqr;
Object.defineProperty(window, 'uqr', {
  configurable: true,
  get: () => _uqr,
  set: (v) => {
    _uqr = v;
    const orig = v.renderQrPngDataUrl;
    v.renderQrPngDataUrl = (url, opts) => {
      window.__qrUrls.push(url);
      return orig.call(v, url, opts);
    };
  },
});
"""


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class RtEmptyQrPlaywrightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
        cls.events: queue.Queue[tuple[str, dict] | None] = queue.Queue()
        cls.stream_stop = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):  # noqa: N802
                path = urlparse(self.path).path
                if path.startswith("/rt/"):
                    body = cls.env.get_template("rt.html").render(
                        id=path[len("/rt/") :],
                        data={"stream_start_time": None, "transcriptions": []},
                        language_maps={},
                        timestamp="test",
                        owner_login=False,
                    ).encode("utf-8")
                    self._send(200, "text/html; charset=utf-8", body)
                elif path == "/static/js/uqr.js":
                    self._send(200, "application/javascript; charset=utf-8", UQR_JS)
                elif path.startswith("/api/session/") and path.endswith("/stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    events, stream_stop = cls.events, cls.stream_stop
                    try:
                        self.wfile.write(b"event: heartbeat\ndata: {}\n\n")
                        self.wfile.flush()
                        while not stream_stop.is_set():
                            try:
                                item = events.get(timeout=0.2)
                            except queue.Empty:
                                continue
                            if item is None:
                                break
                            name, payload = item
                            self.wfile.write(f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                else:
                    self.send_error(404)

            def _send(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.thread.join, timeout=2)
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)
        cls.addClassCleanup(lambda: cls.stream_stop.set())

        cls._pw = sync_playwright().start()
        cls.addClassCleanup(cls._pw.stop)
        cls.browser = cls._pw.chromium.launch(
            headless=True,
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") or None,
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self) -> None:
        self.__class__.stream_stop.set()
        self.__class__.stream_stop = threading.Event()
        self.__class__.events = queue.Queue()

    def _new_page(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 720})
        page = context.new_page()
        page.add_init_script(_QR_SPY_SCRIPT)
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(self.base_url) else r.abort())
        return context, page

    def test_empty_qr_lifecycle_and_clear_and_delete(self) -> None:
        context, page = self._new_page()
        try:
            page.goto(f"{self.base_url}/rt/test-room?theme=dark&font-size=2rem", wait_until="load")

            empty = page.locator("#viewer-empty")
            qr = page.locator("#viewer-empty-qr")
            self.assertTrue(empty.is_visible())
            self.assertTrue(qr.is_visible())
            self.assertTrue((qr.get_attribute("src") or "").startswith("data:image/png;base64,"))
            self.assertEqual(page.evaluate("() => window.__qrUrls"), [f"{self.base_url}/rt/test-room"])

            box = qr.bounding_box()
            self.assertIsNotNone(box)
            self.assertGreaterEqual(box["width"], 200)
            self.assertGreaterEqual(box["height"], 200)

            page.wait_for_function("() => document.getElementById('status-text').textContent === 'Live'")

            def send_and_wait_hidden(event: str, payload: dict, hidden: bool) -> None:
                self.events.put((event, payload))
                cond = "" if hidden else "!"
                page.wait_for_function(
                    f"() => {cond}document.getElementById('viewer-empty').classList.contains('hidden')"
                )

            send_and_wait_hidden(
                "transcription_update",
                {"start_time": 1.0, "partial": False, "result": {"corrected": "Hello", "translated": {"en": "Hello"}}},
                True,
            )
            self.assertFalse(empty.is_visible())
            self.assertIn("Hello", page.locator("#single-content").inner_text())

            send_and_wait_hidden("viewer_clear", {}, False)
            self.assertTrue(empty.is_visible())
            self.assertTrue(qr.is_visible())

            send_and_wait_hidden(
                "transcription_update",
                {"start_time": 2.0, "partial": False, "result": {"corrected": "World", "translated": {"en": "World"}}},
                True,
            )
            self.assertFalse(empty.is_visible())

            send_and_wait_hidden("segment_deleted", {"start_time": 2.0}, False)
            self.assertTrue(empty.is_visible())
            self.assertTrue(qr.is_visible())
        finally:
            context.close()

    def test_embed_modes_do_not_show_empty_qr(self) -> None:
        for query in ("embed=1", "embed=present"):
            with self.subTest(query=query):
                context, page = self._new_page()
                try:
                    page.goto(f"{self.base_url}/rt/test-room?{query}", wait_until="load")
                    self.assertFalse(page.locator("#viewer-empty").is_visible())
                    self.assertFalse(page.locator("#viewer-empty-qr").is_visible())
                finally:
                    context.close()


if __name__ == "__main__":
    unittest.main()
