"""Before/after table from two or more ``perf_run.py`` evidence files.

    python tools/load/perf_compare.py base-<UTC>.json cand-<UTC>.json [--output table.json]

The first file is the reference. For every headline number it prints each file's median over
its repetitions with the range, the ratio to the reference, and a verdict: ``distinct`` when
the two ranges of repetition values do not overlap, ``within noise`` when they do (then the
difference is not established by these runs), ``n<2`` when a side has a single repetition
(no spread is known, so nothing is claimed). Lower is better for latency, CPU and startup;
higher is better for rates. "Concurrent active users" is the client-derived MODEL applied to
the measured mixed sustainable rate, not a measurement.
"""

import argparse
import json
import sys
from pathlib import Path


def verdict(reference: dict, other: dict) -> str:
    if not reference.get("n") or not other.get("n"):
        return "missing"
    if reference["n"] < 2 or other["n"] < 2:
        return "n<2"
    overlap = reference["min"] <= other["max"] and other["min"] <= reference["max"]
    return "within noise" if overlap else "distinct"


def rows_of(summary: dict) -> dict[str, tuple[dict, str]]:
    """Flat ``name -> (spread, better)`` of one evidence summary."""
    rows: dict[str, tuple[dict, str]] = {}
    for name, item in summary.get("maxSustainableRps", {}).items():
        rows[f"max sustainable rps | {name}"] = (item, "higher")
        rows[f"rate staying in service (readyz) | {name}"] = (
            item.get("highestRateInService", {}), "higher",
        )  # fmt: skip
        for group, value in item.get("cpuMsPerRequestAtMax", {}).items():
            rows[f"CPU ms/request at max | {name} | {group}"] = (value, "lower")
    for name, bucket in summary.get("service", {}).items():
        for key, value in bucket.items():
            rows[f"service {key} | {name}"] = (value, "lower")
    rows["API ready seconds (warm engines)"] = (
        summary.get("apiReadySeconds", {}),
        "lower",
    )
    for key, value in summary.get("calibration", {}).items():
        rows[f"calibration {key} (machine speed, should match)"] = (value, "equal")
    return rows


def report(paths: list, output: Path | None = None) -> dict:
    files = [json.loads(Path(path).read_text(encoding="utf-8")) for path in paths]
    labels = [item["label"] for item in files]
    tables = [rows_of(item.get("summary", {})) for item in files]
    names = list(dict.fromkeys(name for table in tables for name in table))
    out = {
        "reference": labels[0], "labels": labels, "files": [str(path) for path in paths],
        "shakedown": [bool(item.get("shakedown")) for item in files], "rows": [],
        "concurrentUsers": [item.get("summary", {}).get("concurrentUsers") for item in files],
    }  # fmt: skip
    print(f"reference: {labels[0]}   compared: {', '.join(labels[1:]) or '-'}")
    if any(out["shakedown"]):
        print(
            "NOTE: at least one file is a SHAKEDOWN run; its numbers are not publishable"
        )
    for name in names:
        reference = tables[0].get(name, ({}, ""))[0]
        better = next((table[name][1] for table in tables if name in table), "")
        cells, row = [], {"name": name, "better": better, "values": []}
        for index, table in enumerate(tables):
            item = table.get(name, ({}, ""))[0]
            if not item.get("n"):
                cells.append("-")
                row["values"].append(None)
                continue
            cell = (
                f"{item['median']:g} [{item['min']:g}..{item['max']:g}] n={item['n']}"
            )
            entry = {
                key: item.get(key) for key in ("median", "min", "max", "n", "spreadPct")
            }
            if index and reference.get("median"):
                ratio = item["median"] / reference["median"]
                entry["ratio"], entry["verdict"] = (
                    round(ratio, 3),
                    verdict(reference, item),
                )
                cell += f"  x{ratio:.2f} {entry['verdict']}"
            cells.append(cell)
            row["values"].append(entry)
        out["rows"].append(row)
        print(f"{name:<62} " + " | ".join(cells))
    for label, users in zip(labels, out["concurrentUsers"], strict=True):
        if users:
            print(f"concurrent active users (MODEL) {label}: {users['concurrentActiveUsers']}"
                  f" at {users['sustainableRps']} rps ({users['mix']})")  # fmt: skip
    if output is not None:
        with open(output, "x", encoding="utf-8", newline="\n") as sink:
            json.dump(out, sink, indent=1)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("evidence", nargs="+")
    parser.add_argument(
        "--output", type=Path, help="also write the table as JSON (new file)"
    )
    args = parser.parse_args()
    report(args.evidence, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
