"""Six idempotent atomic compliance tools with strict runs/<YYYYMMDD>/ batch isolation.

1. index_sync       - Sync official core SKU baselines & permanent mall_id asset map.
2. light_scan       - PC zero-search store scan with JSONL checkpoint resume.
3. schedule_queue   - Conditional router identifying masked prices & multi-SKU traps for Mobile-Use.
4. mobile_sku_proof - Android Deep Link unmasked SKU verification + screenshot capture + HITL exit 42.
5. hybrid_adjudicate- Hybrid Rule (~90%, 0 Token) + LLM Structured Output (~10%) + mall_id dedup.
6. export_and_diff  - Dual-table Excel ledger backfill + cross-run incremental Diff.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from price_guard.adjudicator.hybrid import HybridAdjudicator
from price_guard.adjudicator.rule_engine import evaluate_by_rules
from price_guard.config import Settings
from price_guard.executors.mobile_deeplink import MobileDeepLinkExecutor
from price_guard.executors.pc_cdp import PcCdpLightScanner
from price_guard.executors.shortlink_307 import resolve_shortlink_to_mall_id
from price_guard.hitl import JsonlCheckpoint
from price_guard.schemas import (
    CoreSkuSpec,
    CrossRunDiff,
    MobileSkuProof,
    StoreGradeRecord,
    StoreScanRecord,
    StoreTransition,
)
from price_guard.trace import RunTracer


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _safe_save_workbook(wb: Workbook, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        wb.save(target)
        return target
    except PermissionError:
        stamp = datetime.now().strftime("%H%M%S")
        fallback = target.with_name(f"{target.stem}_{stamp}{target.suffix}")
        wb.save(fallback)
        return fallback


# ---------------------------------------------------------------------------
# Tool 1: Index Sync (Catalog + Permanent mall_id Asset Map)
# ---------------------------------------------------------------------------
def index_sync(
    settings: Settings,
    *,
    catalog_source: Path | None = None,
    shortlinks: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Sync core SKU catalog and optionally resolve new store shortlinks via HTTP 307."""
    settings.ensure_dirs()
    catalog_path = settings.assets_dir / "core_skus.json"
    mall_map_path = settings.assets_dir / "mall_map.json"

    if catalog_source is not None and catalog_source.exists():
        raw = json.loads(catalog_source.read_text(encoding="utf-8"))
        validated = [CoreSkuSpec.model_validate(item).model_dump() for item in raw]
        _atomic_write_json(catalog_path, validated)

    catalog = [CoreSkuSpec.model_validate(x) for x in json.loads(catalog_path.read_text(encoding="utf-8"))] if catalog_path.exists() else []
    mall_map: dict[str, str] = json.loads(mall_map_path.read_text(encoding="utf-8")) if mall_map_path.exists() else {}

    resolved_new = 0
    if shortlinks:
        for store_name, url in shortlinks.items():
            if store_name in mall_map:
                continue
            mid, _ = resolve_shortlink_to_mall_id(url)
            if mid:
                mall_map[store_name] = mid
                resolved_new += 1
        _atomic_write_json(mall_map_path, mall_map)

    return {
        "catalog_count": len(catalog),
        "mall_map_count": len(mall_map),
        "newly_resolved_malls": resolved_new,
        "catalog_path": str(catalog_path),
        "mall_map_path": str(mall_map_path),
    }


# ---------------------------------------------------------------------------
# Tool 2: PC Light Scan (Idempotent JSONL Checkpoint)
# ---------------------------------------------------------------------------
def light_scan(
    settings: Settings,
    run_id: str,
    *,
    scope: Literal["tier1", "active", "all"] = "tier1",
    offline_source: Path | None = None,
) -> dict[str, Any]:
    """Run PC zero-search store scan (or replay an offline fixture) with JSONL checkpoint resume."""
    run_dir = settings.run_dir(run_id)
    tracer = RunTracer(run_dir)
    ckpt = JsonlCheckpoint(run_dir / "pc_scan.jsonl", key_field="store_name")
    done_names = ckpt.load_done_keys()

    with tracer.span("light_scan", run_id=run_id, scope=scope) as meta:
        scanned_new = 0
        if offline_source is not None:
            raw_stores = json.loads(offline_source.read_text(encoding="utf-8"))
            for item in raw_stores:
                rec = StoreScanRecord.model_validate(item)
                if scope == "tier1" and not rec.is_historical_tier1:
                    continue
                if scope == "active" and rec.status == "offline":
                    continue
                if rec.store_name in done_names:
                    continue
                ckpt.append(rec.model_dump())
                done_names.add(rec.store_name)
                scanned_new += 1
        else:
            mall_map_path = settings.assets_dir / "mall_map.json"
            mall_map: dict[str, str] = json.loads(mall_map_path.read_text(encoding="utf-8")) if mall_map_path.exists() else {}
            scanner = PcCdpLightScanner(cdp_url=settings.cdp_url)
            for store_name, mall_id in mall_map.items():
                if store_name in done_names:
                    continue
                rec = scanner.scan_store_by_mall_id(store_name, mall_id, checkpoint_path=ckpt.path)
                ckpt.append(rec.model_dump())
                done_names.add(store_name)
                scanned_new += 1

        meta["scanned_new"] = scanned_new
        meta["total_checkpointed"] = len(done_names)

    return {
        "run_id": run_id,
        "scope": scope,
        "scanned_new": scanned_new,
        "total_checkpointed": len(done_names),
        "checkpoint_path": str(ckpt.path),
    }


# ---------------------------------------------------------------------------
# Tool 3: Conditional Scheduler (Routes Ambiguous/Masked SKUs to Mobile-Use)
# ---------------------------------------------------------------------------
def schedule_queue(
    settings: Settings,
    run_id: str,
) -> dict[str, Any]:
    """Identify masked prices and multi-SKU traps from PC scan and build Mobile-Use proof queue."""
    run_dir = settings.run_dir(run_id)
    tracer = RunTracer(run_dir)
    catalog = [CoreSkuSpec.model_validate(x) for x in json.loads((settings.assets_dir / "core_skus.json").read_text(encoding="utf-8"))]
    scan_records = [StoreScanRecord.model_validate(r) for r in JsonlCheckpoint(run_dir / "pc_scan.jsonl", "store_name").load_records()]

    queue_ckpt = JsonlCheckpoint(run_dir / "sku_queue.jsonl", key_field="goods_id")
    already_queued = queue_ckpt.load_done_keys()

    with tracer.span("schedule_queue", run_id=run_id) as meta:
        enqueued = 0
        for store in scan_records:
            for item in store.listings:
                if item.goods_id in already_queued:
                    continue
                outcome = evaluate_by_rules(item, catalog)
                if outcome.decision.route == "pending_mobile" and not outcome.needs_llm and outcome.candidate_sku is not None:
                    queue_ckpt.append(
                        {
                            "goods_id": item.goods_id,
                            "store_name": store.store_name,
                            "title": item.title,
                            "target_spec": outcome.candidate_sku.spec,
                            "unit_min": outcome.candidate_sku.unit_min,
                            "reason": outcome.decision.note,
                        }
                    )
                    already_queued.add(item.goods_id)
                    enqueued += 1
        meta["enqueued_mobile_tasks"] = enqueued
        meta["total_queued"] = len(already_queued)

    return {
        "run_id": run_id,
        "enqueued_mobile_tasks": enqueued,
        "total_queued": len(already_queued),
        "queue_path": str(queue_ckpt.path),
    }


# ---------------------------------------------------------------------------
# Tool 4: Mobile-Use Deep Link Proof Collector (HITL exit 42 protected)
# ---------------------------------------------------------------------------
def mobile_sku_proof(
    settings: Settings,
    run_id: str,
    *,
    offline_proofs_source: Path | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Collect unmasked SKU prices + screenshots via Android Deep Link (or replay offline proofs)."""
    run_dir = settings.run_dir(run_id)
    tracer = RunTracer(run_dir)
    queue_items = JsonlCheckpoint(run_dir / "sku_queue.jsonl", "goods_id").load_records()
    cache_path = run_dir / "sku_verified_cache.json"
    cache: dict[str, Any] = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}

    with tracer.span("mobile_sku_proof", run_id=run_id, queue_size=len(queue_items)) as meta:
        collected_new = 0
        if offline_proofs_source is not None and offline_proofs_source.exists():
            offline_map = json.loads(offline_proofs_source.read_text(encoding="utf-8"))
            for q in queue_items[:limit]:
                gid = str(q["goods_id"])
                if gid in cache or gid not in offline_map:
                    continue
                proof = MobileSkuProof.model_validate(offline_map[gid])
                cache[gid] = proof.model_dump()
                collected_new += 1
        elif queue_items:
            if not (settings.adb_direct and settings.adb_cert_path and settings.adb_key_path):
                raise RuntimeError("ADB_DIRECT, ADB_CERT_PATH, and ADB_KEY_PATH are required for live Mobile-Use execution.")
            executor = MobileDeepLinkExecutor.from_tls_adb(settings.adb_direct, settings.adb_cert_path, settings.adb_key_path)
            proof_dir = run_dir / "proof_shots"
            for q in queue_items[:limit]:
                gid = str(q["goods_id"])
                if gid in cache:
                    continue
                proof = executor.collect_sku_proof(
                    goods_id=gid,
                    target_spec=q["target_spec"],
                    unit_min=float(q["unit_min"]),
                    proof_dir=proof_dir,
                    checkpoint_path=cache_path,
                )
                if proof is not None:
                    cache[gid] = proof.model_dump()
                    collected_new += 1
                    _atomic_write_json(cache_path, cache)

        _atomic_write_json(cache_path, cache)
        meta["collected_new"] = collected_new
        meta["total_cached_proofs"] = len(cache)

    return {
        "run_id": run_id,
        "collected_new": collected_new,
        "total_cached_proofs": len(cache),
        "cache_path": str(cache_path),
    }


# ---------------------------------------------------------------------------
# Tool 5: Hybrid Adjudicate (~90% Rule + ~10% LLM Structured Output + Dedup)
# ---------------------------------------------------------------------------
def hybrid_adjudicate(
    settings: Settings,
    run_id: str,
    *,
    use_mock_llm: bool = False,
) -> dict[str, Any]:
    """Run Hybrid Rule+LLM adjudication over current batch only (strict batch isolation)."""
    run_dir = settings.run_dir(run_id)
    tracer = RunTracer(run_dir)
    catalog = [CoreSkuSpec.model_validate(x) for x in json.loads((settings.assets_dir / "core_skus.json").read_text(encoding="utf-8"))]
    stores = [StoreScanRecord.model_validate(r) for r in JsonlCheckpoint(run_dir / "pc_scan.jsonl", "store_name").load_records()]

    cache_path = run_dir / "sku_verified_cache.json"
    raw_cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    mobile_proofs = {gid: MobileSkuProof.model_validate(v) for gid, v in raw_cache.items()}

    with tracer.span("hybrid_adjudicate", run_id=run_id, store_count=len(stores)) as meta:
        adjudicator = HybridAdjudicator.from_settings(
            catalog,
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
            model=settings.llm_model,
            use_mock_llm=use_mock_llm,
        )
        graded, metrics = adjudicator.grade_stores(stores, mobile_proofs=mobile_proofs)
        master_path = run_dir / "graded_master.json"
        _atomic_write_json(
            master_path,
            {
                "run_id": run_id,
                "metrics": metrics.model_dump(),
                "stores": [g.model_dump() for g in graded],
            },
        )
        grade_counts: dict[str, int] = {}
        for g in graded:
            grade_counts[g.grade] = grade_counts.get(g.grade, 0) + 1
        meta["grade_counts"] = grade_counts
        meta["token_savings_pct"] = metrics.token_savings_pct

    return {
        "run_id": run_id,
        "store_count": len(graded),
        "grade_counts": grade_counts,
        "hybrid_metrics": metrics.model_dump(),
        "master_path": str(master_path),
    }


# ---------------------------------------------------------------------------
# Tool 6: Export Dual Ledgers & Cross-Run Incremental Diff
# ---------------------------------------------------------------------------
def _find_previous_run_id(runs_dir: Path, curr_run_id: str) -> str | None:
    if not runs_dir.exists():
        return None
    candidates = sorted(
        d.name for d in runs_dir.iterdir()
        if d.is_dir() and d.name < curr_run_id and (d / "graded_master.json").exists()
    )
    return candidates[-1] if candidates else None


def _write_ledger_excel(path: Path, title: str, rows: list[StoreGradeRecord]) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    headers = [
        "Store Name",
        "Platform",
        "Permanent mall_id",
        "Status",
        "Grade",
        "Evidence Level",
        "Duplicate Mall Group",
        "Brand Items",
        "Core SKU Hits",
        "Low Price Hits",
        "Pending Mobile SKUs",
    ]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(bold=True, color="FFFFFF")
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    for r in rows:
        ws.append([
            r.store_name,
            r.platform,
            r.mall_id or "",
            r.status,
            r.grade,
            r.evidence_level,
            r.duplicate_mall_group,
            r.total_brand_items,
            r.core_sku_hits,
            r.low_price_hits,
            r.pending_sku_hits,
        ])
    return _safe_save_workbook(wb, path)


def export_and_diff(
    settings: Settings,
    run_id: str,
    *,
    prev_run_id: str | None = None,
) -> dict[str, Any]:
    """Export dual compliance Excel ledgers and compute cross-run incremental Diff."""
    run_dir = settings.run_dir(run_id)
    tracer = RunTracer(run_dir)
    master = json.loads((run_dir / "graded_master.json").read_text(encoding="utf-8"))
    curr_stores = [StoreGradeRecord.model_validate(x) for x in master["stores"]]

    with tracer.span("export_and_diff", run_id=run_id) as meta:
        hist_tier1 = [s for s in curr_stores if s.is_historical_tier1]
        t1_path = _write_ledger_excel(run_dir / f"table1_tier1_review_{run_id}.xlsx", "Tier1_Review", hist_tier1)
        t2_path = _write_ledger_excel(run_dir / f"table2_full_ledger_{run_id}.xlsx", "Full_Ledger", curr_stores)

        prev_id = prev_run_id or _find_previous_run_id(settings.runs_dir, run_id)
        transitions: list[StoreTransition] = []
        if prev_id and (settings.runs_dir / prev_id / "graded_master.json").exists():
            prev_master = json.loads((settings.runs_dir / prev_id / "graded_master.json").read_text(encoding="utf-8"))
            prev_map = {s["store_name"]: s["grade"] for s in prev_master["stores"]}
            for s in curr_stores:
                pg = prev_map.get(s.store_name)
                if pg is None or pg == s.grade:
                    continue
                if pg == "offline" and s.grade != "offline":
                    ctype = "false_offline_reopened"
                elif s.grade == "tier1":
                    ctype = "new_tier1"
                elif pg == "tier1" and s.grade in ("tier2", "tier3"):
                    ctype = "recovered_to_compliant"
                elif s.grade == "offline":
                    ctype = "went_offline"
                else:
                    ctype = "changed"
                transitions.append(
                    StoreTransition(
                        store_name=s.store_name,
                        mall_id=s.mall_id,
                        prev_grade=pg,
                        curr_grade=s.grade,
                        change_type=ctype,
                    )
                )

        summary_counts: dict[str, int] = {}
        for s in curr_stores:
            summary_counts[s.grade] = summary_counts.get(s.grade, 0) + 1

        diff = CrossRunDiff(
            curr_run_id=run_id,
            prev_run_id=prev_id,
            summary_counts=summary_counts,
            transitions=transitions,
        )
        diff_name = f"diff_vs_{prev_id}.json" if prev_id else f"diff_baseline_{run_id}.json"
        diff_path = run_dir / diff_name
        _atomic_write_json(diff_path, diff.model_dump())
        meta["transitions"] = len(transitions)
        meta["prev_run_id"] = prev_id

    return {
        "run_id": run_id,
        "prev_run_id": prev_id,
        "table1_path": str(t1_path),
        "table2_path": str(t2_path),
        "diff_path": str(diff_path),
        "transition_count": len(transitions),
        "summary_counts": summary_counts,
    }
