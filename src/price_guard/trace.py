"""Structured per-run trace & observability logger (runs/<run_id>/trace.jsonl)."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class RunTracer:
    """Records tool-level latency, routing decisions, token savings, and HITL events."""

    def __init__(self, run_dir: Path):
        self.trace_path = run_dir / "trace.jsonl"
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event: str, **fields: Any) -> None:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": event,
            **fields,
        }
        with self.trace_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    @contextmanager
    def span(self, tool_name: str, **meta: Any) -> Iterator[dict[str, Any]]:
        t0 = time.perf_counter()
        bag: dict[str, Any] = {}
        try:
            yield bag
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            self.emit("tool_ok", tool=tool_name, elapsed_ms=elapsed_ms, **meta, **bag)
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            self.emit(
                "tool_err",
                tool=tool_name,
                elapsed_ms=elapsed_ms,
                error_type=type(exc).__name__,
                error=str(exc),
                **meta,
                **bag,
            )
            raise
