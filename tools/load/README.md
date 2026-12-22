# Load and performance tools

Two generations of tooling live here. The **local performance harness** (first section) is
what baseline-against-candidate server measurements use. The k6 scenarios below it were
prepared earlier for an authorized remote origin and were never run; they are kept, and are
superseded for local measurement.

## Local performance harness

Measurement tooling only: nothing here is part of a product image, acceptance evidence or
a Fargate test. It measures one production-shaped task on this machine: MOTIS, Photon and
the API with the task definition's commands, users, read-only roots and memory limits
(1280 / 768 / 512 MiB), all three pinned to **one** CPU, the load generator on other CPUs.
Each tool's module docstring is its reference; this is the map.

| Tool | Purpose |
| --- | --- |
| `perf_stack.py` | Start/stop the stack (`up`, `api` to swap only the API source on warm engines, `down`, `status`, `calibrate`). Shapes: `--cpu 2` (1 vCPU), `--cpu 2,3` (2 vCPU), `--cpu 2 --cpu-quota 0.5` (half a CPU as a task-wide quota on a parent cgroup). Each source tree is baked into its own image in the production layout; no bind mounts on `sys.path`. |
| `corpus.py` | Deterministic request corpus from a generation: `golden.jsonl` (identity), per-class load pools, repeat-heavy pools, mixes. |
| `mix-session.json` | The primary load mix, derived from the web client's request pattern (assumptions, labelled as such in the evidence). |
| `perf_load.py` | Open-loop generator (latency from the scheduled send time), rate ladder to the maximum sustainable rate under an SLO, closed loop; per-container CPU and memory from cgroups; plays the load balancer (`/readyz` every 10 s, 2 s timeout) and probes `/healthz` each second. `selftest` proves its own headroom. |
| `perf_run.py` | One command: source A (and B, interleaved A,B,A,B) x repetitions x phases; one new JSON evidence file per source. |
| `perf_compare.py` | Before/after table with ratios; marks differences that are within run-to-run noise. |
| `perf_floor.py` | Engine floor: replays the exact engine calls the API makes against the engines alone; full stack / engines alone = API overhead. `compare` checks two sources send the engines the same calls. |
| `golden.py` | Identity gate: record and diff responses byte for byte (ordered headers, request-id contract, connection behaviour, gzip encoding facts; `--order`, `--repeat`, `--concurrency`). |
| `corpus_edge.py` | Edge-case request list for the identity gate (encodings, query normalization, body boundaries, protocol surface). |
| `golden_clocks.py` | The identity gate at several application clocks (current, aging, stale, expired, outside coverage), restart per clock or one process stepped through them (`OT_PERF_NOW_FILE`). |
| `proto_probe.py` | Raw-socket protocol probes (malformed and unusual HTTP) and a byte comparison of two origins. |
| `engine_proxy.py` | Engine-boundary proxy: record engine calls, inject faults, replay. |
| `perf_dev.py`, `perf_app.py`, `perf_probe.py` | Shared development stack (bind-mounted source: fine for identity, not for timing), pinned/stepping clock app factory, structural probe. |

Typical session (Git Bash, repository root; Python through the API project's environment):

```sh
PY="uv run --project services/api --locked python"
G=C:/ot/generations/20261114           # prepared generation (read-only)
C=C:/ot/perf/harness/corpus/v2         # request corpus
E=C:/ot/perf/harness/evidence          # evidence directory (files are never overwritten)

# once per generation: the request corpus, validated against baseline APIs that nothing
# else uses (here three private one-CPU stacks of the baseline tree; --pool-scale 0.5 took
# about an hour with three, 0.05 a few minutes with one). The guard looks at the baselines
# after every 100 validated units per instance and restarts and re-validates on a wedge or kill.
for n in 2 3 4; do $PY tools/load/perf_stack.py up --stack hc$n --cpu $n --gen-cpus 7 \
    --port-base 87${n}0 --image <baseline tree image> --src $B/services/api/src \
    --api-memory 1g --allow-shared-cpu; done
$PY tools/load/corpus.py build --generation $G --out $C --pool-scale 0.5 --max-workers 2 \
    --api http://127.0.0.1:8720,http://127.0.0.1:8730,http://127.0.0.1:8740 \
    --guard-every 100 --guard-container ot-perf-hc2-api,ot-perf-hc3-api,ot-perf-hc4-api \
    --guard-restart "docker restart ot-perf-hc2-api ot-perf-hc3-api ot-perf-hc4-api"
# the stop-screen board at the 100 busiest stops as a class of its own (no API needed)
$PY tools/load/corpus.py hubs --generation $G --out $C/pools-hubs/hubs.jsonl

# a source is a tree: a checkout, or the image inputs of a commit exported once
B=C:/ot/perf/harness/trees/c925b2a     # baseline
$PY tools/load/perf_stack.py export --commit c925b2a --out $B

# baseline alone, all phases, three repetitions
$PY tools/load/perf_run.py --label base --tree $B --corpus $C --out $E --cpu 2 --gen-cpus 4-5

# baseline against a candidate (this checkout), interleaved on the same warm engines;
# --overload-reps 5 repeats overload and its recovery in every repetition so they pair
# (class ladders, soak and the hub ladder stay in the first --once-reps repetitions)
$PY tools/load/perf_run.py --label base --tree $B --label-b cand --tree-b . \
    --corpus $C --out $E --cpu 2 --gen-cpus 4-5 --reps 5 --overload-reps 5
# a stack left by --keep-stack is used again with --reuse-stack, or removed first:
$PY tools/load/perf_stack.py down --stack h1 --volumes --images

# memory: a soak long enough to mean something (45 minutes or more per source, on pools
# that do not repeat within it), and the sweep of heavy pages against a fresh API
$PY tools/load/perf_run.py --label base --tree $B --corpus $C --out $E \
    --reps 1 --phases ladder,soak,memory-sweep --mixes session --soak-seconds 2700 --soak-levels 80 \
    --memory-sweep-requests C:/ot/perf/mem/hubs400.jsonl

# the comparison table (perf_run prints it too when given two sources)
$PY tools/load/perf_compare.py $E/base-<UTC>.json $E/cand-<UTC>.json

# engine floor and ceiling on a running stack (perf_run --keep-stack, or perf_stack.py up):
# per class and for the session mix, the engines alone against the full stack
$PY tools/load/perf_floor.py run --stack h1 --tree $B --corpus $C --out $E --ladder --mix session

# identity gate: golden corpus, edge corpus, clocks, protocol
python tools/load/golden.py record --base-url http://127.0.0.1:8600 --requests $C/golden.jsonl --output base.jsonl
python tools/load/golden.py diff base.jsonl cand.jsonl
python tools/load/corpus_edge.py --api http://127.0.0.1:8600 --output edge.jsonl
python tools/load/golden_clocks.py --src-a <baseline>/services/api/src --src-b <candidate>/services/api/src \
    --requests $C/golden.jsonl --out C:/ot/perf/harness/clocks/<name> [--stepping | --stack h1]
python tools/load/proto_probe.py diff http://127.0.0.1:8600 http://127.0.0.1:8621
```

Each source runs in **its own image**: `--tree DIR` builds `DIR/services/api/Dockerfile`
with `DIR/services/api/uv.lock` and `DIR/apps/web` exactly as production does (tag
`ot-perf-tree:<commit12>-<hash of every build input>`, reused when it exists), then adds
only the harness's clock shim on top. Two sources that differ in a dependency (an event
loop package) or an image variable (`UVICORN_*`, `MALLOC_*`) are therefore each measured
with their own. The evidence records per source the image id, its environment and the
versions of uvicorn, uvloop, httptools, h11, httpx, httpcore, anyio, starlette, fastapi,
pydantic (`image`), and per repetition the running container's resolved environment and
whether uvloop is loaded in the server process (`reps[*].apiContainer`);
`perf_compare.py` prints them and says when they differ. `--src DIR` (only the Python
package replaced on a shared `--image`) remains for quick checks of source-only changes
and is flagged in the comparison.

Reading an evidence file (`kind: ot-perf-evidence`): `summary.maxSustainableRps` has, per
mix and per class, the median over repetitions with `min`, `max` and `spreadPct`, the rate
at which the load-balancer check never failed twice in a row, and CPU milliseconds per
request per container at that rate; `summary.service` has the single-connection service
table (`unique`: each request once, new to that API process; `repeat`: the same requests
again, which is where an API-side cache shows; for `hubs`, the boards at the busiest stops,
also the share answered 200); `summary.fixedRate` the soak, overload and recovery runs;
`summary.recoveryAfterOverload` the seconds from the end of the 150% schedule until a
journey is answered again (or "never within 120 s"); `summary.health` every case of a
wedged API (engine routes failing while the engine answers directly: phase, seconds and
requests since its start, open descriptors, whether 60 idle seconds brought it back, the
saved API log), every API restart with its reason, and the API's open descriptors after
each phase; `summary.memoryHighWater` each container's high-water against its limit (the
cgroup's own usage peak, which counts droppable page cache, and the peak of anonymous
memory, which cannot be dropped) and how often usage reached the limit; `summary.kills`
every container found dead after a phase (`oomKilled`, exit code, phase, seconds alive;
the API is restarted and the run continues); each soak's `memory` block the API process's
`RssAnon` at start, maximum and end with its slope over the last third in MiB per hour;
`summary.memorySweep` whether the API survived the optional sweep;
`summary.concurrentUsers` applies the client-derived **model** to the measured rate
(a model, not a measurement); `reps[*].phases` holds every step's raw summary. A file with
`"shakedown": true` is a tool check, not a result.

An engine-floor file (`kind: ot-perf-engine-floor`) has per class `engineAlone`,
`fullStack` (first pass after a restart: nothing cached), `fullStackRepeat` and `ratios`;
with `--mix`, `sessionMix.ceilingSessionRps` is the session rate at which the engines
alone reach their limit on this task shape: the ceiling for any API change that sends the
engines the same calls (one that sends fewer or cheaper calls can pass it). A floor ladder over
a pool smaller than what its steps send repeats requests (`poolWraps` counts the times
the end of the pool was passed); for a class the API caches, such as place searches, its
full-stack rate is then the rate of cache hits.

Order within a repetition: golden, service table, mix ladders, class ladders, soak,
overload (last of these: the phase most likely to damage the API), then the hub block on
a freshly started API. After every phase one journey, `/readyz` and a direct engine
request are sent; a ladder also waits after each step until a journey is answered again.
An API that stays dead is recorded as wedged, restarted, and the ladder continues between
the last passing and the failing rate: no phase silently measures a dead process.

Validity and noise, enforced or recorded by the tools:

- The generator reports its own scheduling lag for every step; a step it could not drive
  on schedule is marked invalid and never counts as passing.
- `perf_stack.py` refuses to start when another container is pinned to the measurement or
  generator CPUs; each step records what else ran on the measurement CPU
  (`measurementCpus.unattributedShare`).
- A CPU micro-benchmark runs on the measurement CPU before and after every repetition.
- Two sources of one `perf_run.py` session get the same requests and seed in each
  repetition and are compared pairwise; `perf_compare.py` says `distinct` only when every
  pair moves the same way by more than the noise threshold, and prints the chance of that
  happening by luck (25% with three repetitions, 6% with five). Repetitions differ in
  their requests on purpose, so the spread over repetitions is workload variation plus
  machine noise, not machine noise alone.
- Docker Desktop runs in a virtual machine whose CPUs the Windows host schedules: pauses
  of tens of milliseconds happen and cannot be pinned away. They bound how stable p99 and
  maxima can be; medians, p95 and CPU per request are the stable numbers.
- CPU pairs. The VM's kernel reports its CPUs as pairs sharing a core (0-1, 2-3, 4-5, ...;
  `host.cpuTopology` in every evidence file). The generator's default cpuset is the next
  whole pair after the measured one, and `up` refuses a generator or a foreign container
  on the other CPU of the measured pair (`reps[*].neighbours` records both), so that CPU
  stays idle: `--cpu 2 --gen-cpus 4-5` leaves 3 free. On this host that pairing is
  nominal: Hyper-V runs the root scheduler here (`host.hypervisorScheduler`, type 4), so
  Windows places each virtual CPU on any host CPU, and `perf_stack.py siblings --cpu 2
  --others 3,4,7` measured the timed loop on CPU 2 no slower with CPU 3 busy than with
  CPU 4 or 7 busy (all within the 5% the loop varies by itself). Pinning inside the VM
  therefore cannot reserve a physical core; what protects a run is a host with far fewer
  busy threads than cores, and the calibration loop before every repetition, which shows
  a slow or shared core as a longer loop time.
- Replayed requests. Every pool is read in file order. The first ladder of an API process
  starts behind the service requests, moved on by the repetition's share of the rest of
  the pool (the same place for both sources of a pair); every later phase starts each
  class at its longest stretch of requests that process has not been sent, and reading
  passes over the service requests at the end of a pool. Each ladder and fixed-rate result
  has `poolUse`: per class the requests taken and how many of them that API process had
  already been sent since it started (`replayed`: exact, by file line, so a plan sent in
  the mix counts for the journeys ladder too; `replayCountExact` is false if the
  generator stopped elsewhere than the count predicts). Against a server that caches
  answers, replayed requests are cheaper than real traffic, so a run with a noticeable
  `replayedShare` is an upper bound; the summary flags ladders above 1%
  (`requestsRepeated`, `replayedShareMax`, `poolNeededByClassMax`: the requests of each
  class that ladder took) and `perf_compare.py` lists them with fixed-rate runs. A pool is
  used up by everything one API process is sent in a repetition, not by one ladder: class
  ladders of light endpoints send far more requests than any pool holds and are cache-hit
  rates by nature, a long soak reads every pool several times, and the hub ladder replays
  the 100 hub boards the service pass has just read.
- Corpus v1 (`--pool-scale 0.05`) and v2 (0.5) are different workloads, not a prefix of
  one another: v1 was validated on a baseline that could not answer 91 of the 100 busiest
  stops' boards in time and so has almost no board of a busy stop (0.7% of boards from
  the busiest stratum instead of the intended 35%); v2 has 29.7%. Rates measured on the
  two are not comparable.
- Latency does not warn of memory exhaustion: a process can answer at a flat latency until
  the kernel kills it. A memory statement needs the long soak or the sweep above; the
  default three-minute soaks only show that the series is being recorded. The 5% corpus
  repeats its requests within minutes, which understates growth that depends on distinct
  requests.
- This is one machine, one CPU model and a loopback network: ratios between two sources
  transfer to production, absolute rates do not without a run there.

## Scheduled k6 scenarios (earlier; prepared, not run; superseded for local measurement)

**Prepared, not run.** Use installed **k6 1.x** (legacy end-of-test JSON summary)
and Python 3.11+ for the offline join. These files do not install packages, fetch
feeds, build graphs or start the API. Run only against an authorized test origin.
[Operations](../../docs/operations.md) and [AWS drafts](../../deploy/aws/README.md)
describe the prerequisites.

Copy `fixtures.example.json` to an operator-owned file; replace every `REPLACE_` for
selected scenarios. Use offset-bearing times inside coverage, actual `mot:stop:` IDs
and dated trip refs returned by that generation's departures. Use curated public/
synthetic locations, never passenger history. Add long, short, arrive-by, valid no-route
and overnight journeys; Hebrew/English category and ambiguous searches; several stops
and trips. Preserve fixture SHA-256 and generation metadata. The example is a format
template, not a representative acceptance corpus.

From the repository root, in a POSIX shell:

```sh
RUN=/absolute/path/to/new-load-evidence
mkdir -p "$RUN"   # choose a new directory for every run
k6 version
k6 run -e BASE_URL=https://authorized-preview.example \
  -e FIXTURES=/absolute/path/to/completed-fixtures.json \
  -e SCENARIO=journeys -e JOURNEYS_RPM=60 -e DURATION=1m \
  -e CORRELATE=1 --log-format raw --log-output "file=$RUN/client.log" \
  --summary-export "$RUN/k6-summary.json" tools/load/scenarios.js
```

All four endpoints together use `SCENARIO=all` (default). Defaults offer 10 RPS:
30% journeys / 30% places / 25% departures / 15% trips. The design's proposed M7 mix
uses references/status for the final 15%; trips cover the requested endpoint here
and **do not replace that acceptance mix**. Each iteration sends one request, with no
retries or discovery traffic. For 50 RPS over 15 minutes:

```sh
k6 run -e BASE_URL="$BASE_URL" -e FIXTURES="$FIXTURES" -e DURATION=15m \
  -e JOURNEYS_RPM=900 -e PLACES_RPM=900 -e DEPARTURES_RPM=750 -e TRIPS_RPM=450 \
  -e CORRELATE=1 --log-format raw --log-output "file=$RUN/client.log" \
  --summary-export "$RUN/k6-summary.json" tools/load/scenarios.js
```

Use separate directories with `DURATION=30m` for soak; separate cold/warm and rollout
runs. Select `journeys`, `places`, `departures` or `trips` individually with `SCENARIO`.
`VUS_PER_SCENARIO`/`MAX_VUS_PER_SCENARIO` default to 10/50; record changes and generator
CPU. Arrival-rate pacing keeps offered traffic independent of slowdown; dropped
iterations fail. `TIMEOUT` defaults to 5s; `AUTH_TOKEN` is optional (environment only).
Never enable HTTP debug output: it can reveal coordinates, queries or tokens.

Console/summary JSON give per-endpoint client p50/p95 via `client_round_trip_ms`,
failure rate, partial search rate and dropped iterations. Tagged `response_status`
samples separate 429/503/504 in a raw output stream; add `--out json=$RUN/metrics.json`
when status breakdown is needed. Default thresholds are client p95 <400 ms and
<0.5% failed responses per endpoint; `MAX_CLIENT_P95_MS` is adjustable. Fast errors
remain in latency samples and fail the error threshold. Valid empty/no-route results
are success; partial search is counted separately. Envelope checks are not H3/H4,
category completeness, trip parity or mixed-generation acceptance.

### Separate server timing

The current API logs sanitized `request_id`, route template, status and `duration_ms`;
it has **no Server-Timing header**. Export those application logs only to
`$RUN/server.log` (plain lines or JSONL with `message`). Keep access logging disabled.
`CORRELATE=1` records only IDs, bounded endpoint names, status and timing:

```sh
python tools/load/server_timing.py --client-log "$RUN/client.log" \
  --server-log "$RUN/server.log" --output "$RUN/paired-timing.json"
```

The join reports p50/p95 for whole client round-trip, API middleware duration and
per-request residual. Missing server samples stay **null**, with unmatched counts;
never substitute zero or claim a server pass without enough matched samples.
Middleware duration ends at response creation, before full network/body completion.
Client time includes DNS/connect/TLS/body read and client overhead. k6
[http_req_duration](https://grafana.com/docs/k6/latest/using-k6/metrics/reference/)
excludes initial connection time; `http_req_waiting` includes network and is not server
processing time. Subtract paired samples, never independent percentiles; residual is
not pure network latency. Correlation logging can limit generator throughput.

Record offered/achieved RPS, errors, cold/warm distinction, client region (weekday
evenings from Israel for M8), UTC window, k6 version, fixture hash, API commit, image/
task digests, source freshness and generation(s). Compare server journey p95 <350 ms
and search/departures <40 ms separately from deployed client p95 <400 ms. Record
full-stack CPU/RAM/disk and task overlap under 8 GiB externally; k6 cannot prove those
limits, availability, rollback or generation consistency. Public quotas and any private
quota exemption need separate runs: the API's per-client limiter (on by default; see
[operations](../../docs/operations.md#rate-limiting)) answers one generator with `429`
within seconds, so capacity runs need `OPENTRANSIT_RATE_LIMIT_ENABLED=0` on the target and
the quota path is tested with limits on. No acceptance evidence is claimed by this toolkit.
