"""Offline Golden Evaluation Suite comparing Rule-Only vs Hybrid (Rule + LLM Structured Output)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from price_guard.adjudicator.hybrid import HybridAdjudicator
from price_guard.schemas import CoreSkuSpec, ProductListing


def run_golden_eval(catalog_path: Path, eval_cases_path: Path, *, use_mock_llm: bool = True) -> dict[str, Any]:
    """Evaluate precision, false-positive rate, and token savings on boundary SKU cases."""
    catalog = [CoreSkuSpec.model_validate(x) for x in json.loads(catalog_path.read_text(encoding="utf-8"))]
    cases = json.loads(eval_cases_path.read_text(encoding="utf-8"))

    def _score(adjudicator: HybridAdjudicator) -> dict[str, Any]:
        correct = 0
        fp = 0
        fn = 0
        pending = 0
        details = []
        for c in cases:
            listing = ProductListing.model_validate(c["listing"])
            dec = adjudicator.adjudicate_listing(listing)
            expected = c["expected_is_low_price"]
            is_ok = dec.is_low_price == expected
            if is_ok:
                correct += 1
            if dec.is_low_price == "yes" and expected != "yes":
                fp += 1
            if dec.is_low_price != "yes" and expected == "yes":
                fn += 1
            if dec.is_low_price == "pending":
                pending += 1
            details.append(
                {
                    "case_id": c["case_id"],
                    "category": c["category"],
                    "expected": expected,
                    "predicted": dec.is_low_price,
                    "route": dec.route,
                    "ok": is_ok,
                }
            )
        total = len(cases)
        m = adjudicator.metrics
        saved = round(
            max(0.0, (1.0 - (m.llm_tokens_used / m.estimated_full_llm_tokens)) * 100.0),
            1,
        ) if m.estimated_full_llm_tokens else 0.0
        return {
            "total_cases": total,
            "accuracy_pct": round(correct / total * 100.0, 1) if total else 0.0,
            "false_positive_count": fp,
            "false_negative_count": fn,
            "pending_mobile_count": pending,
            "llm_routed_count": m.llm_routed,
            "llm_tokens_used": m.llm_tokens_used,
            "token_savings_vs_full_llm_pct": saved,
            "details": details,
        }

    rule_only = HybridAdjudicator(catalog, arbiter=None, use_mock_llm=False)
    hybrid = HybridAdjudicator(catalog, use_mock_llm=use_mock_llm)

    return {
        "rule_only": _score(rule_only),
        "hybrid": _score(hybrid),
    }
