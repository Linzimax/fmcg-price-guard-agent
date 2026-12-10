"""Runtime configuration with strict path isolation (zero hardcoded host paths)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    workspace: Path
    assets_dir: Path
    runs_dir: Path
    cdp_url: str = "http://127.0.0.1:9222"
    adb_direct: str = ""
    adb_cert_path: Path | None = None
    adb_key_path: Path | None = None
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"

    @classmethod
    def from_env(cls, workspace: str | Path | None = None) -> "Settings":
        root = Path(workspace or os.environ.get("PRICE_GUARD_WORKSPACE", ".")).resolve()
        cert_raw = os.environ.get("ADB_CERT_PATH", "").strip()
        key_raw = os.environ.get("ADB_KEY_PATH", "").strip()
        return cls(
            workspace=root,
            assets_dir=root / "assets",
            runs_dir=root / "runs",
            cdp_url=os.environ.get("PRICE_GUARD_CDP_URL", "http://127.0.0.1:9222"),
            adb_direct=os.environ.get("ADB_DIRECT", "").strip(),
            adb_cert_path=Path(cert_raw).expanduser().resolve() if cert_raw else None,
            adb_key_path=Path(key_raw).expanduser().resolve() if key_raw else None,
            openai_api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
            openai_base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip(),
            llm_model=os.environ.get("PRICE_GUARD_LLM_MODEL", "gpt-4o-mini").strip(),
        )

    def run_dir(self, run_id: str) -> Path:
        """Strictly isolate every inspection batch under runs/<YYYYMMDD>/."""
        if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
            raise ValueError(f"Invalid run_id for batch isolation: {run_id!r}")
        d = self.runs_dir / run_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def ensure_dirs(self) -> None:
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
