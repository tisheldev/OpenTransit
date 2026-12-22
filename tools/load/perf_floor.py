"""Engine floor: what the engines alone cost for the calls the API makes, and the ratio.

Measurement tooling only. For a journey, a departure board or a place search the API is a
thin layer over MOTIS and Photon; the time and CPU the engines need for the exact calls the
API sends is the floor no API change can go below, and ``full stack / engines alone`` is
the API's overhead. This tool measures both on the stack of ``perf_stack.py`` (same pinned
CPU, same limits):

1. capture: the API is restarted with its engine URLs pointing at two recording proxies
   (``engine_proxy.py``, in the generator container), a driver sends pool requests one at a
   time and notes which engine calls each one caused (the proxies' call logs before and
   after), and writes per class a pool of *engine groups*: the exact bytes of those calls;
2. the API is restarted without the proxies (the measured path has no proxy in it);
3. closed loop, one connection: the engine groups straight to the engines, then the same
   API requests through the API; latency, CPU milliseconds per request per container;
4. with ``--ladder``: the open-loop maximum sustainable rate of each, same SLO;
5. with ``--mix session``: the same for the session mix. The engines-alone ladder replays
   the engine groups of every class in the mix's proportions (classes and requests that
   reach no engine drop out); ``sessionMix.ceilingSessionRps`` is that rate divided by the
   share of session requests that reach an engine: the session rate the engines alone can
   carry on this task shape, whatever the API costs.

    uv run --project services/api --locked python tools/load/perf_floor.py run \
        --stack h1 --src C:/ot/perf/base/services/api/src \
        --corpus C:/ot/perf/harness/corpus/v2 --out C:/ot/perf/harness/evidence \
        [--classes journeys,departures,nearby,trips,places] [--count 150] [--ladder] \
        [--mix session] [--mix-only]
    python tools/load/perf_floor.py compare floor-a.json floor-b.json

The stack must be up (``perf_stack.py up`` or ``perf_run.py --keep-stack``). ``run`` writes
one new ``floor-<label>-<UTC>.json`` (never overwritten). ``compare`` checks that two
captures (baseline and candidate source) sent the engines the same calls for every request:
engine, method, target and body hash, in any order within one request (the API issues some
concurrently).

Limits, stated in the evidence: all engine calls of one API request are replayed at once
(the capture has no timing of them), so engine-alone latency is a lower bound for a request
whose calls the API makes one after another; a request that caused no engine call (served
from the API's own data or cache) has no floor and is counted in ``withoutEngineCalls``;
warm numbers only, the capture itself warms the engines for these requests.
"""

import argparse
import base64
import http.client
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlencode

FLOOR = "/work/floor"
PROXIES = {"motis": (18080, 8080), "photon": (12322, 2322)}
DEFAULT_CLASSES = "journeys,departures,nearby,trips,places"


# ------------------------------------------------------------------ inside the generator


class Tail:
    """Counts the complete lines appended to a proxy call log."""

    def __init__(self, path: str):
        self.path, self.offset, self.rows = path, 0, []

    def read(self) -> int:
        try:
            with open(self.path, "rb") as source:
                source.seek(self.offset)
                data = source.read()
        except FileNotFoundError:
            return len(self.rows)
        end = data.rfind(b"\n") + 1
        self.offset += end
        self.rows.extend(
            json.loads(line) for line in data[:end].splitlines() if line.strip()
        )
        return len(self.rows)


def drive(args) -> int:
    """Send pool requests one at a time through the API; attribute engine calls to each."""
    items = []
    for line in Path(args.pool).read_text(encoding="utf-8").splitlines():
        if line.strip():
            items.append(json.loads(line))
    where = json.loads(args.where) if args.where else {}
    items = [
        item for item in items
        if all((item.get("json") or {}).get(key) in allowed for key, allowed in where.items())
    ]  # fmt: skip
    items = [
        items[(args.offset + n) % len(items)]
        for n in range(min(args.count, len(items)))
    ]
    tails = {name: Tail(f"{FLOOR}/{name}.jsonl") for name in PROXIES}
    host, port = args.api.split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=30)
    out_items, groups, without, statuses = [], [], 0, {}
    for item in items:
        before = {name: tail.read() for name, tail in tails.items()}
        path = item["path"]
        if item.get("query"):
            path += ("&" if "?" in path else "?") + urlencode(item["query"], doseq=True)
        if not path.isascii():
            path = quote(path, safe="/?&=%:,;+@!$'()*~")
        body = None
        headers = {"Accept": "application/json", "Accept-Encoding": "gzip"}
        headers.update(item.get("headers", {}))
        if "json" in item:
            body = json.dumps(item["json"], ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif "body" in item:
            body = item["body"].encode("utf-8")
        started = time.perf_counter()
        connection.request(item.get("method", "GET"), path, body=body, headers=headers)
        response = connection.getresponse()
        response.read()
        elapsed = (time.perf_counter() - started) * 1000
        statuses[response.status] = statuses.get(response.status, 0) + 1
        # A call the API abandoned may still be logged a moment later: wait until quiet.
        counts = {name: tail.read() for name, tail in tails.items()}
        for _ in range(100):
            time.sleep(0.004)
            again = {name: tail.read() for name, tail in tails.items()}
            if again == counts:
                break
            counts = again
        calls, stage = [], []
        for name, tail in tails.items():
            for row in tail.rows[before[name] : counts[name]]:
                stored = json.loads(
                    Path(f"{FLOOR}/{name}-bodies/{row['i']}.req.json").read_text(
                        encoding="utf-8"
                    )
                )
                wire = base64.b64decode(stored["head"]) + base64.b64decode(
                    stored["body"]
                )
                stage.append(
                    {"target": name, "wire": base64.b64encode(wire).decode("ascii")}
                )
                calls.append(
                    {
                        "engine": name, "method": row["method"], "target": row["target"],
                        "reqSha256": row["reqSha256"], "reqBytes": row["reqBytes"],
                        "status": row.get("upstreamStatus"), "respBytes": row.get("respBytes"),
                        "maskedSha256": row.get("maskedSha256"),
                        "upstreamMs": row.get("upstreamMs"),
                    }
                )  # fmt: skip
        out_items.append(
            {"id": item.get("id"), "status": response.status, "ms": round(elapsed, 2),
             "calls": calls}
        )  # fmt: skip
        if stage and response.status == 200:
            groups.append({"id": item.get("id"), "stages": [stage]})
        else:
            without += 1
    with open(args.engine_pool, "w", encoding="utf-8", newline="\n") as sink:
        sink.writelines(json.dumps(group) + "\n" for group in groups)
    with open(args.api_pool, "w", encoding="utf-8", newline="\n") as sink:
        kept = {group["id"] for group in groups}
        sink.writelines(
            json.dumps(item) + "\n" for item in items if item.get("id") in kept
        )
    per_engine: dict[str, int] = {}
    for row in out_items:
        for call in row["calls"]:
            per_engine[call["engine"]] = per_engine.get(call["engine"], 0) + 1
    print(
        json.dumps(
            {
                "requests": len(items), "statuses": statuses, "withEngineCalls": len(groups),
                "withoutEngineCalls": without, "engineCalls": per_engine,
                "callsPerRequest": round(sum(per_engine.values()) / max(len(items), 1), 3),
                "items": out_items,
            }
        )
    )  # fmt: skip
    return 0


def stop_proxies(_args=None) -> int:
    """End the proxies this tool started in the generator container (by command line).

    The container may see the host's process ids (``--pid host``): only processes of this
    container's own cgroup are considered, never another stack's proxies."""
    own = Path("/proc/self/cgroup").read_text()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            command = Path(f"/proc/{entry}/cmdline").read_bytes()
            if Path(f"/proc/{entry}/cgroup").read_text() != own:
                continue
        except OSError:
            continue
        if b"engine_proxy.py" in command and b"serve" in command:
            os.kill(int(entry), 15)
    return 0


# ------------------------------------------------------------------ on the host


def run(args) -> int:
    import perf_run
    import perf_stack
    from perf_dev import ENV, docker

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = out / f"floor-{args.label}-{stamp}.json"
    if path.exists():
        raise SystemExit(f"{path} exists; evidence is never overwritten")
    corpus = Path(args.corpus)
    state = perf_stack.load_state(args.stack)
    if bool(args.src) == bool(args.tree):
        raise SystemExit("give the source as --src or as --tree")
    base_image = None  # None: the image the stack's API currently builds on
    if args.tree:
        tree_image = perf_stack.build_tree_image(Path(args.tree))
        base_image = tree_image["image"]
        args.src = str(Path(args.tree) / "services" / "api" / "src")
    gen = state["names"]["gen"]
    here = Path(__file__).resolve().parent
    perf_stack.push_tools(args.stack)
    for name in ("engine_proxy.py", "perf_floor.py"):
        docker("cp", str(here / name), f"{gen}:/work/{name}")
    docker("exec", gen, "rm", "-rf", perf_run.CORPUS_IN_GEN, FLOOR, check=False)
    docker("cp", str(corpus), f"{gen}:{perf_run.CORPUS_IN_GEN}")
    python = "/app/.venv/bin/python"
    docker("exec", gen, python, "/work/perf_floor.py", "stop-proxies", check=False)
    docker("exec", gen, "mkdir", "-p", f"{FLOOR}/pools", f"{FLOOR}/api")
    # The API serves routes only when the probe's engineOrigin equals its MOTIS URL: the
    # capture API gets a copy of this stack's probe with only that field pointed at the
    # proxy (in the stack's private run volume; the original is not touched).
    direct = f"http://127.0.0.1:{PROXIES['motis'][1]}"
    proxied = f"http://127.0.0.1:{PROXIES['motis'][0]}"
    docker(
        "run", "--rm", "--user", "0:0", "--network", "none",
        "-v", f"{state['names']['run_volume']}:/run/ot", "alpine:3.20", "sh", "-c",
        f'test "$(grep -o "{direct}" /run/ot/probe.json | wc -l)" = 1 && '
        f'sed "s#{direct}#{proxied}#" /run/ot/probe.json > /run/ot/probe-proxy.json && '
        "chown 10001:10001 /run/ot/probe-proxy.json && chmod 0600 /run/ot/probe-proxy.json",
    )  # fmt: skip
    for name, (listen, upstream) in PROXIES.items():
        docker(
            "exec", "-d", gen, python, "/work/engine_proxy.py", "serve", "--listen", str(listen),
            "--upstream", f"http://127.0.0.1:{upstream}", "--log", f"{FLOOR}/{name}.jsonl",
            "--store-bodies", f"{FLOOR}/{name}-bodies",
        )  # fmt: skip
    evidence: dict = {
        "schemaVersion": 1, "kind": "ot-perf-engine-floor", "label": args.label,
        "shakedown": bool(args.shakedown), "startedUtc": perf_run.utc(),
        "harness": perf_run.harness_info(), "parameters": vars(args) | {"fn": None},
        "method": __doc__.split("Limits, stated in the evidence:")[1].strip(),
        "classes": {},
    }  # fmt: skip
    classes = (
        [] if args.mix_only else [name for name in args.classes.split(",") if name]
    )
    captures = {
        name: {"pool": f"pools/{name}.jsonl", "where": None} for name in classes
    }
    mix = perf_run.load_mix(args.mix, corpus) if args.mix else None
    for name, value in (mix["classes"] if mix else {}).items():
        wanted = {"pool": value["pool"], "where": value.get("where")}
        if captures.setdefault(name, wanted) != wanted:
            raise SystemExit(
                f"class {name} of the mix differs from the single class {name}"
            )
    try:
        perf_run.say("capture: API restarted behind the recording proxies")
        state = perf_stack.api_swap(
            args.stack, args.src, verify=False, base_image=base_image,
            env=[f"OPENTRANSIT_MOTIS_URL=http://127.0.0.1:{PROXIES['motis'][0]}",
                 f"OPENTRANSIT_PHOTON_URL=http://127.0.0.1:{PROXIES['photon'][0]}",
                 "OPENTRANSIT_PROBE=/run/opentransit/probe-proxy.json"],
        )  # fmt: skip
        evidence["captureSource"] = state["source"]
        for name, wanted in captures.items():
            import subprocess

            proc = subprocess.run(
                ["docker", "exec", gen, python, "/work/perf_floor.py", "drive",
                 "--pool", f"{perf_run.CORPUS_IN_GEN}/{wanted['pool']}",
                 "--where", json.dumps(wanted["where"] or {}),
                 "--count", str(args.count), "--offset", str(args.offset),
                 "--api", "127.0.0.1:8000", "--engine-pool", f"{FLOOR}/pools/{name}.jsonl",
                 "--api-pool", f"{FLOOR}/api/{name}.jsonl"],
                capture_output=True, text=True, encoding="utf-8", env=ENV, check=False,
            )  # fmt: skip
            if proc.returncode != 0:
                raise SystemExit(f"capture of {name} failed:\n{proc.stderr[-2000:]}")
            capture = json.loads(proc.stdout)
            evidence["classes"][name] = {"capture": capture}
            perf_run.say(
                f"  captured {name}: {capture['withEngineCalls']} of {capture['requests']} "
                f"requests reach an engine, {capture['engineCalls']} calls"
            )
    finally:
        docker("exec", gen, python, "/work/perf_floor.py", "stop-proxies", check=False)
        perf_run.say("API restarted without the proxies")
        state = perf_stack.api_swap(
            args.stack, args.src, verify=False, env=[], base_image=base_image
        )
    evidence["source"], evidence["stack"] = state["source"], state["config"]
    evidence["image"] = perf_stack.image_facts(state["config"]["base_image"])
    evidence["calibration"] = [perf_stack.calibrate(state["config"]["cpuset"])]
    runner_args = argparse.Namespace(
        stack=args.stack, corpus=str(corpus), connections=256, timeout=5.0, workers=1,
        arrival="poisson", seed=args.seed, service_count=args.count, reps=1,
        slo_quantile=args.slo_quantile, slo_ms=args.slo_ms, slo_groups="all=*",
        max_error_rate=0.005, slo_min_samples=20, resolution=0.1, max_steps=args.max_steps,
        warmup=5.0, step_seconds=args.step_seconds,
    )  # fmt: skip
    runner = perf_run.Runner(runner_args, state)
    targets = {key: state["targets"][key] for key in ("motis", "photon", "api")}

    def closed(name: str, pool: str, label: str) -> dict:
        spec = {
            "mode": "closed", "label": label, "users": 1, "passes": 2, "count": args.count,
            "targets": targets if label.startswith("engine") else {"api": targets["api"]},
            "classes": {name: {"pool": pool, "weight": 1.0}}, "seed": args.seed,
            "probes": {},  # no health checks: they would load one side differently
        }  # fmt: skip
        result = runner.generate(spec, timeout=args.count * 12 + 120)
        out = []
        for item in result["passes"]:
            block = item["classes"][name]
            groups = item.get("resources", {}).get("groups", {})
            out.append(
                {
                    "requests": block["scheduled"], "statuses": block["statuses"],
                    "clientMs": block["latencyMs"],
                    "cpuMsPerRequest": {
                        group: values["cpuMsPerRequest"] for group, values in groups.items()
                    },
                }
            )  # fmt: skip
        return {"first": out[0], "repeat": out[1]}

    def ladder(name: str, pool: str, label: str) -> dict:
        return ladder_of({name: {"pool": pool, "weight": 1.0}}, label, runner.slo())

    def ladder_of(pools: dict, label: str, slo: dict) -> dict:
        spec = {
            "mode": "ladder", "label": label, "start": args.start_rps, "growth": 2.0,
            "resolution": 0.1, "maxSteps": args.max_steps, "warmupS": 5,
            "durationS": args.step_seconds, "seed": args.seed, "slo": slo,
            "targets": targets if label.startswith("engine") else {"api": targets["api"]},
            "classes": pools, "probes": {},
        }  # fmt: skip
        timeout = args.max_steps * (args.step_seconds + 25) + 120
        result = runner.generate(spec, timeout=timeout)
        return {key: result[key] for key in ("maxSustainableRps", "firstFailingRps",
                                             "bracketResolved", "valid", "slo")} | {
            # A pool smaller than the requests a step sends is repeated: for a class the
            # API caches (place searches) the full-stack rate is then that of cache hits.
            "poolItems": {name: info["items"] for name, info in result["pools"].items()},
            "steps": [
                {"offeredRps": step["offeredRps"], "sloFailures": step["sloFailures"],
                 "p95": step["overall"]["latencyMs"].get("p95"),
                 "statuses": step["overall"]["statuses"],
                 "poolWraps": {name: block.get("poolWraps")
                               for name, block in step["classes"].items()},
                 "generatorValid": step["generator"]["valid"]}
                for step in result["steps"]
            ]
        }  # fmt: skip

    for name in classes:
        entry = evidence["classes"][name]
        if not entry["capture"]["withEngineCalls"]:
            continue
        engine_pool, api_pool = (
            f"{FLOOR}/pools/{name}.jsonl",
            f"{FLOOR}/api/{name}.jsonl",
        )
        # Engines alone: the second pass (warm engines). Full stack: the FIRST pass after
        # the restart, when the API's own caches are empty and every request reaches the
        # engines as it did in the capture; the repeat pass (same requests again) is kept
        # beside it and shows what the API's caches answer without the engines.
        engine_passes = closed(name, engine_pool, f"engine/{name}")
        full_passes = closed(name, api_pool, f"full/{name}")
        entry["engineAlone"], entry["fullStack"] = (
            engine_passes["repeat"],
            full_passes["first"],
        )
        entry["fullStackRepeat"] = full_passes["repeat"]
        engine, full = entry["engineAlone"], entry["fullStack"]
        task_engine = engine["cpuMsPerRequest"].get("task")
        task_full = full["cpuMsPerRequest"].get("task")
        entry["ratios"] = {
            "p50": ratio(full["clientMs"].get("p50"), engine["clientMs"].get("p50")),
            "mean": ratio(full["clientMs"].get("mean"), engine["clientMs"].get("mean")),
            "p95": ratio(full["clientMs"].get("p95"), engine["clientMs"].get("p95")),
            "cpuMsPerRequest": ratio(task_full, task_engine),
            "apiOverheadCpuMs": round(task_full - task_engine, 3)
            if task_full is not None and task_engine is not None else None,
        }  # fmt: skip
        perf_run.say(
            f"  {name}: engines alone p50 {engine['clientMs'].get('p50')} ms, CPU "
            f"{task_engine} ms; full stack p50 {full['clientMs'].get('p50')} ms, CPU "
            f"{task_full} ms; ratios {entry['ratios']}; repeat pass p50 "
            f"{entry['fullStackRepeat']['clientMs'].get('p50')} ms"
        )
        if args.ladder:
            entry["engineAlone"]["ladder"] = ladder(name, engine_pool, f"engine/{name}")
            entry["fullStack"]["ladder"] = ladder(name, api_pool, f"full/{name}")
            entry["ratios"]["maxSustainableRps"] = ratio(
                entry["fullStack"]["ladder"]["maxSustainableRps"],
                entry["engineAlone"]["ladder"]["maxSustainableRps"],
            )
            perf_run.say(
                f"  {name}: max sustainable engines alone "
                f"{entry['engineAlone']['ladder']['maxSustainableRps']:.1f} rps, full stack "
                f"{entry['fullStack']['ladder']['maxSustainableRps']:.1f} rps"
            )
    if mix:
        # The session mix against the engines alone: each class's captured engine groups,
        # weighted by the class's share of the mix times the share of its requests that
        # reached an engine. Requests that reach no engine cost the engines nothing, so
        # the engines-alone rate R corresponds to a session rate of R / engineShare.
        total = sum(value["weight"] for value in mix["classes"].values())
        engine_pools, reaching = {}, 0.0
        for name, value in mix["classes"].items():
            capture = evidence["classes"][name]["capture"]
            share = capture["withEngineCalls"] / max(capture["requests"], 1)
            reaching += value["weight"] * share
            if capture["withEngineCalls"]:
                engine_pools[name] = {
                    "pool": f"{FLOOR}/pools/{name}.jsonl", "weight": value["weight"] * share
                }  # fmt: skip
        engine_share = reaching / total
        alone = ladder_of(engine_pools, f"engine/mix:{mix['name']}", runner.slo())
        session_args = argparse.Namespace(**vars(runner_args))
        session_args.slo_groups, session_args.slo_ms = (
            args.mix_slo_groups,
            args.mix_slo_ms,
        )
        full = ladder_of(
            perf_run.gen_classes(mix["classes"], args.offset),
            f"full/mix:{mix['name']}",
            perf_run.Runner(session_args, state).slo(),
        )
        ceiling = alone["maxSustainableRps"] / engine_share if engine_share else None
        evidence["sessionMix"] = {
            "mix": {key: mix[key] for key in ("name", "file", "sha256")},
            "engineShareOfRequests": round(engine_share, 4),
            "engineAlone": alone, "fullStack": full,
            "ceilingSessionRps": None if ceiling is None else round(ceiling, 2),
            "fullStackShareOfCeiling": ratio(full["maxSustainableRps"], ceiling),
            "definition": "ceilingSessionRps = engines-alone maximum rate of the mix's "
            "engine calls / share of session requests that reach an engine: the session "
            "rate at which the engines alone are at their limit on this task shape. No API "
            "change that sends the engines the same calls can exceed it; one that sends "
            "fewer or cheaper calls can.",
        }  # fmt: skip
        perf_run.say(
            f"  session mix {mix['name']}: {engine_share:.1%} of requests reach an engine; "
            f"engines alone {alone['maxSustainableRps']:.1f} rps of those = ceiling "
            f"{ceiling:.1f} session rps; full stack {full['maxSustainableRps']:.1f} rps"
        )
    evidence["calibration"].append(perf_stack.calibrate(state["config"]["cpuset"]))
    evidence["finishedUtc"] = perf_run.utc()
    with open(path, "x", encoding="utf-8", newline="\n") as sink:
        json.dump(evidence, sink, indent=1, ensure_ascii=False, default=str)
    perf_run.say(f"evidence: {path}")
    return 0


def ratio(a, b):
    return round(a / b, 3) if a is not None and b else None


def compare(args) -> int:
    """Same engine calls per API request in two captures (order within a request ignored)."""
    left = json.loads(Path(args.left).read_text(encoding="utf-8"))
    right = json.loads(Path(args.right).read_text(encoding="utf-8"))
    different = compared = 0
    for name in sorted(set(left["classes"]) | set(right["classes"])):
        a = {
            row["id"]: row
            for row in left["classes"].get(name, {}).get("capture", {}).get("items", [])
        }
        b = {
            row["id"]: row
            for row in right["classes"]
            .get(name, {})
            .get("capture", {})
            .get("items", [])
        }
        for request_id in sorted(set(a) | set(b), key=str):
            compared += 1
            if request_id not in a or request_id not in b:
                different += 1
                print(f"DIFF {name} {request_id}: missing on one side")
                continue

            def key(row):
                return sorted(
                    (c["engine"], c["method"], c["target"], c["reqSha256"])
                    for c in row["calls"]
                )

            x, y = key(a[request_id]), key(b[request_id])
            if x != y or a[request_id]["status"] != b[request_id]["status"]:
                different += 1
                if different <= args.show:
                    only_a = [c for c in x if c not in y]
                    only_b = [c for c in y if c not in x]
                    print(f"DIFF {name} {request_id}: status {a[request_id]['status']} vs "
                          f"{b[request_id]['status']}; only left {only_a[:3]}; only right "
                          f"{only_b[:3]}")  # fmt: skip
    print(json.dumps({"requests": compared, "different": different}))
    if not compared:
        print(
            "no captured requests in either file: nothing was compared", file=sys.stderr
        )
        return 2
    return 1 if different else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    one = sub.add_parser(
        "run", help="capture, then measure engines alone and the full stack"
    )
    one.add_argument("--stack", default="h1")
    one.add_argument(
        "--src", help="services/api/src (on the stack's current API image)"
    )
    one.add_argument(
        "--tree", help="checkout or export: its own image, as perf_run --tree"
    )
    one.add_argument("--label", default="base")
    one.add_argument("--corpus", default="C:/ot/perf/harness/corpus/v2")
    one.add_argument("--out", default="C:/ot/perf/harness/evidence")
    one.add_argument("--classes", default=DEFAULT_CLASSES)
    one.add_argument("--count", type=int, default=150)
    one.add_argument("--offset", type=int, default=0)
    one.add_argument("--seed", type=int, default=20261221)
    one.add_argument("--ladder", action="store_true")
    one.add_argument("--mix", help="also the session mix (e.g. session): engines-alone "
                     "ceiling and full-stack ladder")  # fmt: skip
    one.add_argument("--mix-only", action="store_true", help="skip the per-class part")
    one.add_argument(
        "--mix-slo-groups", default="engine=journeys*+nearby+departures+hubs,light=*"
    )
    one.add_argument("--mix-slo-ms", default="engine=400,light=100")
    one.add_argument("--start-rps", type=float, default=4)
    one.add_argument("--step-seconds", type=float, default=20)
    one.add_argument("--max-steps", type=int, default=10)
    one.add_argument("--slo-quantile", default="p95")
    one.add_argument("--slo-ms", default="all=400")
    one.add_argument("--shakedown", action="store_true")
    one.set_defaults(fn=run)
    two = sub.add_parser(
        "compare", help="same engine calls per request in two captures"
    )
    two.add_argument("left")
    two.add_argument("right")
    two.add_argument("--show", type=int, default=20)
    two.set_defaults(fn=compare)
    inner = sub.add_parser("drive", help="(inside the generator container)")
    inner.add_argument("--pool", required=True)
    inner.add_argument("--where", default="")
    inner.add_argument("--count", type=int, required=True)
    inner.add_argument("--offset", type=int, default=0)
    inner.add_argument("--api", required=True)
    inner.add_argument("--engine-pool", required=True)
    inner.add_argument("--api-pool", required=True)
    inner.set_defaults(fn=drive)
    stop = sub.add_parser("stop-proxies", help="(inside the generator container)")
    stop.set_defaults(fn=stop_proxies)
    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
