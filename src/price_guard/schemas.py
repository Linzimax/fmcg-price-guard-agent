"""Strongly-typed Pydantic v2 schemas for MCP tools, Hybrid LLM Structured Output, and diffs."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class CoreSkuSpec(BaseModel):
    sku_id: str
    base: str
    spec: str
    box_qty: int = Field(ge=1)
    box_min: float = Field(gt=0)
    unit_min: float = Field(gt=0)
    exclude_keywords: list[str] = Field(default_factory=list)


class ProductListing(BaseModel):
    goods_id: str
    title: str
    price: float | None = None
    sales_text: str = ""
    url: str = ""


class StoreScanRecord(BaseModel):
    store_name: str
    platform: str = "PDD"
    mall_id: str | None = None
    status: Literal["live", "offline", "manual", "not_found"] = "live"
    is_historical_tier1: bool = False
    listings: list[ProductListing] = Field(default_factory=list)


class MobileSkuProof(BaseModel):
    goods_id: str
    spec_text: str
    price: float = Field(gt=0)
    qty: int = Field(ge=1)
    unit_price: float = Field(gt=0)
    is_low: bool
    screenshot_path: str | None = None


class LlmSkuDisambiguation(BaseModel):
    """Pydantic Structured Output schema for ~10% long-tail ambiguous e-commerce titles."""

    is_core_sku: bool = Field(description="Whether this listing strictly represents one of the official core SKUs (not a sub-series or bundle).")
    matched_sku_id: str | None = Field(default=None, description="Matched core SKU ID if is_core_sku is True.")
    pack_qty: int | None = Field(default=None, ge=1, le=48, description="True deliverable bottle/pack count after resolving promotions like 'buy 1 get 1'.")
    is_near_expiry: bool = Field(default=False, description="True if title indicates near-expiry / clearance stock.")
    is_bundle: bool = Field(default=False, description="True if multi-product combo or multi-spec mixed listing.")
    confidence: float = Field(ge=0.0, le=1.0, description="Model confidence score in [0, 1].")
    reasoning: str = Field(max_length=240, description="Concise one-line justification.")


class AdjudicationDecision(BaseModel):
    goods_id: str
    title: str
    matched_sku_id: str | None = None
    matched_sku_name: str | None = None
    route: Literal["rule_high", "mobile_proof", "llm_structured", "pending_mobile", "excluded"]
    qty: int | None = None
    effective_price: float | None = None
    unit_price: float | None = None
    unit_min: float | None = None
    is_near_expiry: bool = False
    is_low_price: Literal["yes", "no", "pending"] = "no"
    confidence: Literal["proof", "high", "llm", "pending"] = "high"
    note: str = ""
    tokens_used: int = 0


class StoreGradeRecord(BaseModel):
    store_name: str
    platform: str
    mall_id: str | None = None
    status: Literal["live", "offline", "manual", "not_found"]
    grade: Literal["tier1", "tier2", "tier3", "offline", "manual"]
    evidence_level: Literal["ironclad_tier1", "pending_sku_tier1", "tier2_pending_check", "no_penalty_risk"]
    is_historical_tier1: bool = False
    duplicate_mall_group: str = ""
    total_brand_items: int = 0
    core_sku_hits: int = 0
    low_price_hits: int = 0
    pending_sku_hits: int = 0
    decisions: list[AdjudicationDecision] = Field(default_factory=list)


class HybridMetrics(BaseModel):
    total_evaluated: int = 0
    rule_resolved: int = 0
    mobile_proof_resolved: int = 0
    llm_routed: int = 0
    pending_mobile: int = 0
    llm_tokens_used: int = 0
    estimated_full_llm_tokens: int = 0
    token_savings_pct: float = 0.0


class StoreTransition(BaseModel):
    store_name: str
    mall_id: str | None = None
    prev_grade: str
    curr_grade: str
    change_type: Literal["new_tier1", "recovered_to_compliant", "false_offline_reopened", "went_offline", "changed"]


class CrossRunDiff(BaseModel):
    curr_run_id: str
    prev_run_id: str | None = None
    summary_counts: dict[str, int] = Field(default_factory=dict)
    transitions: list[StoreTransition] = Field(default_factory=list)
