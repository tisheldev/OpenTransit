"""Identity gate at several application clocks: two API sources, the same corpus, each clock.

Measurement tooling only. For every clock it starts source A and source B as development
containers on the shared dev engines (``perf_dev.py api-up``; bind-mounted source, which is
fine for identity and not for timing), records the request list against both with
``golden.py`` and diffs the two recordings. The API legitimately answers
``503 FEED_EXPIRED`` (or is never ready) at some clocks: that is the point, both sources
must do the same.

    python tools/load/golden_clocks.py --src-a C:/ot/perf/base/services/api/src \
        --src-b <candidate>/services/api/src --requests <corpus>/golden.jsonl \
        --out C:/ot/perf/harness/clocks/<name> [--clocks ISO,ISO,...] [--stepping]

Default clocks: current with microseconds, aging, stale, expired, a clock before the source
check, after coverage and before coverage (``CLOCKS``).

``--stepping`` starts each source **once** with the stepping clock of ``perf_app``
(``OT_PERF_NOW_FILE``), replays the corpus at the first clock (filling every cache), then
steps the same processes through the other clocks and replays at each. Only this catches a
cache that keeps serving an earlier clock's ``meta``/freshness or skips the expiry gate.

``--stack NAME`` runs the stepping pass on a private ``perf_stack.py`` stack instead of the
shared dev engines (which other work may be loading: an engine timeout there is a
difference here). One API at a time: source A is started with the stepping clock, stepped
through every clock and recorded, then source B, then each clock's recordings are diffed;
afterwards the stack runs source A with its ordinary pinned clock again.

Outputs (new directory; never overwritten): ``<label>-<n>.jsonl`` recordings and
``summary.json`` with each clock's status counts and diff summary. Exit 1 on any difference.
Containers are ``ot-perf-dev-api-<name>a`` / ``<name>b`` on ``--ports`` (default 8620, 8621).
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

LOAD = Path(__file__).resolve().parent
CLOCKS = [
    "2026-11-15T08:00:00.123456+00:00",  # current, with microseconds
    "2026-11-16T03:30:00+00:00",  # aging
    "2026-11-16T21:00:00+00:00",  # stale
    "2026-11-21T21:00:00+00:00",  # expired
    "2026-11-14T20:30:00+00:00",  # before the source check (a future check)
    "2026-12-14T00:00:00+02:00",  # after coverage
    "2026-11-13T23:00:00+02:00",  # before coverage
]
NOW_FILE = "/tmp/ot-perf-now"


def run(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", check=False
    )
    if check and proc.returncode != 0:
        raise SystemExit(
            f"{' '.join(argv[:4])} failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
        )
    return proc


def tool(name: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return run(sys.executable, str(LOAD / name), *args, check=check)


def listening(name: str, port: int, timeout: float) -> str:
    """Wait until the API answers on /healthz (it listens once startup is done) or exits."""
    started = time.time()
    while time.time() - started < timeout:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3):
                pass
        except OSError:
            running = run(
                "docker", "inspect", "-f", "{{.State.Running}}", f"ot-perf-dev-api-{name}",
                check=False,
            ).stdout.strip()  # fmt: skip
            if running != "true":
                return "exited during startup"
            time.sleep(1)
            continue
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/readyz", timeout=5):
                return "ready"
        except urllib.error.HTTPError as exc:
            return f"serving, readyz {exc.code}"
        except OSError as exc:
            return f"serving, readyz {type(exc).__name__}"
    return "not listening"


def start(
    name: str, port: int, src: str, clock: str, stepping: bool, timeout: float
) -> str:
    args = ["api-up", "--name", name, "--port", str(port), "--src", src, "--no-wait",
            "--loadtools", str(LOAD)]  # fmt: skip
    if stepping:
        uvicorn = (
            f"printf %s '{clock}' > {NOW_FILE} && exec /app/.venv/bin/uvicorn "
            f"perf_app:create_app --factory --host 0.0.0.0 --port {port} --no-access-log "
            "--log-level info --timeout-graceful-shutdown 25"
        )
        args += ["--env", f"OT_PERF_NOW_FILE={NOW_FILE}", "--", "sh", "-c", uvicorn]
    else:
        args += ["--now", clock]
    tool("perf_dev.py", *args)
    return listening(name, port, timeout)


def step(name: str, clock: str) -> None:
    run("docker", "exec", f"ot-perf-dev-api-{name}", "sh", "-c",
        f"printf %s '{clock}' > {NOW_FILE}.new && mv {NOW_FILE}.new {NOW_FILE}")  # fmt: skip


def record_one(out: Path, label: str, index: int, url: str, requests: str) -> dict:
    path = out / f"{label}-{index}.jsonl"
    proc = tool("golden.py", "record", "--base-url", url, "--requests", requests,
                "--output", str(path), check=False)  # fmt: skip
    return (
        json.loads(proc.stdout)
        if proc.returncode == 0
        else {"error": proc.stderr[-500:]}
    )


def diff_pair(out: Path, index: int, entry: dict) -> dict:
    recordings = [out / f"{label}-{index}.jsonl" for label in ("a", "b")]
    if all(path.is_file() for path in recordings):
        proc = tool(
            "golden.py", "diff", str(recordings[0]), str(recordings[1]), check=False
        )
        lines = proc.stdout.strip().splitlines()
        entry["diff"] = (
            json.loads(lines[-1]) if lines else {"error": proc.stderr[-500:]}
        )
        entry["firstDifferences"] = lines[:-1][:10]
    else:
        entry["diff"] = {"differences": None, "error": "a recording is missing"}
    print(
        json.dumps({key: entry[key] for key in ("clock", "state", "diff")}), flush=True
    )
    return entry


def record_pair(
    out: Path, index: int, clock: str, ports: list[int], requests: str, state: dict
):
    entry = {"clock": clock, "state": state}
    for label, port in zip(("a", "b"), ports, strict=True):
        entry[label] = record_one(
            out, label, index, f"http://127.0.0.1:{port}", requests
        )
    return diff_pair(out, index, entry)


def private_stack(args, clocks: list[str]) -> list[dict]:
    """Stepping pass on a ``perf_stack.py`` stack: one API at a time, A then B, then diff."""
    import perf_stack

    state = perf_stack.load_state(args.stack)
    api, url = state["names"]["api"], state["hostUrls"]["api"]
    uvicorn = (
        f"printf %s '{clocks[0]}' > {NOW_FILE} && exec /app/.venv/bin/uvicorn "
        "perf_app:create_app --factory --host 0.0.0.0 --port 8000 --no-access-log "
        "--log-level info --timeout-graceful-shutdown 25"
    )
    sequence = [
        *clocks,
        clocks[0],
    ]  # and back: later clocks must not leak into the first
    entries = [{"clock": clock, "state": {"stack": args.stack}} for clock in sequence]
    try:
        for label, src in (("a", args.src_a), ("b", args.src_b)):
            perf_stack.api_swap(
                args.stack, src, verify=False, env=[f"OT_PERF_NOW_FILE={NOW_FILE}"],
                command=["sh", "-c", uvicorn],
            )  # fmt: skip
            for index, clock in enumerate(sequence):
                run("docker", "exec", api, "sh", "-c",
                    f"printf %s '{clock}' > {NOW_FILE}.new && mv {NOW_FILE}.new {NOW_FILE}")  # fmt: skip
                entries[index][label] = record_one(
                    args.out, label, index, url, args.requests
                )
    finally:
        if not args.keep:  # back to the ordinary pinned-clock API of source A
            perf_stack.api_swap(
                args.stack, args.src_a, verify=False, env=[], command=[]
            )
    return [diff_pair(args.out, index, entry) for index, entry in enumerate(entries)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--src-a", required=True)
    parser.add_argument("--src-b", required=True)
    parser.add_argument("--requests", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--clocks", default=",".join(CLOCKS))
    parser.add_argument("--stepping", action="store_true")
    parser.add_argument(
        "--stack", help="run on this perf_stack.py stack (stepping only)"
    )
    parser.add_argument("--name", default="hclk", help="container name stem")
    parser.add_argument("--ports", default="8620,8621")
    parser.add_argument("--start-timeout", type=float, default=600)
    parser.add_argument(
        "--keep", action="store_true", help="leave the containers running"
    )
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    clocks = [item for item in args.clocks.split(",") if item]
    ports = [int(item) for item in args.ports.split(",")]
    names = [f"{args.name}a", f"{args.name}b"]
    sources = [args.src_a, args.src_b]
    results = []
    try:
        if args.stack:
            results = private_stack(args, clocks)
        elif args.stepping:
            state = {
                name: start(name, port, src, clocks[0], True, args.start_timeout)
                for name, port, src in zip(names, ports, sources, strict=True)
            }
            for index, clock in enumerate(clocks):
                for name in names:
                    step(name, clock)
                results.append(
                    record_pair(args.out, index, clock, ports, args.requests, state)
                )
            # Back to the first clock: caches filled at later clocks must not leak either.
            for name in names:
                step(name, clocks[0])
            results.append(
                record_pair(
                    args.out, len(clocks), clocks[0], ports, args.requests, state
                )
            )
        else:
            for index, clock in enumerate(clocks):
                state = {
                    name: start(name, port, src, clock, False, args.start_timeout)
                    for name, port, src in zip(names, ports, sources, strict=True)
                }
                results.append(
                    record_pair(args.out, index, clock, ports, args.requests, state)
                )
    finally:
        if not args.keep and not args.stack:
            for name in names:
                tool("perf_dev.py", "api-down", "--name", name, check=False)
    different = [
        item["clock"] for item in results
        if item["diff"].get("differences") != 0 or len(set(item["state"].values())) > 1
    ]  # fmt: skip
    summary = {
        "mode": "stepping" if args.stepping or args.stack else "restart per clock",
        "stack": args.stack or "shared dev engines (perf_dev.py)", "sourceA": args.src_a,
        "sourceB": args.src_b, "requests": args.requests, "clocks": results,
        "clocksWithDifferences": different,
    }  # fmt: skip
    (args.out / "summary.json").write_text(
        json.dumps(summary, indent=1), encoding="utf-8"
    )
    print(json.dumps({"clocks": len(results), "clocksWithDifferences": different,
                      "summary": str(args.out / "summary.json")}))  # fmt: skip
    return 1 if different else 0


if __name__ == "__main__":
    sys.exit(main())
