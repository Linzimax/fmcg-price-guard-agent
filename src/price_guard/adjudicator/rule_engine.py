"""Deterministic Rule Engine for FMCG SKU matching & anti-false-positive price adjudication.

Covers ~90% of high-confidence e-commerce listings at 0 LLM tokens while enforcing strict
anti-false-positive guardrails:
1. Sub-series exclusion (0-additive, organic, reduced-salt, specialty variants).
2. Multi-product combo & mixed-spec detection.
3. Multi-SKU lowest-price trap interception (< 0.72x unit_min -> pending_mobile, never auto-tier1).
4. Single-bottle price inference band [1.00, 1.65]x unit_min (never mis-infers 1.5x single as 2-pack low price).
5. Ambiguous promo patterns ("buy 1 get 1", "拍1发2", "买赠", "随机发") explicitly flagged for LLM / Mobile routing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from price_guard.schemas import AdjudicationDecision, CoreSkuSpec, MobileSkuProof, ProductListing

GLOBAL_EXCLUDE: tuple[str, ...] = (
    "0添加",
    "零添加",
    "有机",
    "黑豆",
    "铁强化",
    "低钠",
    "淡盐",
    "轻醇",
    "醇鲜",
    "头道",
    "古道",
    "拌饭酱",
    "凉拌酱油",
    "蒸鱼豉油",
    "白灼汁",
)

NEAR_EXPIRY_KEYWORDS: tuple[str, ...] = ("临期", "近效期", "日期新旧随机", "清仓特价临期", "特价处理临期")

COMBO_PAT = re.compile(r"(?:生抽.{0,3}\+.{0,3}老抽|老抽.{0,3}\+.{0,3}生抽|组合装|搭配装|套装|全家福|调味组合)")
MULTI_SPEC_PAT = re.compile(r"\d+(?:\.\d+)?(?:ml|l|kg|g)\s*/\s*\d+(?:\.\d+)?(?:ml|l|kg|g)")
AMBIGUOUS_PROMO_PAT = re.compile(r"(?:拍[一1]发[二两2三3]|买[一1]送[一1]|买赠|送同款|赠品|多规格可选|任选\d|随机发)")

CN_NUM: dict[str, int] = {
    "一": 1,
    "二": 2,
    "两": 2,
    "俩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十二": 12,
}


@dataclass(frozen=True)
class RuleOutcome:
    decision: AdjudicationDecision
    needs_llm: bool = False
    ambiguity_reason: str = ""
    candidate_sku: CoreSkuSpec | None = None


def norm_title(title: str) -> str:
    s = (title or "").lower()
    s = s.replace("毫升", "ml").replace("千克", "kg").replace("公斤", "kg")
    s = s.replace("升", "l").replace("克", "g")
    s = s.replace("×", "*").replace("x", "*").replace("Ｘ", "*").replace("＊", "*")
    s = s.replace(" ", "")
    return s


def match_spec(tnorm: str, spec: str) -> bool:
    s = spec.lower()
    equiv: dict[str, str] = {
        "500ml": r"(?:^|[^0-9.])500ml",
        "750ml": r"(?:^|[^0-9.])750ml",
        "1.28l": r"(?:^|[^0-9.])(?:1\.28l|1280ml)",
        "1.9l": r"(?:^|[^0-9.])(?:1\.9l|1900ml)",
        "4.9l": r"(?:^|[^0-9.])(?:4\.9l|4900ml|4\.9kg)",
        "800g": r"(?:^|[^0-9.])800g",
        "1kg": r"(?:^|[^0-9.])(?:1kg|1000g|2斤)",
        "2kg": r"(?:^|[^0-9.])(?:2kg|2000g|4斤)",
        "6kg": r"(?:^|[^0-9.])(?:6kg|6000g|12斤)",
        "10kg": r"(?:^|[^0-9.])(?:10kg|10000g|20斤)",
    }
    pat = equiv.get(s)
    if pat:
        return bool(re.search(pat, tnorm))
    return s in tnorm


def match_base(tnorm: str, sku: CoreSkuSpec) -> bool:
    base_norm = norm_title(sku.base)
    if base_norm not in tnorm:
        return False
    for ex in sku.exclude_keywords:
        if norm_title(ex) in tnorm:
            return False
    return True


def parse_explicit_qty(title: str, box_qty: int) -> tuple[int | None, str | None]:
    tnorm = norm_title(title)
    max_q = max(24, box_qty * 2)

    m = re.search(r"(?:ml|l|kg|g|斤)\*(\d{1,2})(?:[^0-9]|$)", tnorm)
    if m:
        q = int(m.group(1))
        if 1 <= q <= max_q:
            return q, f"title_explicit(*{q})"

    m = re.search(r"(\d{1,2})\s*(?:瓶|桶|袋|罐|支|壶)(?:装|整箱|包邮)?", tnorm)
    if m:
        q = int(m.group(1))
        if 1 <= q <= max_q:
            return q, f"title_explicit({q}pcs)"

    m = re.search(r"(十二|[一二两俩三四五六七八九十])(?:瓶|桶|袋|罐|支|壶)", tnorm)
    if m:
        q = CN_NUM.get(m.group(1))
        if q:
            return q, f"title_explicit_cn({q}pcs)"

    if re.search(r"(?:^|[^0-9])2箱|两箱|二箱", tnorm):
        return box_qty * 2, f"title_explicit(2box={box_qty * 2})"
    if "半箱" in tnorm and box_qty >= 2:
        return max(1, box_qty // 2), f"title_explicit(half_box={max(1, box_qty // 2)})"
    if re.search(r"整箱|一箱|1箱|原箱", tnorm):
        return box_qty, f"title_explicit(1box={box_qty})"

    return None, None


def evaluate_by_rules(
    listing: ProductListing,
    catalog: list[CoreSkuSpec],
    mobile_proof: MobileSkuProof | None = None,
) -> RuleOutcome:
    """Run deterministic rule engine on one product listing."""
    tnorm = norm_title(listing.title)
    is_near_expiry = any(k in tnorm for k in NEAR_EXPIRY_KEYWORDS)

    # 1. Global non-core sub-series exclusion
    for ex in GLOBAL_EXCLUDE:
        if ex in tnorm:
            return RuleOutcome(
                decision=AdjudicationDecision(
                    goods_id=listing.goods_id,
                    title=listing.title,
                    route="excluded",
                    is_near_expiry=is_near_expiry,
                    is_low_price="no",
                    confidence="high",
                    note=f"Excluded non-core sub-series: {ex}",
                )
            )

    # 2. Match against official core SKU catalog (longest base first to avoid prefix collision)
    matched: CoreSkuSpec | None = None
    for sku in sorted(catalog, key=lambda s: len(s.base), reverse=True):
        if ("薄盐" in tnorm or "减盐" in tnorm) and ("薄盐" not in sku.base):
            continue
        if match_base(tnorm, sku) and match_spec(tnorm, sku.spec):
            matched = sku
            break

    if matched is None:
        return RuleOutcome(
            decision=AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                route="excluded",
                is_near_expiry=is_near_expiry,
                is_low_price="no",
                confidence="high",
                note="Not in official core SKU catalog",
            )
        )

    # 3. Tier-3 ironclad override: Android Deep Link unmasked SKU proof
    if mobile_proof is not None:
        return RuleOutcome(
            decision=AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=matched.sku_id,
                matched_sku_name=f"{matched.base} {matched.spec}",
                route="mobile_proof",
                qty=mobile_proof.qty,
                effective_price=mobile_proof.price,
                unit_price=mobile_proof.unit_price,
                unit_min=matched.unit_min,
                is_near_expiry=is_near_expiry,
                is_low_price="yes" if mobile_proof.is_low else "no",
                confidence="proof",
                note=f"Mobile DeepLink verified: {mobile_proof.spec_text} ¥{mobile_proof.price}/{mobile_proof.qty}=¥{mobile_proof.unit_price}",
            ),
            candidate_sku=matched,
        )

    # 4. Combo / mixed-spec guard -> route to LLM for semantic disambiguation if promo/combo mixed
    is_combo = bool(COMBO_PAT.search(tnorm))
    is_multi_spec = bool(MULTI_SPEC_PAT.search(tnorm))
    if is_combo or is_multi_spec:
        return RuleOutcome(
            decision=AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=matched.sku_id,
                matched_sku_name=f"{matched.base} {matched.spec}",
                route="excluded",
                unit_min=matched.unit_min,
                is_near_expiry=is_near_expiry,
                is_low_price="no",
                confidence="high",
                note="Excluded combo/multi-spec mixed listing",
            ),
            needs_llm=bool(AMBIGUOUS_PROMO_PAT.search(tnorm)),
            ambiguity_reason="combo_or_multispec_with_promo" if AMBIGUOUS_PROMO_PAT.search(tnorm) else "",
            candidate_sku=matched,
        )

    # 5. Ambiguous promo phrasing (e.g., 拍1发2 / 买1送1 / 任选) -> route to ~10% LLM Structured Output
    if AMBIGUOUS_PROMO_PAT.search(tnorm):
        return RuleOutcome(
            decision=AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=matched.sku_id,
                matched_sku_name=f"{matched.base} {matched.spec}",
                route="pending_mobile",
                effective_price=listing.price,
                unit_min=matched.unit_min,
                is_near_expiry=is_near_expiry,
                is_low_price="pending",
                confidence="pending",
                note="Ambiguous promo wording; routed for LLM semantic disambiguation",
            ),
            needs_llm=True,
            ambiguity_reason="ambiguous_promo_qty",
            candidate_sku=matched,
        )

    # 6. Missing or masked PC price -> needs mobile Deep Link proof
    if listing.price is None or listing.price <= 0:
        return RuleOutcome(
            decision=AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=matched.sku_id,
                matched_sku_name=f"{matched.base} {matched.spec}",
                route="pending_mobile",
                unit_min=matched.unit_min,
                is_near_expiry=is_near_expiry,
                is_low_price="pending",
                confidence="pending",
                note="Masked/missing PC price; requires Mobile-Use DeepLink proof",
            ),
            candidate_sku=matched,
        )

    explicit_qty, explicit_src = parse_explicit_qty(listing.title, matched.box_qty)
    unit_min = matched.unit_min

    if explicit_qty is not None:
        unit_price = round(listing.price / explicit_qty, 2)
        # Multi-SKU lowest-price trap guard: < 0.72x unit_min when qty > 1 is likely displaying single-bottle SKU price
        if explicit_qty > 1 and unit_price < unit_min * 0.72:
            return RuleOutcome(
                decision=AdjudicationDecision(
                    goods_id=listing.goods_id,
                    title=listing.title,
                    matched_sku_id=matched.sku_id,
                    matched_sku_name=f"{matched.base} {matched.spec}",
                    route="pending_mobile",
                    qty=explicit_qty,
                    effective_price=listing.price,
                    unit_price=unit_price,
                    unit_min=unit_min,
                    is_near_expiry=is_near_expiry,
                    is_low_price="pending",
                    confidence="pending",
                    note=f"Multi-SKU trap guard ({explicit_src}): ¥{unit_price} < 0.72x ¥{unit_min}; needs Mobile proof",
                ),
                candidate_sku=matched,
            )

        is_low = "yes" if unit_price < unit_min else "no"
        return RuleOutcome(
            decision=AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=matched.sku_id,
                matched_sku_name=f"{matched.base} {matched.spec}",
                route="rule_high",
                qty=explicit_qty,
                effective_price=listing.price,
                unit_price=unit_price,
                unit_min=unit_min,
                is_near_expiry=is_near_expiry,
                is_low_price=is_low,
                confidence="high",
                note=f"{explicit_src}: ¥{listing.price}/{explicit_qty}=¥{unit_price} vs min ¥{unit_min}",
            ),
            candidate_sku=matched,
        )

    # 7. No explicit quantity in title: single-unit safe band [1.00, 1.65]x unit_min
    ratio = listing.price / unit_min
    if 1.00 <= ratio <= 1.65:
        return RuleOutcome(
            decision=AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=matched.sku_id,
                matched_sku_name=f"{matched.base} {matched.spec}",
                route="rule_high",
                qty=1,
                effective_price=listing.price,
                unit_price=round(listing.price, 2),
                unit_min=unit_min,
                is_near_expiry=is_near_expiry,
                is_low_price="no",
                confidence="high",
                note=f"Single-unit safe band ({ratio:.2f}x min): compliant",
            ),
            candidate_sku=matched,
        )
    if 0.72 <= ratio < 1.00:
        return RuleOutcome(
            decision=AdjudicationDecision(
                goods_id=listing.goods_id,
                title=listing.title,
                matched_sku_id=matched.sku_id,
                matched_sku_name=f"{matched.base} {matched.spec}",
                route="rule_high",
                qty=1,
                effective_price=listing.price,
                unit_price=round(listing.price, 2),
                unit_min=unit_min,
                is_near_expiry=is_near_expiry,
                is_low_price="yes",
                confidence="high",
                note=f"Single-unit below baseline ({ratio:.2f}x min): low price",
            ),
            candidate_sku=matched,
        )

    # Ambiguous multi-pack price (> 1.65x or < 0.72x without explicit qty) -> LLM / Mobile
    return RuleOutcome(
        decision=AdjudicationDecision(
            goods_id=listing.goods_id,
            title=listing.title,
            matched_sku_id=matched.sku_id,
            matched_sku_name=f"{matched.base} {matched.spec}",
            route="pending_mobile",
            effective_price=listing.price,
            unit_min=unit_min,
            is_near_expiry=is_near_expiry,
            is_low_price="pending",
            confidence="pending",
            note=f"Unstated pack qty (price ratio {ratio:.2f}x); routed for semantic/mobile verification",
        ),
        needs_llm=True,
        ambiguity_reason="unstated_pack_qty",
        candidate_sku=matched,
    )
