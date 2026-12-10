"""FastMCP Server exposing the 6 idempotent compliance tools + workflow & Eval benchmark."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from price_guard.adjudicator.eval_suite import run_golden_eval
from price_guard.config import Settings
from price_guard.tools.atomic import (
    export_and_diff,
    hybrid_adjudicate,
    index_sync,
    light_scan,
    mobile_sku_proof,
    schedule_queue,
)
from price_guard.workflow import run_compliance_workflow

mcp = FastMCP("fmcg-price-guard-agent")


@mcp.tool()
def tool_index_sync(workspace: str = ".", catalog_source: str = "") -> dict[str, Any]:
    """Tool 1 (Index): Sync official core SKU baselines & permanent mall_id asset map."""
    settings = Settings.from_env(workspace)
    return index_sync(settings, catalog_source=Path(catalog_source) if catalog_source else None)


@mcp.tool()
def tool_light_scan(
    run_id: str,
    scope: Literal["tier1", "active", "all"] = "tier1",
    workspace: str = ".",
    offline_source: str = "",
) -> dict[str, Any]:
    """Tool 2 (Light Scan): PC zero-search store scan with JSONL checkpoint resume."""
    settings = Settings.from_env(workspace)
    return light_scan(
        settings,
        run_id,
        scope=scope,
        offline_source=Path(offline_source) if offline_source else None,
    )


@mcp.tool()
def tool_schedule_queue(run_id: str, workspace: str = ".") -> dict[str, Any]:
    """Tool 3 (Schedule): Conditionally route masked prices & multi-SKU traps to Mobile-Use queue."""
    settings = Settings.from_env(workspace)
    return schedule_queue(settings, run_id)


@mcp.tool()
def tool_mobile_sku_proof(
    run_id: str,
    workspace: str = ".",
    offline_proofs_source: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """Tool 4 (Mobile Proof): Android Deep Link unmasked SKU proof collector with HITL exit 42."""
    settings = Settings.from_env(workspace)
    return mobile_sku_proof(
        settings,
        run_id,
        offline_proofs_source=Path(offline_proofs_source) if offline_proofs_source else None,
        limit=limit,
    )


@mcp.tool()
def tool_hybrid_adjudicate(
    run_id: str,
    workspace: str = ".",
    use_mock_llm: bool = False,
) -> dict[str, Any]:
    """Tool 5 (Hybrid Adjudicate): ~90% Deterministic Rules (0 Token) + ~10% LLM Structured Output."""
    settings = Settings.from_env(workspace)
    return hybrid_adjudicate(settings, run_id, use_mock_llm=use_mock_llm)


@mcp.tool()
def tool_export_and_diff(
    run_id: str,
    workspace: str = ".",
    prev_run_id: str = "",
) -> dict[str, Any]:
    """Tool 6 (Export & Diff): Dual-table Excel ledger backfill + cross-run incremental Diff."""
    settings = Settings.from_env(workspace)
    return export_and_diff(settings, run_id, prev_run_id=prev_run_id or None)


@mcp.tool()
def run_compliance_inspection(
    run_id: str,
    scope: Literal["tier1", "active", "all"] = "all",
    workspace: str = ".",
    use_mock_llm: bool = False,
) -> dict[str, Any]:
    """End-to-end stateful orchestration of all 6 compliance tools with conditional routing."""
    settings = Settings.from_env(workspace)
    return run_compliance_workflow(settings, run_id, scope=scope, use_mock_llm=use_mock_llm)


@mcp.tool()
def run_hybrid_eval_benchmark(catalog_path: str, eval_cases_path: str) -> dict[str, Any]:
    """Run Golden Eval benchmark comparing Rule-Only vs Hybrid (Rule + LLM Structured Output)."""
    return run_golden_eval(Path(catalog_path), Path(eval_cases_path), use_mock_llm=True)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
