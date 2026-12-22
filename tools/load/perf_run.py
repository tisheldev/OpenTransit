"""One-command performance run on the production-shaped stack, written as JSON evidence.

Measurement tooling only (not acceptance evidence, not a Fargate test). One command brings
up the stack of ``perf_stack.py`` on a pinned CPU, and for each source tree and repetition
restarts the API from that source and runs the phases below with ``perf_load.py`` (in the
generator container, away from the server's CPU). With ``--src-b`` the two sources are
interleaved on the same warm engines in the same session, so slow drifts of the machine hit
both; the order alternates (A,B then B,A ...) because whichever goes first meets engines
that have not yet seen that repetition's requests, and both get the same requests and seed
within a repetition. ``perf_compare.py`` then compares them pairwise by repetition.

    # Sources are given as trees for anything official: ``--tree DIR`` (a checkout, or a
    # commit's ``perf_stack.py export``) builds that tree's own image from its Dockerfile and
    # lock, so dependencies and image environment belong to the source. ``--src DIR`` only
    # replaces the Python package on ``--image`` (quick checks of source-only changes).
    # baseline alone (official: quiet machine, no other containers on the CPUs)
    uv run --project services/api --locked python tools/load/perf_run.py \
        --label base --src C:/ot/perf/base/services/api/src \
        --corpus C:/ot/perf/harness/corpus/v2 --out C:/ot/perf/harness/evidence --cpu 2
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
    memory-sweep  Only when named in ``--phases``: ``--memory-sweep-requests`` played once on
              two connections against a freshly started API; did the API survive inside
              its memory limit, and how did its memory move.
    overload  150% of that maximum: how it fails; from the end of its schedule one journey
              a second until one is answered (``recovery``: seconds, or never within
              ``--overload-recover-seconds``); then 50% again.
    hub block The stop-screen board at the busiest stops (``corpus.py hubs``; the ordinary
              pools hold only requests the baseline answers in time, which removes most
              hubs) as class ``hubs``: service table with the share answered 200 and, in
              the first repetition, a ladder. Last in each repetition, on a freshly
              started API, so that neither colours the other phases.
Memory. Fixed-rate phases sample every container every 5 s: anonymous memory (``RssAnon``
of the server process and the cgroup's), file-backed resident memory, usage against the
limit; reported per phase as start, maximum, end and the slope over the last third in MiB
per hour (``memory``), and over the run as each container's high-water
(``summary.memoryHighWater``). A soak answers a memory question only when it is long: 45
minutes or more per source (``--soak-seconds 2700 --soak-levels 80``) on pools large enough
not to repeat. After every phase the three containers are inspected (running, OOMKilled,
exit code, restart count, start time); a killed API is recorded (``kills``, with the phase
and its seconds alive) and restarted, a dead Photon is started again, a dead MOTIS ends
the run (all containers share its network namespace) with what was measured written out.

Liveness. After every phase one journey, ``/readyz`` and a direct engine request are sent
from the host, and the API's open descriptors are counted. Engine routes failing while the
engine answers directly means the API has wedged itself: recorded (phase, seconds and
logged requests since its start, descriptors, the API's log saved beside the evidence),
once per source left idle ``--wedge-idle-seconds`` to see whether it recovers by itself,
then restarted (recorded). A ladder waits after each step until a journey is answered again
(``--recover-seconds``); if none is, the step fails, the API is checked and restarted, and
the ladder continues between its last passing and that failing rate (``interruptions``).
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
import bisect
import hashlib
import json
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

import perf_stack
from perf_dev import DEFAULT_NOW, ENV, docker
from perf_load import _matches, users_model

REPO = Path(__file__).resolve().parents[2]
LOAD = Path(__file__).resolve().parent
API_LINE = re.compile(
    r"request_id=([a-f0-9]{32}) route=(\S+) status=(\d{3}) duration_ms=([\d.]+)"
)
CORPUS_IN_GEN = "/work/corpus"
ALL_PHASES = (
    "golden",
    "service",
    "ladder",
    "classes",
    "soak",
    "overload",
    "memory-sweep",
)
DEFAULT_PHASES = ALL_PHASES[:-1]  # the memory sweep is asked for by name
SWEEP_IN_GEN = "pools-extra/memory-sweep.jsonl"


class EngineDied(RuntimeError):
    """MOTIS is gone: every container shares its network namespace, the stack is over."""


DEFAULT_LADDER_CLASSES = "journeys,places,departures,nearby,trips,stops_bbox,stop,hubs"
HUBS_POOL = "pools-hubs/hubs.jsonl"  # corpus.py hubs: the board at the busiest stops
ENGINE_ROUTES = ("journeys", "departures", "nearby", "trips")
DIRECT_PLAN = "/api/v6/plan?fromPlace=32.0836,34.7981&toPlace=32.0838,34.8044&time="
IDLE_MEASURED: set[str] = set()  # sources whose idle self-recovery was already timed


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


def gen_classes(
    classes: dict,
    offset: int = 0,
    fraction: float | dict = 0.0,
    wrap_to: dict | None = None,
) -> dict:
    """The generator's class table; ``fraction`` is one start for all or one per class,
    ``wrap_to`` per class the item reading goes on at after the end of its pool."""
    return {
        name: {
            "pool": f"{CORPUS_IN_GEN}/{value['pool']}", "weight": value.get("weight", 1.0),
            "where": value.get("where"), "offset": offset,
            "offsetFraction": fraction[name] if isinstance(fraction, dict) else fraction,
            "wrapTo": (wrap_to or {}).get(name, 0),
        }
        for name, value in classes.items()
    }  # fmt: skip


REPLAY_NOTED = (
    0.01  # A phase with more than this share of replayed requests is flagged.
)
_POOL_INDEX: dict = {}


class PoolLedger:
    """Which pool requests one API process has been sent.

    A server that caches answers serves a request it has seen before for less than real
    traffic costs. The pools are read in file order, so the ledger gives every phase a
    start on requests this API process has not been sent yet (``start``), and counts
    exactly how many requests of a phase it had been sent before (``record``): by an
    earlier phase, or by the phase itself once it has read a whole pool. ``reset`` when
    the API process is replaced. Classes that filter one pool file (``where``) are tracked
    by the file's lines, so a plan sent in the mix is known to the journeys ladder too.
    """

    def __init__(self, corpus: Path, service_count: int, reps: int):
        self.corpus, self.service_count, self.reps = corpus, service_count, max(reps, 1)
        self.seen: dict[str, bytearray] = {}
        self.frontier: dict[str, float] = {}
        self.service_end: dict[str, int] = {}

    def reset(self) -> None:
        self.seen.clear()
        self.frontier.clear()
        self.service_end.clear()

    def wrap_to(self, classes: dict) -> dict:
        """Per class how many of its leading requests the service phase read: after the
        end of the pool a phase goes on behind them, so they are not sent a third time."""
        out = {}
        for name, value in classes.items():
            kept = self.lines(value)[0]
            lead = bisect.bisect_left(kept, self.service_end.get(value["pool"], 0))
            out[name] = lead if lead < len(kept) else 0
        return out

    def lines(self, value: dict) -> tuple[list[int], int]:
        """Line numbers (among non-empty lines) of a class's requests, and the file's count."""
        key = (
            str(self.corpus / value["pool"]),
            json.dumps(value.get("where"), sort_keys=True),
        )
        if key not in _POOL_INDEX:
            rows = [
                json.loads(line)
                for line in Path(key[0]).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            kept = [
                i for i, row in enumerate(rows) if _matches(row, value.get("where"))
            ]
            _POOL_INDEX[key] = (kept, len(rows))
        return _POOL_INDEX[key]

    def start(self, classes: dict, rep: int) -> dict:
        """Per class the share of its pool to start at (the generator's ``offsetFraction``).

        The first phase of an API process starts after the service requests, moved on by
        the repetition's share of the rest of the pool (the same place for both sources of
        a pair). Every later phase starts each class at its longest stretch of requests
        this process has not been sent (classes that filter one file read it to different
        depths), and reading passes over the service requests (``wrap_to``): nothing is
        sent twice while a class still has unsent requests ahead of it.
        """
        out, lead = {}, self.wrap_to(classes)
        for name, value in classes.items():
            kept = self.lines(value)[0]
            size = max(len(kept), 1)
            if value["pool"] not in self.frontier:
                served = lead[name] / size
                out[name] = (served + (rep - 1) / self.reps * (1 - served)) % 1.0
                continue
            at = self._unsent(kept, self.seen.get(value["pool"]), lead[name])
            # the middle of the item: the generator truncates share * size to an index
            out[name] = (
                self.frontier[value["pool"]] if at is None else (at + 0.5) / size
            )
        return out

    @staticmethod
    def _unsent(kept: list[int], seen: bytearray | None, lead: int) -> int | None:
        """Where the longest stretch of unsent requests of a class begins, in the order the
        generator reads (after the end: on at ``lead``); None when all have been sent."""
        if seen is None or not kept:
            return lead if kept else None
        order = list(range(lead, len(kept))) or list(range(len(kept)))
        flags = [seen[kept[index]] for index in order]
        if all(flags):
            return None
        if not any(flags):
            return order[0]
        first_sent = flags.index(1)  # turn the ring so that it starts on a sent request
        ring = order[first_sent:] + order[:first_sent]
        flags = flags[first_sent:] + flags[:first_sent]
        best, best_at, run, run_at = 0, ring[0], 0, ring[0]
        for index, flag in zip(ring, flags):
            if flag:
                run = 0
                continue
            if run == 0:
                run_at = index
            run += 1
            if run > best:
                best, best_at = run, run_at
        return best_at

    def service(self, value: dict, count: int) -> None:
        """The service phase read the first ``count`` requests of a class (twice)."""
        kept, total = self.lines(value)
        seen = self.seen.setdefault(value["pool"], bytearray(total))
        for line in kept[:count]:
            seen[line] = 1
        if kept[:count]:
            self.service_end[value["pool"]] = max(
                self.service_end.get(value["pool"], 0), kept[:count][-1] + 1
            )

    def record(self, classes: dict, result: dict) -> dict:
        """Mark what a generator run sent; how much of it this API process had seen."""
        by_class, taken_all, replayed_all = {}, 0, 0
        starts, taken = result.get("cursorStart") or {}, result.get("taken") or {}
        furthest: dict[str, tuple[float, float]] = {}
        lead = self.wrap_to(classes)
        mismatch: list[str] = []
        for name, value in classes.items():
            kept, total = self.lines(value)
            size, count = len(kept), int(taken.get(name, 0))
            if size < 10 or name not in starts:
                continue  # a pool of a few fixed requests (status) is a repeat by design
            seen = self.seen.setdefault(value["pool"], bytearray(total))
            replayed, at = 0, starts[name] % size
            for _ in range(count):  # the generator's own order: see Session._take
                replayed += seen[kept[at]]
                seen[kept[at]] = 1
                at = at + 1 if at + 1 < size else lead[name]
            # Where this phase stopped, as a share of the pool: classes that filter one
            # file each stop somewhere; the one that read the largest share decides.
            if count / size > furthest.get(value["pool"], (0.0, 0.0))[0]:
                furthest[value["pool"]] = (count / size, at / size)
            by_class[name] = {"poolItems": size, "taken": count, "replayed": replayed}
            ends = result.get("cursorEnd") or {}
            if name in ends and ends[name] != at:
                # the generator stopped somewhere else than this count says: not exact
                by_class[name]["generatorStoppedAt"] = ends[name]
                by_class[name]["ledgerStoppedAt"] = at
                mismatch.append(name)
            taken_all += count
            replayed_all += replayed
        for pool, (_, stopped) in furthest.items():
            self.frontier[pool] = stopped
        return {
            "taken": taken_all, "replayed": replayed_all,
            "replayedShare": round(replayed_all / taken_all, 4) if taken_all else 0.0,
            "classes": by_class,
            "ledgerDisagreesWithGenerator": mismatch,
            "definition": "replayed: requests this API process had already been sent since "
                          "it started (by an earlier phase, or by this one after reading a "
                          "whole pool); pools of fewer than 10 requests are not counted",
        }  # fmt: skip


def merge_pool_use(first: dict | None, more: dict) -> dict:
    if not first:
        return more
    out = dict(more)
    classes = {name: dict(block) for name, block in first["classes"].items()}
    for name, block in more["classes"].items():
        if name in classes:
            classes[name]["taken"] += block["taken"]
            classes[name]["replayed"] += block["replayed"]
        else:
            classes[name] = dict(block)
    out["classes"] = classes
    out["ledgerDisagreesWithGenerator"] = sorted(
        set(first.get("ledgerDisagreesWithGenerator") or [])
        | set(more.get("ledgerDisagreesWithGenerator") or [])
    )
    out["taken"] = first["taken"] + more["taken"]
    out["replayed"] = first["replayed"] + more["replayed"]
    out["replayedShare"] = (
        round(out["replayed"] / out["taken"], 4) if out["taken"] else 0.0
    )
    return out


def parse_bounds(text: str) -> dict:
    out = {}
    for part in text.split(","):
        pattern, _, value = part.partition("=")
        out[pattern.strip()] = float(value)
    return out


def http_status(url: str, body: bytes | None = None, timeout: float = 5.0) -> dict:
    """One request from the host through the published port: status (or error name), ms."""
    headers = {"Content-Type": "application/json"} if body is not None else {}
    request = urllib.request.Request(url, data=body, headers=headers)
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except (OSError, ValueError) as exc:
        status = type(exc).__name__
    return {"status": status, "ms": round((time.time() - started) * 1000, 1)}


def first_item(path: Path) -> dict | None:
    if not path.is_file():
        return None
    with open(path, encoding="utf-8") as source:
        for line in source:
            if line.strip():
                return json.loads(line)
    return None


def log_time(stamp: str) -> float:
    """Seconds of a ``docker logs -t`` timestamp (nanoseconds cut to microseconds)."""
    return datetime.fromisoformat(stamp[:26].rstrip("Z") + "+00:00").timestamp()


# --------------------------------------------------------------------------- phases


class Runner:
    def __init__(
        self, args, state: dict, src: str | None = None, record: dict | None = None,
        log_stem: Path | None = None,
    ):  # fmt: skip
        self.args, self.state, self.stack = args, state, args.stack
        self.corpus = Path(args.corpus)
        # ``record``: the repetition's evidence (health checks and restarts are appended);
        # ``log_stem``: where a wedged API's log is saved before its container is replaced.
        self.src, self.record, self.log_stem = (
            src,
            record if record is not None else {},
            log_stem,
        )
        self.api_started = time.time()
        self.ledger = PoolLedger(self.corpus, args.service_count, args.reps)
        self.watch_item = first_item(self.corpus / "pools/journeys.jsonl")

    # -- liveness of the API between phases ------------------------------------------------

    def watch(self, limit: float, hold: float = 0.0) -> dict | None:
        """The generator's recovery watch: one journey a second after the load stops."""
        if self.watch_item is None:
            return None
        return {"name": "journeys", "request": self.watch_item, "limitS": limit, "holdS": hold,
                "intervalS": 1.0, "timeoutS": 3.0}  # fmt: skip

    def probe(self) -> dict:
        urls, item = self.state["hostUrls"], self.watch_item
        clock = self.state["config"]["now"].replace("+", "%2B")
        return {
            "journeys": http_status(
                urls["api"] + item["path"], json.dumps(item["json"]).encode("utf-8")
            ),
            "readyz": http_status(urls["api"] + "/readyz", timeout=3.0),
            "engineDirect": http_status(urls["motis"] + DIRECT_PLAN + clock),
        }

    def containers(self) -> dict:
        """``docker inspect`` of the three server containers: alive, killed, restarted."""
        out = {}
        for role in ("api", "motis", "photon"):
            proc = docker(
                "inspect", self.state["names"][role], "--format",
                "{{json .State}}\t{{.RestartCount}}", check=False,
            )  # fmt: skip
            if proc.returncode != 0:
                out[role] = {"running": False, "missing": True}
                continue
            raw, _, restarts = proc.stdout.strip().rpartition("\t")
            state = json.loads(raw)
            out[role] = {
                "running": state.get("Running"), "oomKilled": state.get("OOMKilled"),
                "exitCode": state.get("ExitCode"), "restartCount": int(restarts or 0),
                "startedAt": state.get("StartedAt"), "finishedAt": state.get("FinishedAt"),
            }  # fmt: skip
        return out

    def api_container(self) -> dict:
        """The running API container as started: image, resolved environment, command, and
        whether the server process has uvloop loaded (asked once, before any measuring)."""
        name = self.state["names"]["api"]
        raw = json.loads(docker("inspect", name).stdout)[0]
        env = dict(item.split("=", 1) for item in raw["Config"].get("Env") or [])
        loaded = docker(
            "exec", name, "sh", "-c",
            "cat /proc/[0-9]*/maps 2>/dev/null | grep -c -m1 uvloop; true", check=False,
        )  # fmt: skip
        return {
            "image": raw["Config"].get("Image"), "imageId": raw.get("Image"),
            "command": raw["Config"].get("Cmd"),
            "env": {
                key: value for key, value in sorted(env.items())
                if key.startswith(("UVICORN_", "MALLOC_", "PYTHON", "OPENTRANSIT_", "OT_PERF_"))
            },
            "uvloopLoaded": loaded.stdout.strip() not in ("", "0"),
        }  # fmt: skip

    def memory(self) -> dict:
        """Cgroup memory of each container now and its high-water since the container
        started (read by the generator container: nothing runs in the measured ones)."""
        proc = perf_stack.gen_exec(
            self.stack, "snapshot", stdin=json.dumps({"cgroups": self.state["cgroups"]}),
            check=False, timeout=60,
        )  # fmt: skip
        try:
            groups = json.loads(proc.stdout)["groups"]
        except (ValueError, KeyError):
            return {}
        keep = ("memBytes", "memPeakBytes", "anonBytes", "mappedFileBytes", "fileBytes",
                "limitBytes", "limitHits", "oomKills", "process")  # fmt: skip
        return {
            role: {key: values.get(key) for key in keep}
            for role, values in groups.items() if role in ("api", "motis", "photon")
        }  # fmt: skip

    def deaths(self, phase: str, entry: dict) -> None:
        """A server container that is no longer running: recorded, restarted, never silent."""
        for role, item in entry["containers"].items():
            if item.get("running"):
                continue
            kill = {
                "role": role, "phase": phase, "atUtc": utc(),
                "oomKilled": bool(item.get("oomKilled")), "exitCode": item.get("exitCode"),
                "startedAt": item.get("startedAt"), "finishedAt": item.get("finishedAt"),
            }  # fmt: skip
            if item.get("startedAt") and (item.get("finishedAt") or "0001") > "1970":
                kill["secondsAlive"] = round(
                    log_time(item["finishedAt"]) - log_time(item["startedAt"]), 1
                )
            self.record.setdefault("kills", []).append(kill)
            say(f"  !!! after {phase}: the {role} container is not running: {kill}")
            if role == "api":
                kill["apiLog"] = self.log_facts(f"killed-{phase}")
                kill["restart"] = self.restart(
                    f"{'OOM-killed' if kill['oomKilled'] else 'exited'} during {phase}"
                )
            elif role == "photon":
                docker("start", self.state["names"]["photon"], check=False)
                time.sleep(20)
                kill["restart"] = "docker start; " + str(self.containers()["photon"])
            else:
                raise EngineDied(f"MOTIS is not running after {phase}: {kill}")

    def open_fds(self) -> dict | None:
        """Open descriptors and sockets of the API server process (largest in the container)."""
        script = (
            'for p in /proc/[0-9]*; do [ "$p" = /proc/1 ] && continue; '
            'echo "$(ls "$p/fd" 2>/dev/null | wc -l) '
            '$(ls -l "$p/fd" 2>/dev/null | grep -c socket)"; done'
        )
        proc = docker(
            "exec", self.state["names"]["api"], "sh", "-c", script, check=False
        )
        rows = [
            [int(part) for part in line.split()]
            for line in proc.stdout.splitlines()
            if len(line.split()) == 2
        ]
        if not rows:
            return None
        fds, sockets = max(rows)
        return {"fds": fds, "sockets": sockets}

    def log_facts(self, phase: str) -> dict:
        """What the API logged since it started; the log itself is saved beside the evidence."""
        proc = subprocess.run(
            ["docker", "logs", "-t", self.state["names"]["api"]], capture_output=True,
            text=True, encoding="utf-8", errors="replace", env=ENV, check=False,
        )  # fmt: skip
        lines = sorted(
            line
            for line in (proc.stdout + proc.stderr).splitlines()
            if line[:4].isdigit()
        )
        out: dict = {"requestsLogged": 0, "statuses": {}}
        if self.log_stem is not None:
            safe = re.sub(r"[^A-Za-z0-9]+", "-", phase).strip("-")[:60]
            path = Path(f"{self.log_stem}-rep{self.record.get('rep', 0)}-{safe}.log")
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            out["logFile"] = str(path)
        statuses: Counter = Counter()
        first = last_ok = None
        for line in lines:
            match = API_LINE.search(line)
            if not match:
                continue
            out["requestsLogged"] += 1
            statuses[match[3]] += 1
            first = first or line.split(" ", 1)[0]
            if match[3] == "200" and any(part in match[2] for part in ENGINE_ROUTES):
                last_ok = line.split(" ", 1)[0]
                out["requestsLoggedUntilLastEngineRoute200"] = out["requestsLogged"]
        out["statuses"] = dict(statuses)
        out["firstRequestAt"], out["lastEngineRoute200At"] = first, last_ok
        if first and last_ok:
            out["secondsFromFirstRequestToLastEngineRoute200"] = round(
                log_time(last_ok) - log_time(first), 1
            )
        return out

    def restart(self, reason: str) -> dict:
        """Replace the API container with a fresh process of the same source; recorded."""
        say(f"  restarting the API: {reason}")
        entry = {"atUtc": utc(), "reason": reason, "openFdsBefore": self.open_fds()}
        self.state = perf_stack.api_swap(self.stack, self.src, verify=False)
        self.api_started = time.time()
        self.ledger.reset()  # a new process has seen nothing
        entry["apiReadyS"] = self.state["restart"].get("apiReadyS")
        self.record.setdefault("restarts", []).append(entry)
        return entry

    def health(self, phase: str) -> dict:
        """After a phase: do the engine routes still answer? A wedged API (they fail while
        the engine answers directly) is recorded with its facts and restarted, so that no
        later phase silently measures a dead process."""
        if self.watch_item is None or self.src is None:
            return {}
        time.sleep(2)
        entry = {
            "phase": phase, "atUtc": utc(),
            "secondsSinceApiStart": round(time.time() - self.api_started, 1),
            "containers": self.containers(), "memory": self.memory(),
            "openFds": self.open_fds(),
        }  # fmt: skip
        self.record.setdefault("health", []).append(entry)
        self.deaths(phase, entry)

        def fine(probe):
            return (
                probe["journeys"]["status"] == 200 and probe["readyz"]["status"] == 200
            )

        probe, attempts = self.probe(), 1
        while not fine(probe) and attempts < 4:
            time.sleep(3)
            probe, attempts = self.probe(), attempts + 1
        entry["probe"], entry["attempts"] = probe, attempts
        if fine(probe):
            return entry
        engine_ok = probe["engineDirect"]["status"] == 200
        entry["wedged"], entry["engineUnavailable"] = engine_ok, not engine_ok
        entry["apiLog"] = self.log_facts(phase)
        say(
            f"  !!! after {phase}: journeys {probe['journeys']}, readyz {probe['readyz']}, "
            f"engine direct {probe['engineDirect']}, open fds {entry['openFds']}: "
            + ("the API is WEDGED" if engine_ok else "the ENGINE does not answer")
        )
        label = self.src or ""
        if self.args.wedge_idle_seconds > 0 and label not in IDLE_MEASURED:
            # Once per source: does it come back by itself when left alone?
            IDLE_MEASURED.add(label)
            started, back = time.time(), None
            while time.time() - started < self.args.wedge_idle_seconds:
                time.sleep(5)
                probe = self.probe()
                if fine(probe):
                    back = round(time.time() - started, 1)
                    break
            entry["idle"] = {
                "waitedS": round(time.time() - started, 1), "recoveredAfterS": back,
                "openFdsAfter": self.open_fds(), "probeAfter": probe,
            }  # fmt: skip
            say(f"  left idle: {entry['idle']}")
        if not fine(probe):
            entry["restart"] = self.restart(
                f"{'wedged' if engine_ok else 'engine routes failing'} after {phase}"
            )
            entry["probeAfterRestart"] = self.probe()
        return entry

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
                "count": self.service_count(value), "classes": gen_classes({name: value}),
                "seed": self.args.seed, "probes": {},
            }  # fmt: skip
            self.generate(
                spec, timeout=self.args.service_count * self.args.timeout + 120
            )
        return round(time.time() - started, 1)

    def service_count(self, value: dict) -> int:
        """``--service-count``, but never more than the pool holds (a request repeated
        inside the unique pass is not unique); pools of a few fixed requests (status,
        health) are simply repeated."""
        with open(self.corpus / value["pool"], encoding="utf-8") as source:
            size = sum(1 for line in source if line.strip())
        return (
            min(self.args.service_count, size)
            if size >= 10
            else self.args.service_count
        )

    def service(self, classes: dict) -> dict:
        """Each class alone, one connection: every request once (``unique``: new to this API
        process, as real traffic mostly is), then the same requests again (``repeat``: what
        the API's own caches make of an exact repetition)."""
        out = {}
        for name, value in classes.items():
            count = self.service_count(value)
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
            self.ledger.service(value, count)
            unique, again = rows
            for row in rows:
                row["okShare"] = round(
                    row["statuses"].get("200", 0) / max(row["requests"], 1), 4
                )
            if unique["okShare"] < 1 or again["okShare"] < 1:
                out[name]["healthAfter"] = self.health(f"service/{name}")
            say(
                f"  service {name}: unique p50 {unique['clientMs'].get('p50')} ms, p95 "
                f"{unique['clientMs'].get('p95')} ms, CPU ms/request "
                f"{unique['cpuMsPerRequest']}, {unique['statuses']}; repeat p50 "
                f"{again['clientMs'].get('p50')} ms, CPU {again['cpuMsPerRequest'].get('task')}"
            )
        self.health("service")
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
            "classes": gen_classes(
                classes, 0, self.ledger.start(classes, rep), self.ledger.wrap_to(classes)
            ),
            "recoveryWatch": self.watch(args.recover_seconds),
        }  # fmt: skip
        timeout = (
            args.max_steps
            * (
                args.warmup
                + args.step_seconds
                + args.timeout
                + args.recover_seconds
                + 10
            )
            + 120
        )
        result = self.generate(spec, timeout=timeout)
        pool_use = self.ledger.record(classes, result)
        interruptions: list = []
        while result.get("stoppedBy") and len(interruptions) < 3:
            # The API stopped answering after a step. Check it (a wedged one is restarted
            # there) and continue the search between the last passing and that failing rate.
            say(f"  ladder {label} interrupted: {result['stoppedBy']}")
            check = self.health(f"{label} at {result['firstFailingRps']:.2f} rps")
            interruptions.append(
                {"stoppedBy": result["stoppedBy"], "afterSteps": len(result["steps"]),
                 "low": result["maxSustainableRps"], "high": result["firstFailingRps"],
                 "wedged": check.get("wedged"), "restarted": "restart" in check}
            )  # fmt: skip
            spec["cgroups"] = self.state["cgroups"]  # a restarted API has a new cgroup
            spec["classes"] = gen_classes(
                classes,
                0,
                self.ledger.start(classes, rep),
                self.ledger.wrap_to(classes),
            )
            more = self.generate(
                spec
                | {
                    "resume": {"low": result["maxSustainableRps"],
                               "high": result["firstFailingRps"]},
                    "maxSteps": max(1, args.max_steps - len(result["steps"])),
                },
                timeout=timeout,
            )  # fmt: skip
            pool_use = merge_pool_use(pool_use, self.ledger.record(classes, more))
            if more["maxSustainableRps"] == result["maxSustainableRps"]:
                more["atMax"] = result["atMax"]
            if not more["steps"]:
                more["valid"] = result["valid"]
            more["steps"] = result["steps"] + more["steps"]
            more["generatorInvalidSteps"] = (
                result["generatorInvalidSteps"] + more["generatorInvalidSteps"]
            )
            result = more
        result["interruptions"] = interruptions
        result["poolUse"] = pool_use
        self.health(label)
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
            f"valid={result['valid']}, {pool_use['taken']} requests, "
            f"{pool_use['replayedShare']:.1%} replayed"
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
            "classes": gen_classes(
                classes, 0, self.ledger.start(classes, rep), self.ledger.wrap_to(classes)
            ),
        } | extra  # fmt: skip
        result = self.generate(
            spec, timeout=seconds + args.warmup + args.timeout + 180, join=True
        )
        result["poolUse"] = self.ledger.record(classes, result)
        overall = result["overall"]
        say(
            f"  {label} at {rps:.1f} rps: p50 {overall['latencyMs'].get('p50')} p99 "
            f"{overall['latencyMs'].get('p99')} ms, statuses {overall['statuses']}, readyz "
            f"failures {result['probes'].get('readyz', {}).get('failures')}, healthz max "
            f"{result['probes'].get('healthz', {}).get('ms', {}).get('max')} ms, "
            f"{result['poolUse']['replayedShare']:.1%} replayed"
            + (
                f", recovery {recovery_text(result['recovery'])}"
                if "recovery" in result
                else ""
            )
        )
        result["memory"] = memory_summary(result, args.warmup, seconds)
        result["healthAfter"] = self.health(label)
        return result

    def memory_sweep(self, requests: Path) -> dict:
        """A request list played once on two connections against a fresh API process: does
        the API survive it inside its memory limit, and how does its memory move?"""
        gen = self.state["names"]["gen"]
        target = f"{CORPUS_IN_GEN}/{SWEEP_IN_GEN}"
        docker("exec", gen, "mkdir", "-p", target.rsplit("/", 1)[0])
        docker("cp", str(requests), f"{gen}:{target}")
        with open(requests, encoding="utf-8") as source:
            count = sum(1 for line in source if line.strip())
        self.restart("a fresh API process for the memory sweep")
        spec = {
            "mode": "closed", "label": "memory-sweep", "users": 2, "passes": 1, "count": count,
            "classes": {"memory_sweep": {"pool": target, "weight": 1.0}},
            "seed": self.args.seed, "probes": {}, "sampleIntervalS": 5,
        }  # fmt: skip
        started = time.time()
        result = self.generate(spec, timeout=count * self.args.timeout + 300)
        block = result["passes"][0]
        after = self.containers()
        out = {
            "requests": str(requests), "requestsSha256": sha256_file(requests),
            "count": count, "connections": 2, "seconds": round(time.time() - started, 1),
            "statuses": block["classes"]["memory_sweep"]["statuses"],
            "survived": bool(after["api"].get("running")) and not after["api"].get("oomKilled"),
            "apiContainerAfter": after["api"],
            "memory": memory_summary(block, 0.0, block["seconds"]),
            "latencyMs": block["classes"]["memory_sweep"]["latencyMs"],
        }  # fmt: skip
        say(
            f"  memory sweep: {count} requests, statuses {out['statuses']}, API survived="
            f"{out['survived']}, memory {out['memory'].get('api')}"
        )
        out["healthAfter"] = self.health("memory-sweep")
        return out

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
        self.health("golden")
        return result


def mib(value) -> float | None:
    return None if value is None else round(value / 2**20, 1)


def memory_summary(result: dict, start: float, seconds: float) -> dict:
    """Per container, from a phase's 5-second timeline: start, maximum and end of the
    anonymous memory (the cgroup's, and ``RssAnon`` of its largest process when the
    generator sees the host's process ids), file-backed resident memory, usage against the
    limit, and the growth rate over the last third of the window in MiB per hour."""
    resources = result.get("resources") or {}
    rows = [
        row
        for row in resources.get("timeline") or []
        if start <= row["t"] <= start + seconds
    ]
    out = {}
    groups = resources.get("groups") or {}
    for role in ("api", "motis", "photon"):
        # From the samples, not the window's end: a container killed inside the window has
        # no end reading, and its series up to the kill is exactly what is wanted.
        values = groups.get(role) or {}
        series = [(row["t"], row[role]) for row in rows if role in row]
        if not series:
            continue
        field = (
            "rssAnonBytes"
            if any(sample.get("rssAnonBytes") is not None for _, sample in series)
            else "anonBytes"
        )
        anon = [
            (t, sample[field]) for t, sample in series if sample.get(field) is not None
        ]
        tail = [(t, value) for t, value in anon if t >= start + seconds * 2 / 3]
        slope = None
        if len(tail) >= 3 and tail[-1][0] > tail[0][0]:
            mean_t = sum(t for t, _ in tail) / len(tail)
            mean_v = sum(value for _, value in tail) / len(tail)
            slope = sum((t - mean_t) * (value - mean_v) for t, value in tail) / sum(
                (t - mean_t) ** 2 for t, _ in tail
            )
        files = [
            s["rssFileBytes"] for _, s in series if s.get("rssFileBytes") is not None
        ]
        usage = [s["memBytes"] for _, s in series if s.get("memBytes") is not None]
        out[role] = {
            "anonSource": "process RssAnon" if field == "rssAnonBytes" else "cgroup anon (rss)",
            "samples": len(anon),
            "anonStartMiB": mib(anon[0][1]) if anon else None,
            "anonMaxMiB": mib(max(value for _, value in anon)) if anon else None,
            "anonEndMiB": mib(anon[-1][1]) if anon else None,
            "anonSlopeLastThirdMiBPerHour": None if slope is None
            else round(slope * 3600 / 2**20, 1),
            "slopeWindowSeconds": round(tail[-1][0] - tail[0][0], 1) if len(tail) >= 2 else None,
            "rssFileMaxMiB": mib(max(files)) if files else None,
            "usageMaxMiB": mib(max(usage)) if usage else None,
            "limitMiB": mib(values.get("limitBytes")),
            "limitHitsMax": max(
                (s["limitHits"] for _, s in series if s.get("limitHits") is not None),
                default=None,
            ),
            "limitHits": values.get("limitHits"), "oomKills": values.get("oomKills"),
        }  # fmt: skip
    return out


def recovery_text(recovery: dict | None) -> str | None:
    if not recovery:
        return None
    if recovery["recovered"]:
        return f"{recovery['recoveredAfterS']} s"
    return f"never within {recovery['limitS']:.0f} s"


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
        # A pool shorter than what a ladder sends is repeated. Against a server that caches
        # answers, repeated requests are cheaper than real traffic: such a rate is an upper
        # bound for the mix as real clients send it, and needs a larger corpus to be exact.
        wraps: dict[str, int] = {}
        for result in results:
            total: dict[str, int] = {}
            sizes = result.get("pools") or {}
            for step in result["steps"]:
                for cls, block in step.get("classes", {}).items():
                    if (sizes.get(cls) or {}).get("items", 10) < 10:
                        continue  # a pool of a few fixed requests (status) always repeats
                    total[cls] = total.get(cls, 0) + (block.get("poolWraps") or 0)
            for cls, count in total.items():
                wraps[cls] = max(wraps.get(cls, 0), count)
        uses = [result["poolUse"] for result in results if result.get("poolUse")]
        if uses:
            # Exact: the share of a ladder's requests its API process had been sent before.
            item["replayedShareByRepetition"] = [use["replayedShare"] for use in uses]
            item["replayedShareMax"] = max(item["replayedShareByRepetition"])
            item["requestsTakenMax"] = max(use["taken"] for use in uses)
            worst: dict[str, float] = {}
            for use in uses:
                for cls, block in use["classes"].items():
                    if block["replayed"]:
                        share = round(block["replayed"] / max(block["taken"], 1), 4)
                        worst[cls] = max(worst.get(cls, 0.0), share)
            item["replayedShareByClassMax"] = worst
            item["poolNeededByClassMax"] = {
                cls: max(
                    use["classes"][cls]["taken"]
                    for use in uses
                    if cls in use["classes"]
                )
                for cls in sorted({c for use in uses for c in use["classes"]})
            }
            item["requestsRepeated"] = item["replayedShareMax"] > REPLAY_NOTED
            # False: the generator stopped elsewhere in a pool than the count predicts
            item["replayCountExact"] = not any(
                use.get("ledgerDisagreesWithGenerator") for use in uses
            )
        else:  # evidence written before the ledger: end-of-file crossings only
            item["poolWrapsMax"] = {cls: count for cls, count in wraps.items() if count}
            item["requestsRepeated"] = bool(item["poolWrapsMax"])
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
                if row.get("okShare", 1) < 1 or name == "hubs":
                    bucket.setdefault(f"{label} answered 200 share", []).append(
                        row.get("okShare")
                    )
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
    # Recovery: seconds from the end of the overload schedule to the first journey answered.
    recoveries = [
        (rep["rep"], rep["phases"]["overload"]["150%"].get("recovery"))
        for rep in reps
        if "150%" in rep["phases"].get("overload", {})
    ]
    out["recoveryAfterOverload"] = {
        "byRepetition": {f"rep{number}": recovery_text(item) for number, item in recoveries},
        "seconds": spread(
            [item["recoveredAfterS"] if item and item["recovered"] else None
             for _, item in recoveries]
        ),
        "never": sum(1 for _, item in recoveries if item and not item["recovered"]),
        "definition": "end of the 150% schedule to the first journey request answered 200 "
        "(one attempt a second, 3 s timeout each; queued requests are not cancelled)",
    }  # fmt: skip
    checks = [(rep["rep"], item) for rep in reps for item in rep.get("health", [])]
    out["health"] = {
        "checks": len(checks),
        "wedges": [
            {
                "rep": number, "phase": item["phase"],
                "secondsSinceApiStart": item["secondsSinceApiStart"],
                "openFds": item["openFds"], "probe": item["probe"],
                "requestsLogged": item.get("apiLog", {}).get("requestsLogged"),
                "requestsLoggedUntilLastEngineRoute200": item.get("apiLog", {}).get(
                    "requestsLoggedUntilLastEngineRoute200"
                ),
                "idle": item.get("idle"), "restarted": "restart" in item,
                "logFile": item.get("apiLog", {}).get("logFile"),
            }
            for number, item in checks if item.get("wedged")
        ],
        "engineUnavailable": [
            {"rep": number, "phase": item["phase"], "probe": item["probe"]}
            for number, item in checks if item.get("engineUnavailable")
        ],
        "restarts": [
            {"rep": rep["rep"]} | item for rep in reps for item in rep.get("restarts", [])
        ],
        "openFdsMax": max(
            ((item.get("openFds") or {}).get("fds", 0) for _, item in checks), default=None
        ),
        "openFdsByPhase": {
            f"rep{rep['rep']}": [
                [item["phase"], (item.get("openFds") or {}).get("fds"),
                 (item.get("openFds") or {}).get("sockets")]
                for item in rep.get("health", [])
            ]
            for rep in reps
        },
    }  # fmt: skip
    # Memory: each container's high-water. ``usagePeak`` is the cgroup's own lifetime
    # maximum (it counts page cache, which the kernel can drop); ``anonPeak`` is the
    # highest anonymous memory seen in any sample or phase boundary (cannot be dropped).
    water: dict[str, dict] = {}
    for rep in reps:
        samples = [item.get("memory") or {} for item in rep.get("health", [])]
        for result in _phase_results(rep["phases"]):
            groups = (result.get("resources") or {}).get("groups") or {}
            samples.append(
                {
                    role: {
                        "memPeakBytes": values.get("memLifetimePeakBytes"),
                        "anonBytes": values.get("anonPhasePeakBytes")
                        or values.get("anonEndBytes"),
                        "limitBytes": values.get("limitBytes"),
                        "process": {
                            "rssAnonBytes": values.get("processRssAnonPeakBytes")
                        },
                    }
                    for role, values in groups.items()
                }
            )
        sweep = (rep["phases"].get("memory-sweep") or {}).get("memory") or {}
        samples.append(
            {
                role: {
                    "anonBytes": (values.get("anonMaxMiB") or 0) * 2**20,
                    "memPeakBytes": (values.get("usageMaxMiB") or 0) * 2**20,
                }
                for role, values in sweep.items()
            }
        )
        for sample in samples:
            for role, values in sample.items():
                if role not in ("api", "motis", "photon"):
                    continue
                item = water.setdefault(
                    role, {"usagePeak": 0, "anonPeak": 0, "rssAnonPeak": 0}
                )
                item["usagePeak"] = max(
                    item["usagePeak"], values.get("memPeakBytes") or 0
                )
                item["anonPeak"] = max(item["anonPeak"], values.get("anonBytes") or 0)
                item["rssAnonPeak"] = max(
                    item["rssAnonPeak"],
                    (values.get("process") or {}).get("rssAnonBytes") or 0,
                )
                item["limit"] = values.get("limitBytes") or item.get("limit")
                item["limitHits"] = max(
                    item.get("limitHits") or 0, values.get("limitHits") or 0
                )
    out["memoryHighWater"] = {
        role: {
            "limitMiB": mib(item.get("limit")), "usagePeakMiB": mib(item["usagePeak"]),
            "anonPeakMiB": mib(item["anonPeak"]),
            "processRssAnonPeakMiB": mib(item["rssAnonPeak"]) if item["rssAnonPeak"] else None,
            "anonPeakShareOfLimit": round(item["anonPeak"] / item["limit"], 3)
            if item.get("limit") else None,
            "timesUsageReachedLimit": item.get("limitHits"),
        }
        for role, item in water.items()
    }  # fmt: skip
    out["kills"] = [
        {"rep": rep["rep"]} | item for rep in reps for item in rep.get("kills", [])
    ]
    out["oomKills"] = sum(1 for item in out["kills"] if item.get("oomKilled"))
    out["memorySweep"] = {
        f"rep{rep['rep']}": {
            key: rep["phases"]["memory-sweep"].get(key)
            for key in ("count", "statuses", "survived", "seconds", "memory")
        }
        for rep in reps if "memory-sweep" in rep["phases"]
    }  # fmt: skip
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


def _phase_results(phases: dict):
    """Every generator result of a repetition that carries a ``resources`` block."""
    for kind in ("ladder", "classes"):
        for result in phases.get(kind, {}).values():
            yield from result.get("steps", [])
    for kind in ("soak", "overload"):
        yield from phases.get(kind, {}).values()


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
        "memory": result.get("memory"),
        "replayedShare": (result.get("poolUse") or {}).get("replayedShare"),
        "recovery": recovery_text(result.get("recovery")),
        "wedgedAfter": bool((result.get("healthAfter") or {}).get("wedged")),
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
    parser.add_argument("--src", help="services/api/src of source A (on --image)")
    parser.add_argument("--tree", help="repository checkout or perf_stack.py export of "
                        "source A: its own image is built from its Dockerfile and lock")  # fmt: skip
    parser.add_argument("--tree-b", help="the same for source B")
    parser.add_argument("--label-b")
    parser.add_argument("--src-b", help="source B, interleaved with A")
    parser.add_argument("--corpus", default="C:/ot/perf/harness/corpus/v2")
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
    parser.add_argument("--phases", default=",".join(DEFAULT_PHASES),
                        help=f"of {','.join(ALL_PHASES)}")  # fmt: skip
    parser.add_argument("--mixes", default="session,session@pools-repeat")
    parser.add_argument("--ladder-classes", default=DEFAULT_LADDER_CLASSES)
    parser.add_argument("--once-reps", type=int, default=1,
                        help="repetitions that also run classes, soak and overload")  # fmt: skip
    parser.add_argument("--overload-reps", type=int,
                        help="repetitions that run overload and its recovery (default: "
                        "--once-reps); give --reps to pair recovery in every repetition")  # fmt: skip
    parser.add_argument("--service-count", type=int, default=150)
    parser.add_argument("--step-seconds", type=float, default=30)
    parser.add_argument("--warmup", type=float, default=5)
    parser.add_argument("--soak-seconds", type=float, default=180,
                        help="per level; a memory verdict needs 2700 or more")  # fmt: skip
    parser.add_argument("--soak-levels", default="50,80",
                        help="percent of the first mix's maximum sustainable rate")  # fmt: skip
    parser.add_argument("--memory-sweep-requests", default="C:/ot/perf/mem/hubs400.jsonl",
                        help="request list of the optional memory-sweep phase")  # fmt: skip
    parser.add_argument("--overload-seconds", type=float, default=60)
    parser.add_argument("--recover-seconds", type=float, default=30,
                        help="ladder: wait this long for a journey to be answered again "
                        "after a step before calling the API stuck")  # fmt: skip
    parser.add_argument("--overload-recover-seconds", type=float, default=120)
    parser.add_argument("--wedge-idle-seconds", type=float, default=60,
                        help="once per source: leave a wedged API alone this long to see "
                        "whether it recovers by itself, before restarting it (0: no)")  # fmt: skip
    parser.add_argument("--hubs", action=argparse.BooleanOptionalAction, default=True,
                        help=f"the busiest-stop boards ({HUBS_POOL}) as class 'hubs'")  # fmt: skip
    parser.add_argument("--start-rps", type=float, default=8)
    parser.add_argument("--resolution", type=float, default=0.1)
    parser.add_argument("--max-steps", type=int, default=14)
    parser.add_argument(
        "--slo-quantile", default="p95", choices=["p50", "p90", "p95", "p99"]
    )
    parser.add_argument("--slo-groups", default="engine=journeys*+nearby+departures+hubs,light=*",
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
    if bool(args.src) == bool(args.tree) or (args.src_b and args.tree_b):
        raise SystemExit(
            "give each source as --src (on --image) or as --tree, not both"
        )
    if bool(args.src_b or args.tree_b) != bool(args.label_b):
        raise SystemExit("--src-b or --tree-b and --label-b go together")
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
    # The boards at the busiest stops: a class of its own, run last in each repetition on a
    # freshly started API (the baseline times out on most of them, which must not colour
    # the other phases, and what the other phases left behind must not colour this one).
    hubs = None
    if args.hubs and (corpus / HUBS_POOL).is_file():
        hubs = {"hubs": {"pool": HUBS_POOL, "weight": 1.0}}
    elif args.hubs:
        say(f"no {HUBS_POOL} in the corpus (corpus.py hubs): the hubs class is skipped")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    sides = [{"label": args.label, "src": args.src, "tree": args.tree}]
    if args.label_b:
        sides.append({"label": args.label_b, "src": args.src_b, "tree": args.tree_b})
    for side in sides:
        # A source given as a tree runs in the image built from that tree's own Dockerfile
        # and lock (dependencies and image environment included); one given as --src runs
        # on --image with only its Python source replaced.
        if side["tree"]:
            side["image"] = perf_stack.build_tree_image(Path(side["tree"]))
            side["src"] = str(Path(side["tree"]) / "services" / "api" / "src")
            say(f"{side['label']}: image {side['image']['image']} (built now: "
                f"{side['image']['built']}), env {side['image']['envOfInterest']}, "
                f"packages {side['image'].get('packages')}")  # fmt: skip
        else:
            side["image"] = perf_stack.image_facts(args.image) | {"tree": None}
    args.image = sides[0]["image"]["image"]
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
            "stack": args.stack, "src": sides[0]["src"], "cpuset": args.cpu,
            "gen_cpuset": args.gen_cpus or perf_stack.default_gen_cpus(cpus),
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
            # The image this source runs in: built from its own tree (``tree`` set) or the
            # shared ``--image`` with only the source replaced (``tree`` null).
            "image": side["image"],
            "session": stamp,
            "reps": [],
        }  # fmt: skip

    if "service" in phases:
        say("pre-warm: the service requests once through the running API (discarded)")
        seconds = Runner(args, state).prewarm(single | (hubs or {}))
        for side in sides:
            side["evidence"]["prewarmSeconds"] = seconds

    aborted = None
    try:
        for rep in range(1, args.reps + 1):
            # A,B then B,A then A,B ...: whichever source goes first meets colder engines, so
            # the order alternates; requests and seed are the same for both within a repetition.
            for side in sides if rep % 2 else sides[::-1]:
                say(f"=== {side['label']} repetition {rep}/{args.reps}")
                state = perf_stack.api_swap(
                    args.stack,
                    side["src"],
                    verify=args.startup_sequence and rep == 1,
                    base_image=side["image"]["image"],
                )
                evidence = side["evidence"]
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
                runner = Runner(
                    args,
                    state,
                    side["src"],
                    record,
                    out / f"{side['label']}-{stamp}-apilog",
                )
                evidence["slo"] = runner.slo()
                record["apiContainer"] = runner.api_container()
                record["containersAtStart"] = runner.containers()
                record["memoryAtStart"] = runner.memory()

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
                            f"mix/{mix['name']}",
                            mix["classes"],
                            args.start_rps,
                            1.5,
                            rep,
                        )
                        checkpoint()
                once = rep <= args.once_reps
                if "classes" in phases and once:
                    done["classes"] = {}
                    for name in [
                        item for item in args.ladder_classes.split(",") if item
                    ]:
                        if name == "hubs":
                            continue  # in the hub block below
                        start = 2 if name.startswith("journeys") else 10
                        done["classes"][name] = runner.ladder(
                            f"class/{name}", {name: single[name]}, start, 2.0, rep
                        )
                        checkpoint()
                primary = (
                    done.get("ladder", {}).get(mixes[0]["name"]) if mixes else None
                )
                peak = primary["maxSustainableRps"] if primary else 0
                over = rep <= (args.overload_reps or args.once_reps)
                if peak > 0 and (once or over):
                    done["fixedRateBasis"] = {
                        "mix": mixes[0]["name"], "maxSustainableRps": peak,
                        "ladderUsable": primary["valid"] and primary["bracketResolved"],
                    }  # fmt: skip
                    classes = mixes[0]["classes"]
                    if "soak" in phases and once:
                        done["soak"] = {
                            f"{share:g}%": runner.fixed(
                                f"soak/{share:g}%",
                                classes,
                                peak * share / 100,
                                args.soak_seconds,
                                rep,
                            )
                            for share in [
                                float(x) for x in args.soak_levels.split(",") if x
                            ]
                        }
                        checkpoint()
                    if "overload" in phases and over:
                        # Overload is last of the ordinary phases: it is the one most likely to
                        # leave the API damaged. Its end starts the recovery watch; the health
                        # check after it restarts a wedged API before the 50% run.
                        done["overload"] = {
                            "150%": runner.fixed(
                                "overload/150%", classes, peak * 1.5, args.overload_seconds, rep,
                                sliceS=10,
                                recoveryWatch=runner.watch(args.overload_recover_seconds, 5.0),
                            )
                        }  # fmt: skip
                        checkpoint()
                        done["overload"]["recovery50%"] = runner.fixed(
                            "overload/recovery",
                            classes,
                            peak * 0.5,
                            30,
                            rep,
                            warmupS=0,
                            sliceS=5,
                        )
                        checkpoint()
                if hubs and ("service" in phases or ("classes" in phases and once)):
                    runner.restart("a fresh API process for the hub block")
                    if "service" in phases:
                        done.setdefault("service", {}).update(runner.service(hubs))
                        checkpoint()
                    if (
                        "classes" in phases
                        and once
                        and "hubs" in args.ladder_classes.split(",")
                    ):
                        done.setdefault("classes", {})["hubs"] = runner.ladder(
                            "class/hubs", hubs, 1, 2.0, rep
                        )
                        checkpoint()
                if "memory-sweep" in phases and once:
                    done["memory-sweep"] = runner.memory_sweep(
                        Path(args.memory_sweep_requests)
                    )
                    checkpoint()
                record["calibration"].append(
                    perf_stack.calibrate(runner.state["config"]["cpuset"], args.image)
                )
                record["finishedUtc"] = utc()
                checkpoint()
    except EngineDied as exc:
        # Nothing more can be measured on this stack; what was measured is still written.
        aborted = str(exc)
        say(f"ABORTED: {aborted}")

    for side in sides:
        evidence = side["evidence"]
        evidence["finishedUtc"] = utc()
        evidence["aborted"] = aborted
        evidence["summary"] = summarize(evidence)
        with open(side["path"], "x", encoding="utf-8", newline="\n") as sink:
            json.dump(evidence, sink, indent=1, ensure_ascii=False)
        side["partial"].unlink(missing_ok=True)
        say(f"evidence: {side['path']}")
        print(json.dumps(evidence["summary"].get("maxSustainableRps"), indent=1))
        if evidence["summary"].get("concurrentUsers"):
            print(json.dumps(evidence["summary"]["concurrentUsers"], indent=1))
    if not args.keep_stack and not aborted:
        perf_stack.stack_down(args.stack, volumes=False, images=False)
    if len(sides) > 1:
        import perf_compare

        perf_compare.report([side["path"] for side in sides])
    return 3 if aborted else 0


if __name__ == "__main__":
    sys.exit(main())
