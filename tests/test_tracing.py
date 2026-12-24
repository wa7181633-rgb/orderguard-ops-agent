import http.server
import threading

import pytest

from orderguard.tracing import TraceRecorder


@pytest.mark.parametrize("status,accepted", [(200, True), (401, False)])
def test_cloud_exported_reflects_collector_response(monkeypatch, tmp_path, status, accepted):
    bodies = []

    class Collector(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(self.rfile.read(int(self.headers.get("content-length", 0))))
            self.send_response(status)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("FI_API_KEY", "test-key")
        monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
        monkeypatch.setenv("FI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        tracer = TraceRecorder(log_path=str(tmp_path / "traces.jsonl"))
        assert tracer.cloud_enabled is True
        assert tracer.cloud_exported is False
        with tracer.span("demo", "tr-test"):
            pass
        assert tracer.flush() is accepted
        assert bodies
    finally:
        server.shutdown()
        server.server_close()
