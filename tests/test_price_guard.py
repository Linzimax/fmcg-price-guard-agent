"""End-to-end & unit tests for FMCG Price Compliance Agent."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from price_guard.adjudicator.eval_suite import run_golden_eval
from price_guard.adjudicator.hybrid import HybridAdjudicator
from price_guard.adjudicator.rule_engine import evaluate_by_rules
from price_guard.config import Settings
from price_guard.executors.adb_tls import parse_uiautomator_xml
from price_guard.executors.mobile_deeplink import MobileDeepLinkExecutor, extract_prices_from_ui_nodes
from price_guard.executors.shortlink_307 import extract_mall_id_from_location
from price_guard.hitl import EXIT_CODE_VERIFY_HITL, HitlCircuitBreaker, JsonlCheckpoint
from price_guard.schemas import CoreSkuSpec, ProductListing
from price_guard.workflow import run_compliance_workflow

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = REPO_ROOT / "examples" / "demo_data"


@pytest.fixture()
def demo_catalog() -> list[CoreSkuSpec]:
    return [CoreSkuSpec.model_validate(x) for x in json.loads((DEMO_DIR / "core_skus_demo.json").read_text(encoding="utf-8"))]


def test_rule_engine_anti_false_positive_guardrails(demo_catalog: list[CoreSkuSpec]) -> None:
    # 1. Non-core sub-series exclusion
    out_zero = evaluate_by_rules(ProductListing(goods_id="1", title="DemoFood 0添加经典生抽 500ml", price=5.0), demo_catalog)
    assert out_zero.decision.route == "excluded"
    assert out_zero.decision.is_low_price == "no"

    # 2. Multi-SKU lowest-price trap (< 0.72x unit_min -> never auto-tier1, route to pending_mobile)
    out_trap = evaluate_by_rules(ProductListing(goods_id="2", title="DemoFood 经典生抽 1.9L*2桶", price=21.0), demo_catalog)
    assert out_trap.decision.route == "pending_mobile"
    assert out_trap.decision.is_low_price == "pending"

    # 3. Single-unit safe band [1.00, 1.65]x unit_min (never mis-infers 1.5x single as 2-pack low price)
    out_single = evaluate_by_rules(ProductListing(goods_id="3", title="DemoFood 经典生抽 500ml", price=13.5), demo_catalog)
    assert out_single.decision.route == "rule_high"
    assert out_single.decision.qty == 1
    assert out_single.decision.is_low_price == "no"

    # 4. Ambiguous promo phrasing routes to ~10% LLM Structured Output
    out_promo = evaluate_by_rules(ProductListing(goods_id="4", title="DemoFood 经典生抽 1.9L 拍1发2", price=36.0), demo_catalog)
    assert out_promo.needs_llm is True


def test_hybrid_router_and_token_savings(demo_catalog: list[CoreSkuSpec]) -> None:
    adj = HybridAdjudicator(demo_catalog, use_mock_llm=True)
    dec_promo = adj.adjudicate_listing(ProductListing(goods_id="P1", title="DemoFood 经典生抽 1.9L 拍1发2", price=36.0))
    assert dec_promo.route == "llm_structured"
    assert dec_promo.qty == 2
    assert dec_promo.unit_price == 18.0
    assert dec_promo.is_low_price == "yes"

    # Low-confidence LLM output degrades safely to pending_mobile (anti-hallucination)
    dec_ambig = adj.adjudicate_listing(ProductListing(goods_id="P2", title="DemoFood 经典生抽 500ml 任选3件多规格可选", price=25.0))
    assert dec_ambig.route == "pending_mobile"
    assert dec_ambig.is_low_price == "pending"


def test_end_to_end_two_batch_workflow_with_diff_and_dedup(tmp_path: Path) -> None:
    settings = Settings.from_env(tmp_path)

    r1 = run_compliance_workflow(
        settings,
        run_id="20261201",
        scope="all",
        catalog_source=DEMO_DIR / "core_skus_demo.json",
        offline_scan_source=DEMO_DIR / "scan_batch_20261201.json",
        offline_proofs_source=DEMO_DIR / "mobile_proofs_demo.json",
        use_mock_llm=True,
    )
    assert r1["status"] == "COMPLETED"
    assert r1["steps"]["3_schedule_queue"]["total_queued"] == 1  # G2001 multi-SKU trap queued for Mobile-Use
    assert r1["steps"]["4_mobile_sku_proof"]["collected_new"] == 1
    assert Path(r1["steps"]["6_export_and_diff"]["table1_path"]).exists()
    assert Path(r1["steps"]["6_export_and_diff"]["table2_path"]).exists()

    # Check batch 1 master: near-expiry store downgraded to tier2, duplicate mall_id flagged
    m1 = json.loads((tmp_path / "runs" / "20261201" / "graded_master.json").read_text(encoding="utf-8"))
    by_name = {s["store_name"]: s for s in m1["stores"]}
    assert by_name["诚信粮油批发行"]["grade"] == "tier2"  # G2001 cleared by Mobile proof, G2002 is near-expiry
    assert "DUP_MALL:88001001" in by_name["优味调味品专营店"]["duplicate_mall_group"]
    assert by_name["优味调味品分店(同主体)"]["grade"] == "tier1"  # 拍1发2 resolved by LLM Structured Output

    # Batch 2: false-offline store reopens at low price -> caught by Cross-Run Diff
    r2 = run_compliance_workflow(
        settings,
        run_id="20261208",
        scope="all",
        catalog_source=DEMO_DIR / "core_skus_demo.json",
        offline_scan_source=DEMO_DIR / "scan_batch_20261208.json",
        offline_proofs_source=DEMO_DIR / "mobile_proofs_demo.json",
        use_mock_llm=True,
    )
    assert r2["status"] == "COMPLETED"
    diff = json.loads(Path(r2["steps"]["6_export_and_diff"]["diff_path"]).read_text(encoding="utf-8"))
    assert diff["prev_run_id"] == "20261201"
    trans_types = {(t["store_name"], t["change_type"]) for t in diff["transitions"]}
    assert ("兴旺百货商行", "false_offline_reopened") in trans_types
    assert ("优味调味品专营店", "recovered_to_compliant") in trans_types


def test_hitl_exit_42_circuit_breaker_and_checkpoint_resume(tmp_path: Path) -> None:
    ckpt = JsonlCheckpoint(tmp_path / "scan.jsonl", key_field="store_name")
    ckpt.append({"store_name": "StoreA", "status": "live"})
    assert ckpt.load_done_keys() == {"StoreA"}

    class FakeCaptchaDevice:
        def shell(self, command: str, timeout: float = 30.0) -> str:
            return ""

        def dump_ui_nodes(self):
            xml = '<hierarchy><node text="请完成安全验证滑块拼图" bounds="[100,200][900,400]" /></hierarchy>'
            return parse_uiautomator_xml(xml)

        def tap(self, x: int, y: int) -> None:
            raise AssertionError("Must NEVER tap screen when CAPTCHA is detected!")

        def press_back(self) -> None:
            raise AssertionError("Must NEVER press back when CAPTCHA is detected!")

        def screencap_png(self, timeout: float = 20.0) -> bytes:
            return b""

    executor = MobileDeepLinkExecutor(FakeCaptchaDevice())
    with pytest.raises(HitlCircuitBreaker) as exc_info:
        executor.collect_sku_proof("G9999", "500ml", 9.0, tmp_path / "shots", settle_sec=0.0)
    assert exc_info.value.exit_code == EXIT_CODE_VERIFY_HITL


def test_protocol_parsers_and_golden_eval() -> None:
    assert extract_mall_id_from_location("https://mobile.example.com/mall_page.html?mall_id=556803257&src=share") == "556803257"

    xml = '<hierarchy><node text="¥" bounds="[100,500][120,540]" /><node text="18.90" bounds="[125,500][220,540]" /></hierarchy>'
    nodes = parse_uiautomator_xml(xml)
    prices = extract_prices_from_ui_nodes(nodes)
    assert prices and prices[0][1] == 18.90

    eval_res = run_golden_eval(DEMO_DIR / "core_skus_demo.json", DEMO_DIR / "golden_eval_cases.json", use_mock_llm=True)
    assert eval_res["hybrid"]["accuracy_pct"] == 100.0
    assert eval_res["hybrid"]["false_positive_count"] == 0
    assert eval_res["hybrid"]["accuracy_pct"] > eval_res["rule_only"]["accuracy_pct"]
    assert eval_res["hybrid"]["token_savings_vs_full_llm_pct"] >= 75.0
