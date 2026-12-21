"""Structural probe for the measurement stack, honouring the pinned clock (``OT_PERF_NOW``).

Same ``probe_generation`` the product's verifier runs; the only differences are the optional
pinned clock and that the frozen acceptance corpus is redated into coverage first (the
acceptance runner's rule: whole weeks, Israel local clock). Writes the report exclusively.

    python perf_probe.py --generation /generation --engine-url http://127.0.0.1:8080 \
        --corpus /apitools/acceptance-probe-corpus.json --output /run/opentransit/probe.json
"""

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from opentransit.build.probe import probe_generation
from perf_app import pinned_now

JERUSALEM = ZoneInfo("Asia/Jerusalem")


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def redate(corpus: dict, start: datetime, until: datetime) -> dict:
    from datetime import timedelta

    cases = []
    for case in corpus["cases"]:
        case = json.loads(json.dumps(case))
        when = _instant(case.get("probeTime") or case["params"]["time"])
        if not start <= when < until:
            local = when.astimezone(JERUSALEM)
            for weeks in range(1, 120):
                shifted = datetime.combine(
                    local.date() + timedelta(weeks=weeks),
                    local.timetz().replace(tzinfo=None),
                ).replace(tzinfo=JERUSALEM)
                if shifted >= start:
                    break
            if not start <= shifted < until:
                raise ValueError(f"Case {case['id']} cannot be placed inside coverage")
            case["probeTime"] = shifted.isoformat()
        cases.append(case)
    return {**corpus, "cases": cases}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--generation", type=Path, required=True)
    parser.add_argument("--engine-url", required=True)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads(
        (args.generation / "manifest.json").read_text(encoding="utf-8")
    )
    coverage = manifest["coverage"]
    corpus = json.loads(args.corpus.read_text(encoding="utf-8"))
    cases = redate(corpus, _instant(coverage["from"]), _instant(coverage["until"]))[
        "cases"
    ]
    report = asyncio.run(
        probe_generation(
            args.generation,
            args.engine_url,
            cases,
            now=pinned_now(),
            report_path=args.output,
        )
    )
    print(report["status"], report.get("failure") or "")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
