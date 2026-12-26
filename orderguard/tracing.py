import json
import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional
from .pii import sanitize_pii

class TraceRecorder:
    """Dual-mode Future AGI TraceAI (fi-instrumentation-otel) + thread-safe local JSONL receipt tracer."""

    def __init__(self, project_name: str = "orderguard-ops-agent", log_path: str = "artifacts/traces.jsonl"):
        self.project_name = project_name
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self.otel_tracer = None
        self._provider = None
        # cloud_enabled: credentials are set and the exporter is configured.
        # cloud_exported: Future AGI accepted the most recent span batch.
        self.cloud_enabled = False
        self.cloud_exported = False
        self.last_trace_id: Optional[str] = None
        self._init_future_agi()

    def _init_future_agi(self) -> None:
        api_key = os.getenv("FI_API_KEY", "").strip()
        secret_key = os.getenv("FI_SECRET_KEY", "").strip()
        if not (api_key and secret_key and not api_key.startswith("your_")):
            return
        try:
            from fi_instrumentation import register  # type: ignore
            from fi_instrumentation.fi_types import ProjectType  # type: ignore
            from fi_instrumentation.otel import HTTPSpanExporter  # type: ignore
            from opentelemetry.sdk.trace.export import SpanExportResult

            recorder = self

            class ReceiptSpanExporter(HTTPSpanExporter):
                """Records whether the collector really accepted each batch."""

                def export(self, spans):
                    try:
                        result = super().export(spans)
                    except Exception:
                        recorder.cloud_exported = False
                        raise
                    recorder.cloud_exported = result is SpanExportResult.SUCCESS
                    return result

            # OBSERVE projects are the ones listed on the dashboard's Tracing page.
            provider = register(
                project_type=ProjectType.OBSERVE,
                project_name=self.project_name,
                span_exporter=ReceiptSpanExporter(),
            )
            self._provider = provider
            self.otel_tracer = provider.get_tracer("orderguard.ops.agent")
            self.cloud_enabled = True
        except Exception:
            self.cloud_enabled = False

    def flush(self, timeout_millis: int = 10000) -> bool:
        """Send pending spans now; True only if the collector accepted them."""
        if self._provider is None:
            return False
        self._provider.force_flush(timeout_millis)
        return self.cloud_exported

    @contextmanager
    def span(self, name: str, trace_id: str, attributes: Optional[Dict[str, Any]] = None):
        attrs = dict(attributes or {})
        span_id = uuid.uuid4().hex[:12]
        start = time.time()
        self.last_trace_id = trace_id
        otel_ctx = self.otel_tracer.start_as_current_span(name) if self.otel_tracer else None
        otel_span = otel_ctx.__enter__() if otel_ctx else None
        exc_info = (None, None, None)
        status = "OK"
        try:
            yield attrs
        except Exception as exc:
            status = f"ERROR:{type(exc).__name__}"
            attrs["error"] = str(exc)
            exc_info = sys.exc_info()
            raise
        finally:
            duration_ms = round((time.time() - start) * 1000, 2)
            safe_attrs = sanitize_pii(attrs)
            if otel_span is not None and otel_ctx is not None:
                # Lets a trace_id returned by /api/chat be found in the dashboard.
                otel_span.set_attribute("orderguard.trace_id", trace_id)
                for k, v in safe_attrs.items():
                    otel_span.set_attribute(k, str(v))
                otel_ctx.__exit__(*exc_info)
            record = {
                "trace_id": trace_id,
                "span_id": span_id,
                "span_name": name,
                "status": status,
                "duration_ms": duration_ms,
                "cloud_export_configured": self.cloud_enabled,
                "attributes": safe_attrs,
                "ts": round(time.time(), 3),
            }
            line = json.dumps(record, ensure_ascii=False) + "\n"
            with self._write_lock:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
