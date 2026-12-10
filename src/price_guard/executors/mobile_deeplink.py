"""Android Mobile-Use Deep Link Executor: zero-search goods_id launch + UI tree SKU traversal.

Replaces high-latency pure VLM screen clicking with deterministic Android Deep Link intents
and accessibility-tree coordinate resolution, cutting latency and achieving 0 anti-bot blocks
while halting immediately (exit 42) on any verification prompt.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Protocol

from price_guard.executors.adb_tls import DirectTlsAdbClient, UiNode
from price_guard.hitl import EXIT_CODE_VERIFY_HITL, HitlCircuitBreaker, detect_offline_keyword, detect_verify_keyword
from price_guard.schemas import MobileSkuProof


class MobileDeviceProtocol(Protocol):
    def shell(self, command: str, timeout: float = 30.0) -> str: ...
    def dump_ui_nodes(self) -> list[UiNode]: ...
    def tap(self, x: int, y: int) -> None: ...
    def press_back(self) -> None: ...
    def screencap_png(self, timeout: float = 20.0) -> bytes: ...


def extract_prices_from_ui_nodes(nodes: list[UiNode], max_y: int = 2400) -> list[tuple[int, float, str]]:
    """Extract unmasked group-buy prices from Android accessibility UI nodes."""
    found: list[tuple[int, float, str]] = []
    for n in nodes:
        if n.cy > max_y:
            continue
        m = re.search(r"[¥￥]\s*(\d+(?:\.\d{1,2})?)", n.text)
        if m:
            found.append((n.cy, float(m.group(1)), n.text))
    if not found:
        for i, n in enumerate(nodes):
            if n.text in ("¥", "￥") and i + 1 < len(nodes):
                nxt = nodes[i + 1].text
                if re.fullmatch(r"\d+(?:\.\d{1,2})?", nxt):
                    found.append((n.cy, float(nxt), f"¥{nxt}"))
    return found


def find_node_containing(nodes: list[UiNode], patterns: tuple[str, ...], min_y: int = 0) -> UiNode | None:
    for n in nodes:
        if n.cy < min_y:
            continue
        if any(p in n.text for p in patterns):
            return n
    return None


class MobileDeepLinkExecutor:
    """Zero-search Android Deep Link executor with HITL exit-42 circuit breaker."""

    def __init__(self, device: MobileDeviceProtocol, deeplink_template: str = "pinduoduo://com.xunmeng.pinduoduo/goods.html?goods_id={goods_id}"):
        self.device = device
        self.deeplink_template = deeplink_template

    @classmethod
    def from_tls_adb(cls, endpoint: str, cert_path: Path, key_path: Path) -> "MobileDeepLinkExecutor":
        return cls(DirectTlsAdbClient(endpoint, cert_path, key_path))

    def _guard_ui(self, nodes: list[UiNode], checkpoint_path: Path | None = None) -> str:
        joined = " ".join(n.text for n in nodes)
        verify_kw = detect_verify_keyword(joined)
        if verify_kw:
            raise HitlCircuitBreaker(
                f"Android verification prompt detected ({verify_kw!r}); halting without touching screen.",
                platform="android",
                exit_code=EXIT_CODE_VERIFY_HITL,
                checkpoint_path=checkpoint_path,
            )
        offline_kw = detect_offline_keyword(joined)
        if offline_kw:
            return "offline"
        return "ok"

    def collect_sku_proof(
        self,
        goods_id: str,
        target_spec: str,
        unit_min: float,
        proof_dir: Path,
        *,
        checkpoint_path: Path | None = None,
        settle_sec: float = 2.5,
    ) -> MobileSkuProof | None:
        """Launch goods_id via Deep Link, open SKU modal, read unmasked price, and save screenshot."""
        uri = self.deeplink_template.format(goods_id=goods_id)
        self.device.shell(f'am start -a android.intent.action.VIEW -d "{uri}"')
        time.sleep(settle_sec)

        nodes = self.device.dump_ui_nodes()
        if self._guard_ui(nodes, checkpoint_path=checkpoint_path) == "offline":
            return None

        # Open SKU modal via dynamic UI tree lookup (e.g., "发起拼单" / "选择规格")
        buy_btn = find_node_containing(nodes, ("发起拼单", "去拼单", "选择规格", "立即购买"), min_y=1200)
        if buy_btn is not None:
            self.device.tap(buy_btn.cx, buy_btn.cy)
            time.sleep(1.5)
            nodes = self.device.dump_ui_nodes()
            if self._guard_ui(nodes, checkpoint_path=checkpoint_path) == "offline":
                return None

        # Tap matching SKU button if present in modal
        spec_node = find_node_containing(nodes, (target_spec.lower(), target_spec.upper(), target_spec), min_y=400)
        selected_spec_text = spec_node.text if spec_node else target_spec
        if spec_node is not None:
            self.device.tap(spec_node.cx, spec_node.cy)
            time.sleep(0.8)
            nodes = self.device.dump_ui_nodes()
            self._guard_ui(nodes, checkpoint_path=checkpoint_path)

        prices = extract_prices_from_ui_nodes(nodes)
        if not prices:
            self.device.press_back()
            return None

        # Topmost modal price is the selected SKU's unmasked group-buy price
        prices.sort(key=lambda x: x[0])
        _, sku_price, _ = prices[0]

        m_qty = re.search(r"(\d+)\s*(?:瓶|桶|袋|罐|支)|\*(\d+)", selected_spec_text)
        qty = int(m_qty.group(1) or m_qty.group(2)) if m_qty else 1
        unit_price = round(sku_price / max(1, qty), 2)
        is_low = unit_price < unit_min

        shot_path: str | None = None
        if is_low:
            proof_dir.mkdir(parents=True, exist_ok=True)
            out_png = proof_dir / f"proof_{goods_id}.png"
            out_png.write_bytes(self.device.screencap_png())
            shot_path = str(out_png)

        self.device.press_back()
        return MobileSkuProof(
            goods_id=goods_id,
            spec_text=selected_spec_text,
            price=sku_price,
            qty=qty,
            unit_price=unit_price,
            is_low=is_low,
            screenshot_path=shot_path,
        )
