"""Hybrid Adjudicator: ~90% Deterministic Rule Engine (0 Token) + ~10% LLM Structured Output."""

from __future__ import annotations

from collections import defaultdict

from price_guard.adjudicator.llm_arbiter import HeuristicMockArbiter, OpenAIStructuredArbiter, SkuArbiterBackend
from price_guard.adjudicator.rule_engine import evaluate_by_rules
from price_guard.schemas import (
    AdjudicationDecision,
    CoreSkuSpec,
    HybridMetrics,
    MobileSkuProof,
    ProductListing,
    StoreGradeRecord,
    StoreScanRecord,
)

ESTIMATED_TOKENS_PER_FULL_LLM_CALL = 480
LLM_CONFIDENCE_THRESHOLD = 0.80


class HybridAdjudicator:
    """Routes high-confidence listings to 0-token rules and long-tail ambiguous SKUs to LLM Structured Output."""

    def __init__(
        self,
        catalog: list[CoreSkuSpec],
        arbiter: SkuArbiterBackend | None = None,
        *,
        use_mock_llm: bool = False,
    ):
        self.catalog = catalog
        self.arbiter: SkuArbiterBackend | None = arbiter or (HeuristicMockArbiter() if use_mock_llm else None)
        self.metrics = HybridMetrics()

    @classmethod
    def from_settings(
        cls,
        catalog: list[CoreSkuSpec],
        *,
        api_key: str = "",
        base_url: str = "https://api.openai.com/v1",
        model: str = "gpt-4o-mini",
        use_mock_llm: bool = False,
    ) -> "HybridAdjudicator":
        if use_mock_llm:
            return cls(catalog, use_mock_llm=True)
        if api_key:
            return cls(catalog, arbiter=OpenAIStructuredArbiter(api_key, base_url, model))
        return cls(catalog, use_mock_llm=False)

    def adjudicate_listing(
        self,
        listing: ProductListing,
        mobile_proof: MobileSkuProof | None = None,
    ) -> AdjudicationDecision:
        self.metrics.total_evaluated += 1
        self.metrics.estimated_full_llm_tokens += ESTIMATED_TOKENS_PER_FULL_LLM_CALL

        outcome = evaluate_by_rules(listing, self.catalog, mobile_proof=mobile_proof)

        if outcome.decision.route == "mobile_proof":
            self.metrics.mobile_proof_resolved += 1
            return outcome.decision

        if not outcome.needs_llm:
            if outcome.decision.route == "pending_mobile":
                self.metrics.pending_mobile += 1
            else:
                self.metrics.rule_resolved += 1
            return outcome.decision

        # Long-tail ~10% ambiguous SKU -> LLM Structured Output with Pydantic validation
        if self.arbiter is None or outcome.candidate_sku is None:
            self.metrics.pending_mobile += 1
            return outcome.decision

        llm_res, tokens = self.arbiter.disambiguate(listing, outcome.candidate_sku)
        self.metrics.llm_routed += 1
        self.metrics.llm_tokens_used += tokens

        # Hallucination guardrail: low-confidence LLM outputs never auto-penalize; degrade to pending_mobile
        if llm_res.confidence < LLM_CONFIDENCE_THRESHOLD:
            self.metrics.pending_mobile += 1
            return AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=outcome.candidate_sku.sku_id,
                matched_sku_name=f"{outcome.candidate_sku.base} {outcome.candidate_sku.spec}",
                route="pending_mobile",
                effective_price=listing.price,
                unit_min=outcome.candidate_sku.unit_min,
                is_near_expiry=llm_res.is_near_expiry,
                is_low_price="pending",
                confidence="pending",
                note=f"LLM confidence {llm_res.confidence:.2f} < {LLM_CONFIDENCE_THRESHOLD}; deferred to Mobile proof ({llm_res.reasoning})",
                tokens_used=tokens,
            )

        if not llm_res.is_core_sku or llm_res.is_bundle:
            return AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                route="llm_structured",
                is_near_expiry=llm_res.is_near_expiry,
                is_low_price="no",
                confidence="llm",
                note=f"LLM excluded ({llm_res.confidence:.2f}): {llm_res.reasoning}",
                tokens_used=tokens,
            )

        if llm_res.pack_qty is None or listing.price is None or listing.price <= 0:
            self.metrics.pending_mobile += 1
            return AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=outcome.candidate_sku.sku_id,
                matched_sku_name=f"{outcome.candidate_sku.base} {outcome.candidate_sku.spec}",
                route="pending_mobile",
                effective_price=listing.price,
                unit_min=outcome.candidate_sku.unit_min,
                is_near_expiry=llm_res.is_near_expiry,
                is_low_price="pending",
                confidence="pending",
                note=f"LLM could not confirm pack_qty; deferred to Mobile proof ({llm_res.reasoning})",
                tokens_used=tokens,
            )

        unit_price = round(listing.price / llm_res.pack_qty, 2)
        unit_min = outcome.candidate_sku.unit_min
        # Same multi-SKU trap safety guard applies even after LLM disambiguation
        if llm_res.pack_qty > 1 and unit_price < unit_min * 0.72:
            self.metrics.pending_mobile += 1
            return AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=outcome.candidate_sku.sku_id,
                matched_sku_name=f"{outcome.candidate_sku.base} {outcome.candidate_sku.spec}",
                route="pending_mobile",
                qty=llm_res.pack_qty,
                effective_price=listing.price,
                unit_price=unit_price,
                unit_min=unit_min,
                is_near_expiry=llm_res.is_near_expiry,
                is_low_price="pending",
                confidence="pending",
                note=f"LLM qty={llm_res.pack_qty} triggered <0.72x multi-SKU trap guard; deferred to Mobile proof",
                tokens_used=tokens,
            )

        is_low = "yes" if unit_price < unit_min else "no"
        return AdjudicationDecision(
            goods_id=listing.goods_id,
            title=listing.title,
            matched_sku_id=outcome.candidate_sku.sku_id,
            matched_sku_name=f"{outcome.candidate_sku.base} {outcome.candidate_sku.spec}",
            route="llm_structured",
            qty=llm_res.pack_qty,
            effective_price=listing.price,
            unit_price=unit_price,
            unit_min=unit_min,
            is_near_expiry=llm_res.is_near_expiry,
            is_low_price=is_low,
            confidence="llm",
            note=f"LLM Structured Output ({llm_res.confidence:.2f}): ¥{listing.price}/{llm_res.pack_qty}=¥{unit_price} vs min ¥{unit_min} | {llm_res.reasoning}",
            tokens_used=tokens,
        )

    def grade_stores(
        self,
        stores: list[StoreScanRecord],
        mobile_proofs: dict[str, MobileSkuProof] | None = None,
    ) -> tuple[list[StoreGradeRecord], HybridMetrics]:
        proofs = mobile_proofs or {}

        # Cross-store deduplication by permanent mall_id
        mall_groups: dict[str, list[str]] = defaultdict(list)
        for s in stores:
            if s.mall_id:
                mall_groups[s.mall_id].append(s.store_name)

        results: list[StoreGradeRecord] = []
        for s in stores:
            dup_label = ""
            if s.mall_id and len(mall_groups[s.mall_id]) > 1:
                dup_label = f"DUP_MALL:{s.mall_id}({len(mall_groups[s.mall_id])}x)"

            if s.status == "manual":
                results.append(
                    StoreGradeRecord(
                        store_name=s.store_name,
                        platform=s.platform,
                        mall_id=s.mall_id,
                        status="manual",
                        grade="manual",
                        evidence_level="no_penalty_risk",
                        is_historical_tier1=s.is_historical_tier1,
                        duplicate_mall_group=dup_label,
                    )
                )
                continue

            if s.status in ("offline", "not_found") or not s.listings:
                results.append(
                    StoreGradeRecord(
                        store_name=s.store_name,
                        platform=s.platform,
                        mall_id=s.mall_id,
                        status="offline",
                        grade="offline",
                        evidence_level="no_penalty_risk",
                        is_historical_tier1=s.is_historical_tier1,
                        duplicate_mall_group=dup_label,
                    )
                )
                continue

            decisions = [self.adjudicate_listing(item, proofs.get(item.goods_id)) for item in s.listings]
            core_decisions = [d for d in decisions if d.matched_sku_id is not None]
            non_expiry_low = [d for d in core_decisions if d.is_low_price == "yes" and not d.is_near_expiry]
            pending_core = [d for d in core_decisions if d.is_low_price == "pending" and not d.is_near_expiry]

            if not core_decisions:
                grade = "tier3"
                evidence = "no_penalty_risk"
            elif non_expiry_low:
                grade = "tier1"
                has_ironclad = any(d.confidence in ("proof", "high", "llm") for d in non_expiry_low)
                evidence = "ironclad_tier1" if has_ironclad else "pending_sku_tier1"
            else:
                grade = "tier2"
                evidence = "tier2_pending_check" if pending_core else "no_penalty_risk"

            results.append(
                StoreGradeRecord(
                    store_name=s.store_name,
                    platform=s.platform,
                    mall_id=s.mall_id,
                    status="live",
                    grade=grade,
                    evidence_level=evidence,
                    is_historical_tier1=s.is_historical_tier1,
                    duplicate_mall_group=dup_label,
                    total_brand_items=len(s.listings),
                    core_sku_hits=len(core_decisions),
                    low_price_hits=len(non_expiry_low),
                    pending_sku_hits=len(pending_core),
                    decisions=decisions,
                )
            )

        if self.metrics.estimated_full_llm_tokens > 0:
            saved = 1.0 - (self.metrics.llm_tokens_used / self.metrics.estimated_full_llm_tokens)
            self.metrics.token_savings_pct = round(max(0.0, saved * 100.0), 1)
        return results, self.metrics
