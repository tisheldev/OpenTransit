"""One-command performance run on the production-shaped stack, written as JSON evidence.

Measurement tooling only (not acceptance evidence, not a Fargate test). One command brings
up the stack of ``perf_stack.py`` on a pinned CPU, and for each source tree and repetition
restarts the API from that source and runs the phases below with ``perf_load.py`` (in the
generator container, away from the server's CPU). With ``--src-b`` the two sources are
interleaved on the same warm engines in the same session, so slow drifts of the machine hit
both; the order alternates (A,B then B,A ...) because whichever goes first meets engines
that have not yet seen that repetition's requests, and both get the same requests and seed
within a repetition. ``perf_compare.py`` then compares them pairwise by repetition.

    # baseline alone (official: quiet machine, no other containers on the CPUs)
    uv run --project services/api --locked python tools/load/perf_run.py \
        --label base --src C:/ot/perf/base/services/api/src \
        --corpus C:/ot/perf/harness/corpus/v1 --out C:/ot/perf/harness/evidence --cpu 2
    # baseline against a candidate, interleaved, three repetitions each
    ... perf_run.py --label base --src <base>/services/api/src \
        --label-b cand --src-b <candidate>/services/api/src --reps 3 ...
    # 30-second smoke
    ... perf_run.py --label smoke --src <src> --quick --shakedown

Phases (``--phases``, comma list; default all but ``engine``)
    golden    Record ``<corpus>/golden.jsonl`` with ``golden.py`` (first repetition); diff the
              recordings of two sources with ``golden.py diff``.
    service   Closed loop, one connection, each class alone: every request once
              (``unique``: new to this API process, as real traffic mostly is; the engines
              were pre-warmed with the same requests, so this is the API's cold-cache cost,
              not a cold engine) and the same requests again (``repeat``: what the API's
              caches make of an exact repetition). Latency, the API's own ``duration_ms``
              (joined by ``X-Request-ID``) and CPU milliseconds per request per container.
    ladder    For each mix (``--mixes``): open-loop steps up to the maximum sustainable rate
              under the SLO (``--slo-quantile``, ``--slo-ms``, ``--max-error-rate``).
    classes   The same ladder for single classes (``--ladder-classes``).
    soak      Fixed rate at 50% and 80% of the first mix's maximum for ``--soak-seconds``.
    overload  150% of that maximum, then 50% again: how it fails and whether it recovers.
During every open-loop step the generator also plays the load balancer (``/readyz`` every
10 s, 2 s timeout, out of service after two failures in a row) and probes ``/healthz`` each
second.

Evidence: one new file per source, ``<out>/<label>-<UTC>.json`` (never overwritten; a
``.partial.json`` is rewritten after every phase and removed at the end). It holds what is
needed to reproduce the run (source tree hash and commit, image ids, generation, corpus
hashes and seed, pinned clock, CPU pinning, limits, harness commit, host facts, UTC times),
every phase's raw summaries, a CPU calibration before and after each repetition, and a
``summary`` with medians and the spread over repetitions. ``perf_compare.py`` tabulates
several files. Numbers from a run with ``--shakedown`` (or a failed validity check) are
labelled and must not be published.
"""

import argparse
import hashlib
import json
import re
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import perf_stack
from perf_dev import DEFAULT_NOW, ENV, docker
from perf_load import users_model

REPO = Path(__file__).resolve().parents[2]
LOAD = Path(__file__).resolve().parent
API_LINE = re.compile(
    r"request_id=([a-f0-9]{32}) route=(\S+) status=(\d{3}) duration_ms=([\d.]+)"
)
CORPUS_IN_GEN = "/work/corpus"
ALL_PHASES = ("golden", "service", "ladder", "classes", "soak", "overload")
DEFAULT_LADDER_CLASSES = "journeys,places,departures,nearby,trips,stops_bbox,stop"


def utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def say(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


# --------------------------------------------------------------------------- mixes


def load_mix(name: str, corpus: Path) -> dict:
    """``session``, a corpus mix (``typical``), a JSON path; ``@pools-repeat`` swaps the pools."""
    base, _, pools = name.partition("@")
    candidates = [Path(base), LOAD / f"mix-{base}.json", corpus / f"mix-{base}.json"]
    path = next((item for item in candidates if item.is_file()), None)
    if path is None:
        raise SystemExit(f"mix {base}: not found ({', '.join(map(str, candidates))})")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if "classes" in raw:
        classes = {key: dict(value) for key, value in raw["classes"].items()}
    else:
        classes = {
            key: {"weight": weight, "pool": raw["pools"][key]}
            for key, weight in raw["weights"].items()
        }
    for value in classes.values():
        if pools:
            value["pool"] = value["pool"].replace("pools/", f"{pools}/", 1)
        if not (corpus / value["pool"]).is_file():
            raise SystemExit(f"mix {name}: {corpus / value['pool']} is missing")
    return {
        "name": name, "file": str(path), "sha256": sha256_file(path), "classes": classes,
        "provenance": raw.get("provenance") or raw.get("rationale"),
    }  # fmt: skip


def gen_classes(classes: dict, offset: int = 0, fraction: float = 0.0) -> dict:
    return {
        name: {
            "pool": f"{CORPUS_IN_GEN}/{value['pool']}", "weight": value.get("weight", 1.0),
            "where": value.get("where"), "offset": offset, "offsetFraction": fraction,
        }
        for name, value in classes.items()
    }  # fmt: skip


def parse_bounds(text: str) -> dict:
    out = {}
    for part in text.split(","):
        pattern, _, value = part.partition("=")
        out[pattern.strip()] = float(value)
    return out


# --------------------------------------------------------------------------- phases


class Runner:
    def __init__(self, args, state: dict):
        self.args, self.state, self.stack = args, state, args.stack
        self.corpus = Path(args.corpus)

    def base_spec(self) -> dict:
        state = self.state
        return {
            "targets": {"api": state["targets"]["api"]},
            "cgroups": state["cgroups"],
            "probes": state["probes"],
            "connections": self.args.connections,
            "timeoutS": self.args.timeout,
            "workers": self.args.workers,
            "arrival": self.args.arrival,
        }

    def generate(self, spec: dict, timeout: float, join: bool = False) -> dict:
        """Run one phase in the generator; optionally join with the API's duration log."""
        spec = self.base_spec() | spec
        raw = None
        if join:
            raw = f"/work/out-{time.time_ns()}.jsonl"
            spec["raw"] = raw
        started = time.time()
        proc = perf_stack.gen_exec(
            self.stack, "run", stdin=json.dumps(spec), timeout=timeout
        )
        result = json.loads(proc.stdout)
        if join:
            result["server"] = self.join(raw, started)
        return result

    def join(self, raw: str, started: float) -> dict:
        """Server-side ``duration_ms`` per class, matched to client records by request id."""
        gen, api = self.state["names"]["gen"], self.state["names"]["api"]
        text = subprocess.run(
            ["docker", "exec", gen, "cat", raw], capture_output=True, text=True,
            encoding="utf-8", env=ENV, check=True,
        ).stdout  # fmt: skip
        docker("exec", gen, "rm", "-f", raw, check=False)
        logs = subprocess.run(
            ["docker", "logs", "--since", str(int(started) - 3), api],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=ENV,
            check=True,
        )  # fmt: skip
        server = {
            match[1]: float(match[4])
            for match in API_LINE.finditer(logs.stdout + logs.stderr)
        }
        per_class: dict[str, dict[str, list]] = {}
        for line in text.splitlines():
            row = json.loads(line)
            if not row["measured"]:
                continue
            bucket = per_class.setdefault(
                row["class"], {"server": [], "residual": [], "unmatched": 0}
            )
            duration = server.get(row["rid"]) if row["rid"] else None
            if duration is None:
                bucket["unmatched"] += 1
                continue
            bucket["server"].append(duration)
            bucket["residual"].append(row["serviceMs"] - duration)
        out = {}
        for name, bucket in sorted(per_class.items()):
            out[name] = {
                "matched": len(bucket["server"]),
                "unmatched": bucket["unmatched"],
                "serverMs": quantiles(bucket["server"]),
                "clientMinusServerMs": quantiles(bucket["residual"]),
            }
        return {
            "boundary": "API middleware start to response creation (duration_ms log line)",
            "classes": out,
        }

    def prewarm(self, classes: dict) -> float:
        """The service requests once, discarded: the engines have then seen them for all."""
        started = time.time()
        for name, value in classes.items():
            spec = {
                "mode": "closed", "label": f"prewarm/{name}", "users": 1, "passes": 1,
                "count": self.args.service_count, "classes": gen_classes({name: value}),
                "seed": self.args.seed, "probes": {},
            }  # fmt: skip
            self.generate(
                spec, timeout=self.args.service_count * self.args.timeout + 120
            )
        return round(time.time() - started, 1)

    def service(self, classes: dict) -> dict:
        """Each class alone, one connection: every request once (``unique``: new to this API
        process, as real traffic mostly is), then the same requests again (``repeat``: what
        the API's own caches make of an exact repetition)."""
        out = {}
        for name, value in classes.items():
            count = self.args.service_count
            spec = {
                "mode": "closed", "label": f"service/{name}", "users": 1, "passes": 2,
                "count": count, "classes": gen_classes({name: value}), "seed": self.args.seed,
                "probes": {},  # no health checks here: their CPU would be charged per request
            }  # fmt: skip
            result = self.generate(
                spec, timeout=count * 2 * self.args.timeout + 120, join=True
            )
            rows = []
            for item in result["passes"]:
                block = item["classes"][name]
                rows.append(
                    {
                        "pass": "unique" if item["pass"] == 1 else "repeat",
                        "requests": block["scheduled"], "statuses": block["statuses"],
                        "clientMs": block["latencyMs"], "bytesMean": block["bytes"]["mean"],
                        "cpuMsPerRequest": {
                            group: values["cpuMsPerRequest"]
                            for group, values in item.get("resources", {}).get("groups", {}).items()
                        },
                        "poolWraps": block["poolWraps"],
                    }
                )  # fmt: skip
            out[name] = {
                "passes": rows,
                "server": result["server"]["classes"].get(name),
            }
            unique, again = rows
            say(
                f"  service {name}: unique p50 {unique['clientMs'].get('p50')} ms, p95 "
                f"{unique['clientMs'].get('p95')} ms, CPU ms/request "
                f"{unique['cpuMsPerRequest']}, {unique['statuses']}; repeat p50 "
                f"{again['clientMs'].get('p50')} ms, CPU {again['cpuMsPerRequest'].get('task')}"
            )
        return out

    def slo(self) -> dict:
        args = self.args
        groups = {
            name: patterns.split("+")
            for name, _, patterns in (
                item.partition("=") for item in args.slo_groups.split(",")
            )
        }
        return {
            "groups": groups,
            "bounds": [
                {"quantile": args.slo_quantile, "ms": parse_bounds(args.slo_ms)}
            ],
            "maxErrorRate": args.max_error_rate,
            "minAchievedRatio": 0.97,
            "minSamples": args.slo_min_samples,
        }

    def ladder(
        self, label: str, classes: dict, start: float, growth: float, rep: int
    ) -> dict:
        args = self.args
        spec = {
            "mode": "ladder", "label": label, "start": start, "growth": growth,
            "resolution": args.resolution, "maxSteps": args.max_steps, "warmupS": args.warmup,
            "durationS": args.step_seconds, "seed": args.seed + rep, "slo": self.slo(),
            "classes": gen_classes(classes, args.service_count, (rep - 1) / max(args.reps, 1)),
        }  # fmt: skip
        timeout = (
            args.max_steps * (args.warmup + args.step_seconds + args.timeout + 10) + 120
        )
        result = self.generate(spec, timeout=timeout)
        ok_rates = [
            step["offeredRps"] for step in result["steps"]
            if not step["probes"].get("readyz", {}).get("wouldBeTakenOutOfService")
        ]  # fmt: skip
        out_rates = [
            step["offeredRps"] for step in result["steps"]
            if step["probes"].get("readyz", {}).get("wouldBeTakenOutOfService")
        ]  # fmt: skip
        result["loadBalancer"] = {
            "lowestRateTakenOutOfService": min(out_rates) if out_rates else None,
            "highestRateInService": max(
                (rate for rate in ok_rates if not out_rates or rate < min(out_rates)),
                default=None,
            ),
            "note": "from ladder steps (few /readyz probes each); soak and overload are longer",
        }
        say(
            f"  ladder {label}: max sustainable {result['maxSustainableRps']:.1f} rps "
            f"(first failing {result['firstFailingRps']}), {len(result['steps'])} steps, "
            f"valid={result['valid']}"
        )
        return result

    def fixed(
        self, label: str, classes: dict, rps: float, seconds: float, rep: int, **extra
    ):
        args = self.args
        spec = {
            "mode": "open", "label": label, "rps": rps, "warmupS": args.warmup,
            "durationS": seconds, "seed": args.seed + 100 + rep, "sliceS": 30,
            "sampleIntervalS": 5, "slo": self.slo(),
            "classes": gen_classes(classes, args.service_count, 0.5),
        } | extra  # fmt: skip
        result = self.generate(
            spec, timeout=seconds + args.warmup + args.timeout + 180, join=True
        )
        overall = result["overall"]
        say(
            f"  {label} at {rps:.1f} rps: p50 {overall['latencyMs'].get('p50')} p99 "
            f"{overall['latencyMs'].get('p99')} ms, statuses {overall['statuses']}, readyz "
            f"failures {result['probes'].get('readyz', {}).get('failures')}, healthz max "
            f"{result['probes'].get('healthz', {}).get('ms', {}).get('max')} ms"
        )
        return result

    def golden(self, label: str, out: Path, stamp: str) -> dict:
        requests = self.corpus / "golden.jsonl"
        output = out / f"{label}-golden-{stamp}.jsonl"
        started = time.time()
        proc = subprocess.run(
            [sys.executable, str(LOAD / "golden.py"), "record", "--base-url",
             self.state["hostUrls"]["api"], "--requests", str(requests), "--output", str(output)],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )  # fmt: skip
        result = {
            "requests": str(requests), "requestsSha256": sha256_file(requests),
            "recording": str(output), "seconds": round(time.time() - started, 1),
            "returnCode": proc.returncode, "stdout": proc.stdout.strip()[-600:],
            "stderr": proc.stderr.strip()[-600:],
        }  # fmt: skip
        if output.is_file():
            result["recordingSha256"] = sha256_file(output)
        say(f"  golden: {result['stdout'] or result['stderr']}")
        return result


def quantiles(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    values = sorted(values)
    n = len(values)

    def rank(q):
        return round(values[min(n - 1, max(0, -(-int(q * n * 1000) // 1000) - 1))], 3)

    return {"n": n, "p50": rank(0.5), "p90": rank(0.9), "p95": rank(0.95), "p99": rank(0.99),
            "max": round(values[-1], 3), "mean": round(sum(values) / n, 3)}  # fmt: skip


def spread(values: list[float]) -> dict:
    aligned = [round(value, 3) if value is not None else None for value in values]
    values = [value for value in values if value is not None]
    if not values:
        return {"n": 0, "byRepetition": aligned}
    median = statistics.median(values)
    return {
        "n": len(values), "byRepetition": aligned,
        "median": round(median, 3), "min": round(min(values), 3), "max": round(max(values), 3),
        "spreadPct": round((max(values) - min(values)) / median * 100, 1) if median else None,
    }  # fmt: skip


def summarize(evidence: dict) -> dict:
    """Medians and spread over the repetitions; the headline numbers."""
    reps = evidence["reps"]
    out: dict = {"repetitions": len(reps)}
    ladders: dict[str, list] = {}
    for rep in reps:
        for name, result in rep["phases"].get("ladder", {}).items():
            ladders.setdefault(f"mix:{name}", []).append(result)
        for name, result in rep["phases"].get("classes", {}).items():
            ladders.setdefault(f"class:{name}", []).append(result)
    out["maxSustainableRps"] = {}
    for name, results in ladders.items():
        # A ladder whose bracket is not established (the generator could not drive the first
        # failing step, or the step limit or ceiling ended it) gives a bound, not a value:
        # it is left out of the statistics and counted.
        usable = [result["valid"] and result["bracketResolved"] for result in results]
        item = spread(
            [
                result["maxSustainableRps"] if ok else None
                for result, ok in zip(results, usable)
            ]
        )
        item["excludedRepetitions"] = [
            {
                "rep": index + 1, "maxSustainableRps": result["maxSustainableRps"],
                "valid": result["valid"], "bracketResolved": result["bracketResolved"],
            }
            for index, (result, ok) in enumerate(zip(results, usable)) if not ok
        ]  # fmt: skip
        item["highestRateInService"] = spread(
            [result["loadBalancer"]["highestRateInService"] for result in results]
        )
        cpu: dict[str, list] = {}
        for result in results:
            groups = ((result.get("atMax") or {}).get("resources") or {}).get(
                "groups", {}
            )
            for group, values in groups.items():
                cpu.setdefault(group, []).append(values["cpuMsPerRequest"])
        item["cpuMsPerRequestAtMax"] = {
            group: spread(values) for group, values in cpu.items()
        }
        # What else ran on the measurement CPUs, worst step of any repetition (share of a CPU).
        item["otherLoadOnMeasurementCpusMax"] = max(
            (
                (step.get("resources") or {})
                .get("measurementCpus", {})
                .get("unattributedShare")
                or 0
                for result in results
                for step in result["steps"]
            ),
            default=None,
        )
        item["disturbed"] = (item["otherLoadOnMeasurementCpusMax"] or 0) > 0.05
        out["maxSustainableRps"][name] = item
    primary = next(
        (name for name in out["maxSustainableRps"] if name.startswith("mix:")), None
    )
    if primary:
        median = out["maxSustainableRps"][primary].get("median")
        if median:
            out["concurrentUsers"] = {"mix": primary} | users_model(median)
    service: dict[str, dict[str, list]] = {}
    for rep in reps:
        for name, result in rep["phases"].get("service", {}).items():
            bucket = service.setdefault(name, {})
            unique, again = result["passes"][0], result["passes"][1]
            for label, row in (("unique", unique), ("repeat", again)):
                for q in ("p50", "p95"):
                    bucket.setdefault(f"{label} {q} ms", []).append(
                        row["clientMs"].get(q)
                    )
                for group, value in row["cpuMsPerRequest"].items():
                    bucket.setdefault(f"{label} CPU ms/request {group}", []).append(
                        value
                    )
    out["service"] = {
        name: {key: spread(values) for key, values in bucket.items()}
        for name, bucket in service.items()
    }
    out["fixedRate"] = {}
    for rep in reps:
        for kind in ("soak", "overload"):
            for name, result in rep["phases"].get(kind, {}).items():
                out["fixedRate"][f"rep{rep['rep']} {kind} {name}"] = fixed_summary(
                    result
                )
    out["apiReadySeconds"] = spread([rep["restart"].get("apiReadyS") for rep in reps])
    out["calibration"] = {
        "pythonLoopMsMin": spread(
            [c["pythonLoopMs"]["min"] for rep in reps for c in rep["calibration"]]
        ),
        "sha256Of64MiBMsMin": spread(
            [c["sha256Of64MiBMs"]["min"] for rep in reps for c in rep["calibration"]]
        ),
    }
    invalid = [
        f"rep {rep['rep']} {kind} {name}"
        for rep in reps
        for kind in ("ladder", "classes")
        for name, result in rep["phases"].get(kind, {}).items()
        if not result["valid"]
    ]
    out["invalidPhases"] = invalid
    out["stability"] = (
        "A number's run-to-run noise is its spreadPct over the repetitions of this session; "
        "treat a before/after difference as real only when the two ranges do not overlap "
        "(perf_compare.py marks it). Ladder maxima are also quantised by --resolution."
    )
    return out


def fixed_summary(result: dict) -> dict:
    """The headline facts of one fixed-rate run (soak, overload, recovery)."""
    overall, probes = result["overall"], result.get("probes", {})
    groups = (result.get("resources") or {}).get("groups", {})
    slices = result.get("slices") or []
    fields = (
        ("start", "memStartBytes"), ("end", "memEndBytes"), ("phasePeak", "memPhasePeakBytes"),
        ("anonStart", "anonStartBytes"), ("anonEnd", "anonEndBytes"),
    )  # fmt: skip
    readyz = probes.get("readyz", {})
    return {
        "offeredRps": result["offeredRps"],
        "achievedRps": overall["achievedRps"],
        "statuses": overall["statuses"],
        "errorRate": overall["errorRate"],
        "latencyMs": {
            k: overall["latencyMs"].get(k) for k in ("p50", "p95", "p99", "max")
        },
        "readyz": {
            "count": readyz.get("count"),
            "failures": readyz.get("failures"),
            "maxConsecutiveFailures": readyz.get("maxConsecutiveFailures"),
            "wouldBeTakenOutOfService": readyz.get("wouldBeTakenOutOfService"),
            "maxMs": readyz.get("ms", {}).get("max"),
        },
        "healthzMaxMs": probes.get("healthz", {}).get("ms", {}).get("max"),
        "cpuShare": {name: values.get("cpuShare") for name, values in groups.items()},
        "throttledMs": {
            name: values.get("throttledMs") for name, values in groups.items()
        },
        "memoryMiB": {
            name: {
                key: round(values[field] / 2**20, 1)
                if values.get(field) is not None
                else None
                for key, field in fields
            }
            for name, values in groups.items()
        },
        "p95BySlice": [row.get("p95") for row in slices],
        "errorsBySlice": [row.get("errors") for row in slices],
        "generatorValid": result["generator"]["valid"],
    }


def harness_info() -> dict:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(REPO), *args], capture_output=True, text=True, check=False
        ).stdout.strip()

    return {
        "commit": git("rev-parse", "HEAD"),
        "dirty": bool(git("status", "--porcelain", "--", "tools/load")),
        "files": {
            path.name: sha256_file(path) for path in sorted(LOAD.glob("perf_*.py"))
        } | {"golden.py": sha256_file(LOAD / "golden.py")},
    }  # fmt: skip


def corpus_info(corpus: Path, mixes: list[dict]) -> dict:
    manifest = corpus / "manifest.json"
    data = (
        json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    )
    pools = sorted(
        {value["pool"] for mix in mixes for value in mix["classes"].values()}
    )
    return {
        "dir": str(corpus),
        "manifestSha256": sha256_file(manifest) if manifest.is_file() else None,
        "seed": data.get("seed"), "poolScale": data.get("poolScale"),
        "generation": data.get("generation"),
        "pools": {pool: sha256_file(corpus / pool) for pool in pools},
        "mixes": [{key: mix[key] for key in ("name", "file", "sha256", "provenance")}
                  for mix in mixes],
    }  # fmt: skip


def api_status(url: str) -> dict:
    try:
        with urllib.request.urlopen(f"{url}/v1/status", timeout=10) as response:
            body = json.loads(response.read())
        meta = body.get("meta", {})
        return {key: meta.get(key) for key in ("generationId", "generatedAt", "freshness",
                                               "dataBuiltAt", "coverage")}  # fmt: skip
    except (OSError, ValueError) as exc:
        return {"error": str(exc)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True)
    parser.add_argument("--src", required=True, help="services/api/src of source A")
    parser.add_argument("--label-b")
    parser.add_argument("--src-b", help="source B, interleaved with A")
    parser.add_argument("--corpus", default="C:/ot/perf/harness/corpus/v1")
    parser.add_argument("--out", default="C:/ot/perf/harness/evidence")
    parser.add_argument("--stack", default="h1")
    parser.add_argument(
        "--cpu", default="2", help="measurement cpuset: 2 (1 vCPU) or 2,3"
    )
    parser.add_argument("--gen-cpus")
    parser.add_argument("--cpu-quota", type=float, help="task-wide quota, e.g. 0.5")
    parser.add_argument("--port-base", type=int, default=8700)
    parser.add_argument("--image", default="ot-perf-api:base")
    parser.add_argument("--now", default=DEFAULT_NOW)
    parser.add_argument("--rate-limit", default="0", choices=["0", "1"])
    parser.add_argument("--motis-memory", default="1280m")
    parser.add_argument("--photon-memory", default="768m")
    parser.add_argument("--photon-heap", default="512m")
    parser.add_argument("--api-memory", default="512m")
    parser.add_argument(
        "--env", action="append", help="extra KEY=VALUE for the API (both sources)"
    )
    parser.add_argument(
        "--reuse-stack", action="store_true", help="use a running stack"
    )
    parser.add_argument("--keep-stack", action="store_true")
    parser.add_argument("--allow-shared-cpu", action="store_true")
    parser.add_argument(
        "--shakedown", action="store_true", help="label: not publishable"
    )
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--phases", default=",".join(ALL_PHASES))
    parser.add_argument("--mixes", default="session,session@pools-repeat")
    parser.add_argument("--ladder-classes", default=DEFAULT_LADDER_CLASSES)
    parser.add_argument("--once-reps", type=int, default=1,
                        help="repetitions that also run classes, soak and overload")  # fmt: skip
    parser.add_argument("--service-count", type=int, default=150)
    parser.add_argument("--step-seconds", type=float, default=30)
    parser.add_argument("--warmup", type=float, default=5)
    parser.add_argument("--soak-seconds", type=float, default=180)
    parser.add_argument("--overload-seconds", type=float, default=60)
    parser.add_argument("--start-rps", type=float, default=8)
    parser.add_argument("--resolution", type=float, default=0.1)
    parser.add_argument("--max-steps", type=int, default=14)
    parser.add_argument(
        "--slo-quantile", default="p95", choices=["p50", "p90", "p95", "p99"]
    )
    parser.add_argument("--slo-groups", default="engine=journeys*+nearby+departures,light=*",
                        help="group=class pattern+pattern,...; a class joins its first match")  # fmt: skip
    parser.add_argument("--slo-ms", default="engine=400,light=100",
                        help="group pattern = client milliseconds bound, first match wins")  # fmt: skip
    parser.add_argument("--slo-min-samples", type=int, default=20)
    parser.add_argument("--max-error-rate", type=float, default=0.005)
    parser.add_argument("--connections", type=int, default=256)
    parser.add_argument("--timeout", type=float, default=5)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--arrival", default="poisson", choices=["poisson", "fixed"])
    parser.add_argument("--seed", type=int, default=20261221)
    parser.add_argument("--startup-sequence", action="store_true",
                        help="re-run the verifier before each API start of repetition 1")  # fmt: skip
    parser.add_argument(
        "--quick", action="store_true", help="a short smoke of every phase"
    )
    args = parser.parse_args()
    if args.quick:
        args.reps, args.service_count, args.step_seconds = 1, 20, 10
        args.soak_seconds, args.overload_seconds, args.max_steps = 30, 20, 8
        args.mixes, args.ladder_classes = args.mixes.split(",")[0], "journeys,stop"
    if bool(args.src_b) != bool(args.label_b):
        raise SystemExit("--src-b and --label-b go together")
    phases = [item for item in args.phases.split(",") if item]
    unknown = set(phases) - set(ALL_PHASES)
    if unknown:
        raise SystemExit(f"unknown phases {sorted(unknown)}")
    corpus, out = Path(args.corpus), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    mixes = [load_mix(name, corpus) for name in args.mixes.split(",") if name]
    single = {}
    all_classes = json.loads((corpus / "mix-typical.json").read_text(encoding="utf-8"))[
        "pools"
    ]
    for name in all_classes:
        single[name] = {"pool": all_classes[name], "weight": 1.0}
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    sides = [{"label": args.label, "src": args.src}]
    if args.src_b:
        sides.append({"label": args.label_b, "src": args.src_b})
    for side in sides:
        side["path"] = out / f"{side['label']}-{stamp}.json"
        side["partial"] = out / f"{side['label']}-{stamp}.partial.json"
        if side["path"].exists():
            raise SystemExit(f"{side['path']} exists; evidence is never overwritten")

    if args.reuse_stack and perf_stack.state_path(args.stack).is_file():
        state = perf_stack.load_state(args.stack)
        perf_stack.push_tools(args.stack)
    else:
        cpus = perf_stack.parse_cpus(args.cpu)
        cfg = {
            "stack": args.stack, "src": args.src, "cpuset": args.cpu,
            "gen_cpuset": args.gen_cpus or f"{max(cpus) + 1}-{max(cpus) + 2}",
            "cpu_quota": args.cpu_quota, "port_base": args.port_base,
            "generation_volume": "ot-perf-dev-generation", "base_image": args.image,
            "now": args.now, "rate_limit": args.rate_limit, "motis_memory": args.motis_memory,
            "photon_memory": args.photon_memory, "photon_heap": args.photon_heap,
            "api_memory": args.api_memory, "env": args.env, "command": None,
            "allow_shared_cpu": args.allow_shared_cpu,
        }  # fmt: skip
        say(f"bringing up stack {args.stack} on CPU {args.cpu}")
        state = perf_stack.stack_up(cfg)
    gen = state["names"]["gen"]
    docker("exec", gen, "rm", "-rf", CORPUS_IN_GEN, check=False)
    docker("cp", str(corpus), f"{gen}:{CORPUS_IN_GEN}")
    selftest = json.loads(
        perf_stack.gen_exec(
            args.stack, "selftest", "--rate", "3000", "--duration", "5", check=False
        ).stdout
        or "{}"
    )
    say(
        f"generator self-test at 3000 rps: valid={selftest.get('generator', {}).get('valid')}"
    )

    for side in sides:
        side["evidence"] = {
            "schemaVersion": 1, "kind": "ot-perf-evidence", "label": side["label"],
            "shakedown": bool(args.shakedown or args.quick or args.allow_shared_cpu),
            "startedUtc": utc(), "harness": harness_info(),
            "parameters": {key: str(value) if isinstance(value, Path) else value
                           for key, value in vars(args).items()},
            "slo": None, "stackAtStart": state, "corpus": corpus_info(corpus, mixes),
            "generatorSelfTest": selftest, "interleavedWith": [s["label"] for s in sides],
            "session": stamp,
            "reps": [],
        }  # fmt: skip

    if "service" in phases:
        say("pre-warm: the service requests once through the running API (discarded)")
        seconds = Runner(args, state).prewarm(single)
        for side in sides:
            side["evidence"]["prewarmSeconds"] = seconds

    for rep in range(1, args.reps + 1):
        # A,B then B,A then A,B ...: whichever source goes first meets colder engines, so
        # the order alternates; requests and seed are the same for both within a repetition.
        for side in sides if rep % 2 else sides[::-1]:
            say(f"=== {side['label']} repetition {rep}/{args.reps}")
            state = perf_stack.api_swap(
                args.stack, side["src"], verify=args.startup_sequence and rep == 1
            )
            runner = Runner(args, state)
            evidence = side["evidence"]
            evidence["slo"] = runner.slo()
            record = {
                "rep": rep, "startedUtc": utc(), "source": state["source"],
                "restart": state["restart"], "importCost": state["importCost"],
                "apiStatus": api_status(state["hostUrls"]["api"]),
                "neighbours": perf_stack.check_cpus(
                    args.stack, perf_stack.parse_cpus(state["config"]["cpuset"]),
                    perf_stack.parse_cpus(state["config"]["gen_cpuset"]), True,
                ),
                "calibration": [perf_stack.calibrate(state["config"]["cpuset"], args.image)],
                "phases": {},
            }  # fmt: skip
            evidence["reps"].append(record)
            done = record["phases"]

            def checkpoint(side=side, evidence=evidence):
                evidence["summary"] = summarize(evidence)
                side["partial"].write_text(json.dumps(evidence), encoding="utf-8")

            if "golden" in phases and rep == 1:
                done["golden"] = runner.golden(side["label"], out, stamp)
                checkpoint()
            if "service" in phases:
                done["service"] = runner.service(single)
                checkpoint()
            if "ladder" in phases:
                done["ladder"] = {}
                for mix in mixes:
                    done["ladder"][mix["name"]] = runner.ladder(
                        f"mix/{mix['name']}", mix["classes"], args.start_rps, 1.5, rep
                    )
                    checkpoint()
            once = rep <= args.once_reps
            if "classes" in phases and once:
                done["classes"] = {}
                for name in [item for item in args.ladder_classes.split(",") if item]:
                    start = 2 if name.startswith("journeys") else 10
                    done["classes"][name] = runner.ladder(
                        f"class/{name}", {name: single[name]}, start, 2.0, rep
                    )
                    checkpoint()
            primary = done.get("ladder", {}).get(mixes[0]["name"]) if mixes else None
            peak = primary["maxSustainableRps"] if primary else 0
            if peak > 0 and once:
                done["fixedRateBasis"] = {
                    "mix": mixes[0]["name"], "maxSustainableRps": peak,
                    "ladderUsable": primary["valid"] and primary["bracketResolved"],
                }  # fmt: skip
                classes = mixes[0]["classes"]
                if "soak" in phases:
                    done["soak"] = {
                        f"{share}%": runner.fixed(
                            f"soak/{share}%",
                            classes,
                            peak * share / 100,
                            args.soak_seconds,
                            rep,
                        )
                        for share in (50, 80)
                    }
                    checkpoint()
                if "overload" in phases:
                    done["overload"] = {
                        "150%": runner.fixed(
                            "overload/150%", classes, peak * 1.5, args.overload_seconds, rep,
                            sliceS=10,
                        ),
                        "recovery50%": runner.fixed(
                            "overload/recovery", classes, peak * 0.5, 30, rep, warmupS=0, sliceS=5
                        ),
                    }  # fmt: skip
                    checkpoint()
            record["calibration"].append(
                perf_stack.calibrate(state["config"]["cpuset"], args.image)
            )
            record["finishedUtc"] = utc()
            checkpoint()

    for side in sides:
        evidence = side["evidence"]
        evidence["finishedUtc"] = utc()
        evidence["summary"] = summarize(evidence)
        with open(side["path"], "x", encoding="utf-8", newline="\n") as sink:
            json.dump(evidence, sink, indent=1, ensure_ascii=False)
        side["partial"].unlink(missing_ok=True)
        say(f"evidence: {side['path']}")
        print(json.dumps(evidence["summary"].get("maxSustainableRps"), indent=1))
        if evidence["summary"].get("concurrentUsers"):
            print(json.dumps(evidence["summary"]["concurrentUsers"], indent=1))
    if not args.keep_stack:
        perf_stack.stack_down(args.stack, volumes=False, images=False)
    if len(sides) > 1:
        import perf_compare

        perf_compare.report([side["path"] for side in sides])
    return 0


if __name__ == "__main__":
    sys.exit(main())
