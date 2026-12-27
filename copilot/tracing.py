from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from typing import Any, Iterator

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanContext, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import NonRecordingSpan, StatusCode, TraceFlags

logger = logging.getLogger(__name__)


class ClaimSpanExporter(SpanExporter):
    """Persist ended OpenTelemetry spans for the authenticated claim workbench."""

    def export(self, spans: tuple[ReadableSpan, ...]) -> SpanExportResult:
        rows: list[tuple[Any, ...]] = []
        for span in spans:
            attrs = dict(span.attributes or {})
            claim_id = attrs.pop("claim.id", None)
            if not isinstance(claim_id, str) or not claim_id:
                continue
            parent_span_id = (
                f"{span.parent.span_id:016x}" if span.parent is not None else None
            )
            rows.append(
                (
                    f"{span.context.span_id:016x}",
                    claim_id,
                    f"{span.context.trace_id:032x}",
                    parent_span_id,
                    span.name,
                    int(span.start_time or 0),
                    int(span.end_time or span.start_time or 0),
                    span.status.status_code.name.casefold(),
                    json.dumps(attrs, ensure_ascii=False, default=str),
                )
            )
        if not rows:
            return SpanExportResult.SUCCESS
        try:
            from copilot import database

            db = database.connect()
            try:
                db.executemany(
                    """INSERT OR REPLACE INTO claim_trace_spans(
                        span_id, claim_id, trace_id, parent_span_id, name,
                        start_time_ns, end_time_ns, status, attributes_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    rows,
                )
                db.commit()
            finally:
                db.close()
            return SpanExportResult.SUCCESS
        except Exception:
            logger.exception("Could not persist claim trace spans")
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        return None


_provider = TracerProvider(
    resource=Resource.create({"service.name": "starr-claims-copilot"})
)
_provider.add_span_processor(
    BatchSpanProcessor(
        ClaimSpanExporter(),
        max_queue_size=4096,
        max_export_batch_size=256,
        schedule_delay_millis=500,
    )
)
trace.set_tracer_provider(_provider)
tracer = trace.get_tracer("starr-claims-copilot.claim-flow", "1.0.0")


def set_claim_trace_parent(claim_id: str, span: Span) -> None:
    context = span.get_span_context()
    if not context.is_valid:
        return
    from copilot import database

    db = database.connect()
    try:
        db.execute(
            """INSERT OR REPLACE INTO claim_trace_context
               (claim_id, trace_id, span_id, updated_at) VALUES (?, ?, ?, ?)""",
            (
                claim_id,
                f"{context.trace_id:032x}",
                f"{context.span_id:016x}",
                database.utcnow(),
            ),
        )
        db.commit()
    finally:
        db.close()


def _stored_parent(claim_id: str) -> Context:
    from copilot import database

    db = database.connect()
    try:
        row = db.execute(
            "SELECT trace_id, span_id FROM claim_trace_context WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
    finally:
        db.close()
    if not row:
        return Context()
    try:
        parent = SpanContext(
            trace_id=int(row["trace_id"], 16),
            span_id=int(row["span_id"], 16),
            is_remote=True,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )
    except (TypeError, ValueError):
        return Context()
    return trace.set_span_in_context(NonRecordingSpan(parent), Context())


@contextmanager
def claim_span(
    name: str,
    claim_id: str,
    *,
    attributes: dict[str, Any] | None = None,
    continue_from_intake: bool = False,
) -> Iterator[Span]:
    parent_context = _stored_parent(claim_id) if continue_from_intake else None
    with tracer.start_as_current_span(
        name,
        context=parent_context,
        attributes={"claim.id": claim_id, **(attributes or {})},
    ) as span:
        try:
            yield span
        except Exception as exc:
            set_span_error(span, getattr(exc, "code", type(exc).__name__))
            raise


def set_span_error(span: Span, error_code: str) -> None:
    span.set_status(StatusCode.ERROR, error_code)
    span.set_attribute("error.code", error_code[:80])


def flush_tracing() -> None:
    _provider.force_flush(timeout_millis=5000)


def shutdown_tracing() -> None:
    _provider.force_flush(timeout_millis=5000)
