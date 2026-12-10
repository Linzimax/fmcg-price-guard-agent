"""CLI entrypoint supporting offline --demo, Golden Eval benchmark, live runs, and MCP server."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from price_guard.adjudicator.eval_suite import run_golden_eval
from price_guard.config import Settings
from price_guard.workflow import run_compliance_workflow


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def run_demo(workspace: Path) -> int:
    demo_dir = _repo_root() / "examples" / "demo_data"
    settings = Settings.from_env(workspace)

    # Batch 1: Historical baseline run
    r1 = run_compliance_workflow(
        settings,
        run_id="20261201",
        scope="all",
        catalog_source=demo_dir / "core_skus_demo.json",
        offline_scan_source=demo_dir / "scan_batch_20261201.json",
        offline_proofs_source=demo_dir / "mobile_proofs_demo.json",
        use_mock_llm=True,
    )
    # Batch 2: Current inspection run with automatic cross-run Diff vs 20261201
    r2 = run_compliance_workflow(
        settings,
        run_id="20261208",
        scope="all",
        catalog_source=demo_dir / "core_skus_demo.json",
        offline_scan_source=demo_dir / "scan_batch_20261208.json",
        offline_proofs_source=demo_dir / "mobile_proofs_demo.json",
        use_mock_llm=True,
    )

    print(json.dumps({"baseline_run": r1, "current_run": r2}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="price-guard", description="FMCG E-Commerce Price Compliance Agent CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_demo = sub.add_parser("demo", help="Run full 2-batch offline demo (no browser/phone/API key needed)")
    p_demo.add_argument("--workspace", default=str(_repo_root() / ".demo_out"))

    p_eval = sub.add_parser("eval", help="Run Golden Eval benchmark (Rule-Only vs Hybrid)")
    p_eval.add_argument("--catalog", default=str(_repo_root() / "examples" / "demo_data" / "core_skus_demo.json"))
    p_eval.add_argument("--cases", default=str(_repo_root() / "examples" / "demo_data" / "golden_eval_cases.json"))

    p_run = sub.add_parser("run", help="Run live compliance workflow for a batch run_id")
    p_run.add_argument("--run", required=True, help="Batch ID (e.g. 20261215)")
    p_run.add_argument("--scope", choices=["tier1", "active", "all"], default="tier1")
    p_run.add_argument("--workspace", default=".")

    sub.add_parser("mcp", help="Start FastMCP server over stdio")

    args = parser.parse_args(argv)
    if args.cmd == "demo":
        return run_demo(Path(args.workspace))
    if args.cmd == "eval":
        res = run_golden_eval(Path(args.catalog), Path(args.cases), use_mock_llm=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "run":
        settings = Settings.from_env(args.workspace)
        res = run_compliance_workflow(settings, run_id=args.run, scope=args.scope)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if res.get("status") == "HITL_PAUSED":
            return int(res["hitl"]["exit_code"])
        return 0
    if args.cmd == "mcp":
        from price_guard.mcp_server import main as mcp_main

        mcp_main()
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
