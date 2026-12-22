"""Before/after table from two or more ``perf_run.py`` evidence files.

    python tools/load/perf_compare.py base-<UTC>.json cand-<UTC>.json [--output table.json]

The first file is the reference. For every headline number it prints each file's median over
its repetitions with the range, the ratio to the reference, and a verdict.

Files written by one interleaved ``perf_run.py`` session (same ``session`` stamp) are
compared **pairwise**: repetition k of the candidate against repetition k of the reference
(same requests, same seed, minutes apart). The verdict is ``distinct`` when there are at
least three pairs, every pair moves the same way, and the smallest move exceeds ``--noise``
(default 3%); the chance of all n pairs agreeing by luck is ``2^(1-n)`` (25% for 3 pairs, 6%
for 5) and is printed, so three repetitions suggest and five establish. Otherwise ``within
noise``. Files from separate sessions are compared by ranges: ``distinct`` needs at least
four repetitions a side and ranges that do not overlap (chance 3% for 4, under 1% for 5);
fewer repetitions give ``too few``. With dozens of rows a few chance hits are expected:
read rows together (a CPU-per-request drop should come with a rate gain), never one alone.

Repetitions whose ladder did not establish its bracket are left out of the statistics and
shown as ``+k excl``. Lower is better for latency, CPU and startup; higher for rates.
"Concurrent active users" is the client-derived MODEL applied to the measured mixed
sustainable rate, not a measurement.
"""

import argparse
import json
import statistics
import sys
from pathlib import Path


def verdict(
    reference: dict, other: dict, paired: bool, noise: float
) -> tuple[str, dict]:
    """The verdict text and its supporting numbers."""
    if not reference.get("n") or not other.get("n"):
        return "missing", {}
    if paired:
        pairs = [
            (a, b)
            for a, b in zip(reference["byRepetition"], other["byRepetition"])
            if a and b
        ]
        ratios = [round(b / a, 4) for a, b in pairs]
        detail = {"pairedRatios": ratios}
        if len(ratios) < 3:
            return f"too few pairs ({len(ratios)})", detail
        chance = 2.0 ** (1 - len(ratios))
        detail["chanceOfAgreementByLuck"] = chance
        if all(r > 1 + noise for r in ratios) or all(r < 1 - noise for r in ratios):
            return f"distinct ({len(ratios)} pairs agree, luck {chance:.0%})", detail
        return "within noise", detail
    if min(reference["n"], other["n"]) < 4:
        return "too few (unpaired, n<4)", {}
    overlap = reference["min"] <= other["max"] and other["min"] <= reference["max"]
    return ("within noise" if overlap else "distinct (ranges apart)"), {}


def single(value) -> dict:
    """One value as a spread of one (not a repetition statistic)."""
    if value is None:
        return {}
    return {
        "n": 1,
        "median": value,
        "min": value,
        "max": value,
        "byRepetition": [value],
    }


def rows_of(summary: dict) -> dict[str, tuple[dict, str]]:
    """Flat ``name -> (spread, better)`` of one evidence summary."""
    rows: dict[str, tuple[dict, str]] = {}
    for name, item in summary.get("maxSustainableRps", {}).items():
        rows[f"max sustainable rps | {name}"] = (item, "higher")
        rows[f"rate staying in service (readyz) | {name}"] = (
            item.get("highestRateInService", {}),
            "higher",
        )
        for group, value in item.get("cpuMsPerRequestAtMax", {}).items():
            rows[f"CPU ms/request at max | {name} | {group}"] = (value, "lower")
    for name, bucket in summary.get("service", {}).items():
        for key, value in bucket.items():
            better = "higher" if "share" in key else "lower"
            rows[f"service {name} | {key}"] = (value, better)
    for role, item in summary.get("memoryHighWater", {}).items():
        for key in ("anonPeakMiB", "usagePeakMiB"):
            rows[f"memory high-water {role} | {key} (limit {item.get('limitMiB')})"] = (
                single(item.get(key)),
                "lower",
            )
    for name, item in summary.get("fixedRate", {}).items():
        api = (item.get("memory") or {}).get("api") or {}
        for key in ("anonMaxMiB", "anonSlopeLastThirdMiBPerHour"):
            if api.get(key) is not None:
                rows[f"memory API {key} | {name}"] = (single(api[key]), "lower")
    if summary.get("oomKills") is not None:
        rows["OOM kills (any container)"] = (single(summary["oomKills"]), "lower")
    rows["recovery after overload, seconds"] = (
        summary.get("recoveryAfterOverload", {}).get("seconds", {}),
        "lower",
    )
    rows["API ready seconds (warm engines)"] = (
        summary.get("apiReadySeconds", {}),
        "lower",
    )
    for key, value in summary.get("calibration", {}).items():
        rows[f"calibration {key} (machine speed, should match)"] = (value, "equal")
    return rows


def report(paths: list, output: Path | None = None, noise: float = 0.03) -> dict:
    files = [json.loads(Path(path).read_text(encoding="utf-8")) for path in paths]
    labels = [item["label"] for item in files]
    tables = [rows_of(item.get("summary", {})) for item in files]
    names = list(dict.fromkeys(name for table in tables for name in table))
    sessions = [item.get("session") for item in files]
    out = {
        "reference": labels[0],
        "labels": labels,
        "files": [str(path) for path in paths],
        "shakedown": [bool(item.get("shakedown")) for item in files],
        "pairedWithReference": [s is not None and s == sessions[0] for s in sessions],
        "noise": noise,
        "rows": [],
        "concurrentUsers": [
            item.get("summary", {}).get("concurrentUsers") for item in files
        ],
    }
    print(f"reference: {labels[0]}   compared: {', '.join(labels[1:]) or '-'}")
    for label, paired in zip(labels[1:], out["pairedWithReference"][1:]):
        how = (
            "pairwise by repetition (one interleaved session)"
            if paired
            else "by ranges"
        )
        print(f"{label}: compared {how}")
    out["images"] = []
    for label, item in zip(labels, files, strict=True):
        image = item.get("image") or {}
        facts = {
            "label": label, "image": image.get("image"), "imageId": image.get("imageId"),
            "ownTree": bool(image.get("tree")), "git": image.get("git"),
            "envOfInterest": image.get("envOfInterest"), "packages": image.get("packages"),
        }  # fmt: skip
        out["images"].append(facts)
        print(
            f"{label}: image {facts['image']} "
            f"({'built from its own tree' if facts['ownTree'] else 'shared image, source replaced'})"
            f", env {facts['envOfInterest']}, packages {facts['packages']}"
        )
    if (
        len({json.dumps(f["packages"], sort_keys=True) for f in out["images"]}) > 1
        or len({json.dumps(f["envOfInterest"], sort_keys=True) for f in out["images"]})
        > 1
    ):
        print("NOTE: the sources differ in packages or image environment (see above)")
    if len(files) > 1 and not all(f["ownTree"] for f in out["images"]):
        print(
            "NOTE: at least one source ran on a shared image with only its Python source "
            "replaced: its dependencies and image environment are not its own"
        )
    repeated = sorted(
        {
            f"{item['label']} {name}"
            + (
                f" ({row['replayedShareMax']:.0%})"
                if row.get("replayedShareMax") is not None
                else ""
            )
            for item in files
            for name, row in item.get("summary", {})
            .get("maxSustainableRps", {})
            .items()
            if row.get("requestsRepeated")
        }
        | {
            f"{item['label']} {name} ({row['replayedShare']:.0%})"
            for item in files
            for name, row in item.get("summary", {}).get("fixedRate", {}).items()
            if (row.get("replayedShare") or 0) > 0.01
        }
    )
    if repeated:
        print(
            "NOTE: in these runs part of the requests had already been sent to the same API "
            "process (cheaper than real traffic on a server that caches answers: an upper "
            "bound; a larger corpus removes it): " + ", ".join(repeated)
        )
    out["laddersWithRepeatedRequests"] = repeated
    excluded = sorted(
        f"{item['label']} {name} repetition {entry.get('rep')}"
        for item in files
        for name, row in item.get("summary", {}).get("maxSustainableRps", {}).items()
        for entry in row.get("excludedRepetitions") or []
    )
    if excluded:
        print(
            "NOTE: ladder repetitions left out of 'max sustainable rps' (run not valid, or "
            "the bracket was not resolved within --max-steps): " + ", ".join(excluded)
        )
    out["laddersExcluded"] = excluded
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
            excluded = len(item.get("excludedRepetitions", []))
            if excluded:
                cell += f" +{excluded} excl"
            entry = {
                key: item.get(key) for key in ("median", "min", "max", "n", "spreadPct")
            }
            entry["excluded"] = excluded
            if index and reference.get("median"):
                if better == "equal":
                    text, detail = "", {}
                else:
                    text, detail = verdict(
                        reference, item, out["pairedWithReference"][index], noise
                    )
                ratios = detail.get("pairedRatios")
                ratio = (
                    statistics.median(ratios)
                    if ratios
                    else item["median"] / reference["median"]
                )
                entry |= {"ratio": round(ratio, 3), "verdict": text} | detail
                cell += f"  x{ratio:.2f} {text}"
            cells.append(cell)
            row["values"].append(entry)
        out["rows"].append(row)
        print(f"{name:<62} " + " | ".join(cells))
    for label, users in zip(labels, out["concurrentUsers"], strict=True):
        if users:
            print(
                f"concurrent active users (MODEL) {label}: {users['concurrentActiveUsers']}"
                f" at {users['sustainableRps']} rps ({users['mix']})"
            )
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
    parser.add_argument(
        "--noise", type=float, default=0.03, help="smallest move that counts"
    )
    args = parser.parse_args()
    report(args.evidence, args.output, args.noise)
    return 0


if __name__ == "__main__":
    sys.exit(main())
