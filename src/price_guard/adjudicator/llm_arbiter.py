"""LLM Structured Output arbiter for ~10% long-tail ambiguous SKU disambiguation.

Supports any OpenAI-compatible endpoint via `OPENAI_API_KEY` + `OPENAI_BASE_URL` with strict
Pydantic v2 Structured Output validation. Also provides a deterministic local fallback
arbiter for offline demos / CI tests when no API key is configured.
"""

from __future__ import annotations

import json
import re
from typing import Protocol

from price_guard.schemas import CoreSkuSpec, LlmSkuDisambiguation, ProductListing

SYSTEM_PROMPT = (
    "You are an FMCG e-commerce price compliance adjudicator. "
    "Given a noisy product title, listed price, and candidate official core SKU baseline, "
    "determine whether it strictly matches the core SKU (not a combo or sub-series), "
    "resolve true deliverable pack quantity (e.g., '拍1发2' -> 2, '买1送1' -> 2), "
    "and detect near-expiry clearance wording. Respond strictly in JSON matching the schema."
)


class SkuArbiterBackend(Protocol):
    def disambiguate(self, listing: ProductListing, candidate: CoreSkuSpec) -> tuple[LlmSkuDisambiguation, int]:
        """Return (validated LlmSkuDisambiguation, tokens_used)."""
        ...


class OpenAIStructuredArbiter:
    """Production OpenAI-compatible Structured Output backend with Pydantic validation."""

    def __init__(self, api_key: str, base_url: str, model: str = "gpt-4o-mini"):
        self.api_key = api_key
        self.base_url = base_url
        self.model = model

    def disambiguate(self, listing: ProductListing, candidate: CoreSkuSpec) -> tuple[LlmSkuDisambiguation, int]:
        from openai import OpenAI  # optional dependency

        client = OpenAI(api_key=self.api_key, base_url=self.base_url)
        user_prompt = json.dumps(
            {
                "title": listing.title,
                "listed_price": listing.price,
                "candidate_sku": candidate.model_dump(),
            },
            ensure_ascii=False,
        )
        resp = client.chat.completions.create(
            model=self.model,
            temperature=0.0,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "sku_disambiguation",
                    "strict": True,
                    "schema": LlmSkuDisambiguation.model_json_schema(),
                },
            },
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        )
        raw = resp.choices[0].message.content or "{}"
        parsed = LlmSkuDisambiguation.model_validate_json(raw)
        tokens = int(getattr(getattr(resp, "usage", None), "total_tokens", 0) or 0)
        return parsed, tokens


class HeuristicMockArbiter:
    """Offline deterministic mock of LLM Structured Output for demos, CI, and Golden Eval."""

    def disambiguate(self, listing: ProductListing, candidate: CoreSkuSpec) -> tuple[LlmSkuDisambiguation, int]:
        t = listing.title
        is_bundle = any(k in t for k in ("组合", "套装", "+", "搭配", "混发", "老抽+生抽"))
        is_near = any(k in t for k in ("临期", "近效期", "效期", "清仓"))

        if is_bundle:
            return (
                LlmSkuDisambiguation(
                    is_core_sku=False,
                    matched_sku_id=None,
                    pack_qty=None,
                    is_near_expiry=is_near,
                    is_bundle=True,
                    confidence=0.93,
                    reasoning="Multi-product bundle detected; excluded from single-SKU baseline check.",
                ),
                420,
            )

        # Resolve promo phrasing like 拍1发2 / 拍1发3 / 买1送1 / 买2送1
        m_pai = re.search(r"拍[一1]发([二两2三3四4])", t)
        if m_pai:
            mp = {"二": 2, "两": 2, "2": 2, "三": 3, "3": 3, "四": 4, "4": 4}
            qty = mp[m_pai.group(1)]
            return (
                LlmSkuDisambiguation(
                    is_core_sku=True,
                    matched_sku_id=candidate.sku_id,
                    pack_qty=qty,
                    is_near_expiry=is_near,
                    is_bundle=False,
                    confidence=0.92,
                    reasoning=f"Resolved promo '拍1发{qty}' -> deliverable pack_qty={qty}.",
                ),
                460,
            )

        m_buy = re.search(r"买([一1二两2])送([一1二两2])", t)
        if m_buy:
            mp = {"一": 1, "1": 1, "二": 2, "两": 2, "2": 2}
            qty = mp[m_buy.group(1)] + mp[m_buy.group(2)]
            return (
                LlmSkuDisambiguation(
                    is_core_sku=True,
                    matched_sku_id=candidate.sku_id,
                    pack_qty=qty,
                    is_near_expiry=is_near,
                    is_bundle=False,
                    confidence=0.90,
                    reasoning=f"Resolved buy-get promo -> deliverable pack_qty={qty}.",
                ),
                450,
            )

        # Unresolvable multi-option listing -> low confidence so Hybrid router safely defers to Mobile proof
        return (
            LlmSkuDisambiguation(
                is_core_sku=True,
                matched_sku_id=candidate.sku_id,
                pack_qty=None,
                is_near_expiry=is_near,
                is_bundle=False,
                confidence=0.45,
                reasoning="Multi-option listing without deterministic pack count; defer to Mobile-Use proof.",
            ),
            390,
        )
