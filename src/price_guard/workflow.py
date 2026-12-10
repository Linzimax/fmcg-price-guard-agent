"""Stateful Agentic Workflow Orchestrator with conditional Mobile-Use routing."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from price_guard.config import Settings
from price_guard.hitl import HitlCircuitBreaker
from price_guard.tools.atomic import (
    export_and_diff,
    hybrid_adjudicate,
    index_sync,
    light_scan,
    mobile_sku_proof,
    schedule_queue,
)


def run_compliance_workflow(
    settings: Settings,
    run_id: str,
    *,
    scope: Literal["tier1", "active", "all"] = "all",
    catalog_source: Path | None = None,
    offline_scan_source: Path | None = None,
    offline_proofs_source: Path | None = None,
    use_mock_llm: bool = False,
    prev_run_id: str | None = None,
) -> dict[str, Any]:
    """Orchestrate all 6 idempotent tools with conditional Mobile-Use drill-down & HITL handling."""
    report: dict[str, Any] = {"run_id": run_id, "scope": scope, "status": "COMPLETED", "steps": {}}
    try:
        report["steps"]["1_index_sync"] = index_sync(settings, catalog_source=catalog_source)
        report["steps"]["2_light_scan"] = light_scan(
            settings,
            run_id,
            scope=scope,
            offline_source=offline_scan_source,
        )
        sched = schedule_queue(settings, run_id)
        report["steps"]["3_schedule_queue"] = sched

        # Conditional routing: only invoke Android Mobile-Use branch when masked/trap SKUs exist
        if sched["total_queued"] > 0:
            report["steps"]["4_mobile_sku_proof"] = mobile_sku_proof(
                settings,
                run_id,
                offline_proofs_source=offline_proofs_source,
            )
        else:
            report["steps"]["4_mobile_sku_proof"] = {"skipped": True, "reason": "No masked or multi-SKU trap items queued"}

        report["steps"]["5_hybrid_adjudicate"] = hybrid_adjudicate(settings, run_id, use_mock_llm=use_mock_llm)
        report["steps"]["6_export_and_diff"] = export_and_diff(settings, run_id, prev_run_id=prev_run_id)
        return report
    except HitlCircuitBreaker as exc:
        report["status"] = "HITL_PAUSED"
        report["hitl"] = exc.to_payload()
        return report
