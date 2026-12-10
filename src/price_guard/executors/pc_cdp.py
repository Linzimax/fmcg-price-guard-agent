"""PC Chrome CDP Lightweight Scanner with SearchBudget rate limiting & HITL exit-42 circuit breaker."""

from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path

from price_guard.hitl import EXIT_CODE_AUTH_EXPIRED, EXIT_CODE_VERIFY_HITL, HitlCircuitBreaker, detect_verify_keyword
from price_guard.schemas import ProductListing, StoreScanRecord


@dataclass
class SearchBudget:
    """Rate-limit governor enforcing Stability > Accuracy > Speed."""

    max_per_hour: int = 60
    min_jitter_sec: float = 2.5
    max_jitter_sec: float = 4.5
    timestamps: list[float] = field(default_factory=list)

    def wait_before_request(self) -> float:
        now = time.time()
        self.timestamps = [t for t in self.timestamps if now - t < 3600]
        if len(self.timestamps) >= self.max_per_hour:
            raise HitlCircuitBreaker(
                f"Hourly PC request budget ({self.max_per_hour}/h) reached; pausing safely.",
                platform="pc_cdp",
                exit_code=EXIT_CODE_VERIFY_HITL,
            )
        delay = random.uniform(self.min_jitter_sec, self.max_jitter_sec)
        time.sleep(delay)
        self.timestamps.append(time.time())
        return round(delay, 2)


class PcCdpLightScanner:
    """Connects to user-launched Chrome CDP (9222) for zero-search mall_id store listing scans.

    Platform insight:
    - Store list pages (`mall_page.html?mall_id=...`) expose real prices + `goods_id` with minimal anti-bot friction.
    - Product detail H5 pages (`goods.html?goods_id=...`) mask SKU prices; those are dynamically routed to Mobile-Use.
    """

    def __init__(self, cdp_url: str = "http://127.0.0.1:9222", budget: SearchBudget | None = None):
        self.cdp_url = cdp_url
        self.budget = budget or SearchBudget()

    def scan_store_by_mall_id(
        self,
        store_name: str,
        mall_id: str,
        brand_keywords: tuple[str, ...] = ("生抽", "老抽", "蚝油", "黄豆酱", "海鲜酱"),
        checkpoint_path: Path | None = None,
    ) -> StoreScanRecord:
        """Open mall_page.html?mall_id=<id> over CDP, guard against verification, and harvest brand listings."""
        os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
        from playwright.sync_api import sync_playwright  # optional dependency

        self.budget.wait_before_request()
        listings: list[ProductListing] = []
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(self.cdp_url)
            ctx = browser.contexts[0]
            cookies = {c["name"]: c["value"] for c in ctx.cookies()}
            if not cookies.get("PDDAccessToken"):
                raise HitlCircuitBreaker(
                    "PC browser session expired (missing PDDAccessToken); re-login manually.",
                    platform="pc_cdp",
                    exit_code=EXIT_CODE_AUTH_EXPIRED,
                    checkpoint_path=checkpoint_path,
                )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            url = f"https://mobile.yangkeduo.com/mall_page.html?mall_id={mall_id}"
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            body_text = page.inner_text("body")[:2000]
            verify_kw = detect_verify_keyword(page.url + " " + body_text)
            if verify_kw:
                raise HitlCircuitBreaker(
                    f"PC verification page detected ({verify_kw!r}); scan in Chrome and resume.",
                    platform="pc_cdp",
                    exit_code=EXIT_CODE_VERIFY_HITL,
                    checkpoint_path=checkpoint_path,
                )
            # Extract visible product cards matching target brand keywords
            anchors = page.query_selector_all("a[href*='goods_id=']")
            for a in anchors:
                href = a.get_attribute("href") or ""
                text = (a.inner_text() or "").strip()
                if not any(k in text for k in brand_keywords):
                    continue
                gid = href.split("goods_id=")[-1].split("&")[0]
                listings.append(ProductListing(goods_id=gid, title=text, url=href))

        return StoreScanRecord(
            store_name=store_name,
            platform="PDD",
            mall_id=mall_id,
            status="live" if listings else "offline",
            listings=listings,
        )
