"""HITL (Human-in-the-Loop) circuit breaker & JSONL checkpointing.

Engineering invariant: Stability > Accuracy > Speed.
Whenever anti-bot verification or session expiry is detected on either PC or Android,
execution halts immediately with exit code 42 (or 3 for auth expiry) without touching
the screen or retrying aggressively, preserving full JSONL checkpoints for zero-loss resume.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EXIT_CODE_VERIFY_HITL = 42
EXIT_CODE_AUTH_EXPIRED = 3

VERIFY_KEYWORDS: tuple[str, ...] = (
    "安全验证",
    "请完成验证",
    "滑动",
    "滑块",
    "拼图",
    "人机验证",
    "图形验证",
    "点击按顺序",
    "验证码",
    "psnl_verification",
)

OFFLINE_KEYWORDS: tuple[str, ...] = (
    "商品已下架",
    "商品不存在",
    "商品已售罄",
    "该商品已下架",
)


class HitlCircuitBreaker(RuntimeError):
    """Raised when human intervention is required (CAPTCHA / slider / session expiry)."""

    def __init__(self, reason: str, *, platform: str, exit_code: int = EXIT_CODE_VERIFY_HITL, checkpoint_path: Path | None = None):
        super().__init__(reason)
        self.reason = reason
        self.platform = platform
        self.exit_code = exit_code
        self.checkpoint_path = checkpoint_path

    def to_payload(self) -> dict[str, Any]:
        return {
            "status": "HITL_PAUSED",
            "exit_code": self.exit_code,
            "platform": self.platform,
            "reason": self.reason,
            "checkpoint_path": str(self.checkpoint_path) if self.checkpoint_path else None,
            "resume_hint": "Complete verification manually in the active browser/device, then re-run the same run_id to resume from checkpoint.",
        }


def detect_verify_keyword(text: str) -> str | None:
    for kw in VERIFY_KEYWORDS:
        if kw in text:
            return kw
    return None


def detect_offline_keyword(text: str) -> str | None:
    for kw in OFFLINE_KEYWORDS:
        if kw in text:
            return kw
    return None


@dataclass
class JsonlCheckpoint:
    """Append-only JSONL checkpoint supporting idempotent resume without data loss."""

    path: Path
    key_field: str

    def load_done_keys(self) -> set[str]:
        if not self.path.exists():
            return set()
        done: set[str] = set()
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    val = rec.get(self.key_field)
                    if val is not None:
                        done.add(str(val))
                except json.JSONDecodeError:
                    continue
        return done

    def load_records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return records

    def append(self, record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        enriched = {
            **record,
            "_ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(enriched, ensure_ascii=False) + "\n")
            f.flush()
