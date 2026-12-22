# AWS ECS Fargate: H-0 bounded test and H-1 private preview (31 October 2026)

> **H-1 private preview RUNNING since 31 October 2026** in `eu-north-1` (service `opentransit-h1`,
> HTTP:80 on the ALB hostname, reviewer CIDR only; [evidence](../../services/api/results/h1-preview-20261031-01.json),
> [section below](#h-1-private-preview-31-october-2026), operations in
> [docs/operations.md](../../docs/operations.md#h-1-private-preview-eu-north-1-running-since-31-october-2026)).

> **Bounded private H-0 test RUN AND CLEANED UP on 31 October 2026 in `eu-north-1`**
> ([evidence](../../services/api/results/h0-fargate-20261031-01.json)). One 1 vCPU / 3 GiB task built from
> generation `oct31a` reached `/readyz` 200 behind the ALB in 777 s from task creation; the demo and
> 10/10 structural probe journeys passed through the ALB with one and with two tasks; total task time
> 44 minutes; estimated cost about $0.12 (list prices, not a bill). Everything except the four ECR
> repositories (about 1.18 GB of evidence images, about $0.12/month, kept by user decision) was deleted.
> This is not a load test, an HTTPS deployment or H-1. The 1 October local emulation for `oct1b` is
> [here](../../services/api/results/h0-local-images-20261001-01.json); the hosting plan is in
> [next-steps](../../docs/next-steps.md#hosting-plan).

## What is here

| Path | Purpose | Status |
| --- | --- | --- |
| `data-image/Dockerfile`, `data-image/init_generation.py` | Data-initialization image: one generation (+ Photon index) copied into task-local volumes, hashes verified, exit 0 only on success | Draft; built and run locally (4.08 GB, gzip 0.80 GB) |
| `photon-image/Dockerfile` | Pinned Temurin 21 JRE + pinned Photon 1.3.0 JAR (no index inside) | Draft; built and run locally (0.42 GB) |
| Verifier | **No separate image.** The API image runs `opentransit probe` (same digest as the API) | See "Known gaps" G1/G2 |
| `ecs/task-definition.json` | Recommended draft (proposal): 1 vCPU / 3 GiB, API + MOTIS + Photon + init + verifier | Draft |
| `ecs/variants/` | `1vcpu-4gib` (Photon, larger) and `no-addresses` (0.5 vCPU / 2 GiB, no Photon) | Draft |
| `ecs/service.json`, `ecs/cluster.json` | Rolling 100/200, circuit-breaker rollback, one on-demand task | Draft |
| `alb/` | Target group (`/readyz`, 10 s / 2 s / 2 / 2, 30 s deregistration), one listener (HTTP:80 for the no-domain H-0 test; HTTPS:443 once an ACM name exists), logs off | Used on 31 Oct (HTTP:80) |
| `iam/` | Execution role (pull four repositories, write one log group); `task-role-*.json` (deny-all) is kept for a future role, but the serving task has **no** task role | Execution role used on 31 Oct |
| `network/security-groups.json` | ALB: 80 (or 443) from the reviewer range only; task: 8000 from the ALB group only, egress 443 | Used on 31 Oct (80 from `93.173.37.36/32`) |
| `logs/log-group.json` | `/opentransit/h0`, 7-day retention, pre-created (no auto-create) | Draft |
| `local/compose.yaml` | Generated Compose emulation of the recommended task (shared network namespace, same limits/mounts/ordering) | Draft; run locally (runs 03/04 in the evidence) |
| `tools/render_drafts.py` | Single source for the three task definitions and the Compose emulation | Tested |
| `tools/stage_bundle.py` | Verifies a generation with `verify_artifacts` and stages the image build context | Tested; staged `oct1b` (155 files, 3.95 GB) |
| `tools/validate_drafts.py` | Structural validator (see below); `validate_candidate` checks rendered release revisions | Tested |
| `tools/h0_bounded_test.py` | Bounded H-0 runner: setup, push, register, service, wait-ready, probe, metrics, export-logs, cleanup, inventory; records every resource in the evidence file as it is created ([below](#bounded-h-0-test-31-october-2026)) | Run 31 October; `--dry-run` prints commands only |
| `tools/publish_generation.py` | H-1 publisher: verify, stage/build or reuse local images, source-check renewal, render a digest-pinned revision, retention and rollback plans, `push --execute-aws` and `rollback --execute-aws` ([below](#h-1-generation-publisher)) | Tested; push and rollback first run 31 October on H-1 |
| `tools/h1_preview.py` | H-1 preview runner (the H-0 runner with H-1 names): estimate, setup, adopt-images, register, service, wait-ready, probe, converge, pause/resume, cleanup (with `--dry-run`), inventory | Run 31 October; cleanup dry-run only |
| `tools/daily_refresh.py`, `scheduler/daily-refresh.cmd` | Daily refresh job for Windows Task Scheduler (06:30 local) | Run end to end once 31 October (manually); scheduled-task registration pending (user runs `register-task.ps1`) |

`{{TOKENS}}` are deliberate placeholders; the validator rejects unknown tokens, literal
12-digit account IDs and secret-like text. The MOTIS image digest is the one pinned in
`compose.yaml`.

**Client identity behind the ALB.** Every task definition's API container sets
`OPENTRANSIT_RATE_LIMIT_ENABLED=1` and `OPENTRANSIT_TRUSTED_PROXIES={{VPC_CIDR}}`. The
deployment step must replace `{{VPC_CIDR}}` with the task VPC's CIDR (the ALB's node addresses
come from its subnets, so the VPC range covers them; the drafts do not pin a literal because the
VPC is chosen at deployment, like `{{VPC_ID}}`). Left unresolved, the API refuses to start;
omitted, every passenger shares the ALB's bucket. The validator fails a task definition whose API
container lacks the variable or sets anything but a CIDR list (or the token), and the local
Compose emulation omits it because it has no ALB. See
[rate limiting](../../docs/operations.md#rate-limiting).

## Memory and CPU budget (proposal; measured locally on one core)

Evidence: MOTIS engine-only load peak 941 MB (September; the preserved M4 serving trial read
741 MB current / 773 MB peak); Photon provider peak 429-448 MB at `-Xmx512m` under a 1 GiB cap
(index 78 MB on disk, 237,207 documents); API 122-148 MB RSS (its cgroup peak reads at its
512 MiB cap because SQLite page cache counts). **No full-stack, CPU or startup measurement
exists.** Fargate allows 0.5 vCPU with 1-4 GiB and 1 vCPU with 2-8 GiB, in 1 GiB steps.

**Local measurement, 1 October, with the limits of that time** ([evidence](../../services/api/results/h0-local-images-20261001-01.json); all containers pinned to one core,
cgroup v1 high-water including page cache, after demo, H3 sheet and 732 search requests): MOTIS
819 MiB (64% of 1280; RSS 354), Photon 407 MiB (53% of 768; RSS 353), API 512 MiB (at its cap:
reclaimable SQLite cache, `failcnt` 0; RSS 218), verifier 120 MiB (62% of 192), init 24 MiB. No OOM.
One task serves at about 1.69 GiB high-water (0.90 GiB RSS); two tasks during overlap would be
about 3.4 GiB against 6 GiB allocated. The 0.5 vCPU / 2 GiB variant's 128 MiB verifier would sit at
about 94% and is unmeasured.

Hard container limits (MiB); the sum must stay at or below the task size:

| Container | recommended 1 vCPU / 3 GiB | 1 vCPU / 4 GiB | no addresses 0.5 vCPU / 2 GiB |
| --- | ---: | ---: | ---: |
| motis | 704 | 1536 | 1280 |
| photon (heap 160 MiB fixed; 4 GiB variant `-Xms256m -Xmx512m`) | 512 | 1024 | - |
| api | 512 | 768 | 512 |
| init (transient, root) | 192 | 256 | 128 |
| verifier (transient) | 1152 | 256 | 128 |
| **sum / task size** | **3072 / 3072** | **3840 / 4096** | **2048 / 2048** |
| unallocated | 0 | 256 | 0 |

**Why the recommended split looks like this (local Docker, cgroup v1, one CPU, 22 December; not
Fargate).** Startup waits for the verifier, and the verifier waits for page cache: it holds about
85 MiB of its own memory, and the rest of its limit caches the cold 2.6 GB reference. Task start to
`/readyz` 200 was 111 s (median of 7 runs, 107-137) with the previous limits (MOTIS 1280, Photon
768, verifier 320) and 71 s (median of 4 runs, 66-78) with these; raising only the verifier's limit
gave the same gain, so the engine reductions are what make it fit in 3 GiB. **This gain depends on
how page cache is charged to containers, which is not yet confirmed on Fargate.**

* MOTIS: at most 319 MiB of its own memory under overload plus at most 385 MiB of mapped files.
  Latency was unchanged down to a 512 MiB limit and degraded from 384 MiB.
* Photon: heap after collection is 38 MiB, so 160 MiB is ample (CPU per query 0.99 ± 0.01 of the
  previous flags once warm). Clean at 448 MiB, thrashing at 384, dead at 352. **Photon does not start
  when the container limit is at or below `-Xmx`**: change the two together.
* Engine answers were identical to the previous configuration on 1,200 plan, 1,404 stop-time and
  trip, 501 geocode and 1,496 Photon calls, two processes with two replays each.
* The 4 GiB variant keeps its earlier limits and heap: the smaller heap was not measured there.

### Options against the 8 GiB aggregate ceiling

Rolling 100/200 with one desired task means two tasks overlap during replacement, so the
allocation basis is 2 x task memory. ALB memory is AWS-managed and unmeasurable (accepted gap in
the plan); a task-hosted edge component would have to fit inside the remaining headroom.
Rates are the Tel Aviv on-demand rates in the hosting plan (730 h, Linux/X86_64, 20 GiB disk
included): vCPU 0.0518144 and GB 0.0056896 per hour.

| Option | Task(s) | Overlap allocation | Ceiling headroom | Monthly compute | Delta vs 0.5 vCPU / 2 GiB ($27.22) |
| --- | --- | ---: | ---: | ---: | ---: |
| (a) Photon in task, 1 vCPU / 3 GiB | 1 x 3 GiB | 6.0 GiB | 2.0 GiB | $50.29 | **+$23.07** |
| (a) Photon in task, 1 vCPU / 4 GiB | 1 x 4 GiB | 8.0 GiB | **0 (equals ceiling)** | $54.44 | +$27.22 |
| (a) Photon in task, 0.5 vCPU / 4 GiB | 1 x 4 GiB | 8.0 GiB | 0 | $35.53 | +$8.31 (CPU almost certainly short) |
| (b) Photon as separate service | API task 0.5/2 + Photon task 0.5/1 | 4 + 2 = 6.0 GiB | 2.0 GiB | $27.22 + $23.07 | **+$26.72** with a public IPv4 (+$3.65); an internal ALB would add about $19.93; Cloud Map/Service Connect unpriced |
| (c) Addresses off in first preview | 1 x 2 GiB | 4.0 GiB | 4.0 GiB | $27.22 | $0 |

Replacement overlap, 10 min/day for 30 days (5 task-hours, with task IPv4): (a-3 GiB) $0.37,
(a-4 GiB) $0.40, baseline $0.21. A two-hour, two-task H-0 test costs about $0.30 for compute
plus about $0.07 for an ALB at these rates: far below the proposed $10 ceiling, which ECR,
logs and transfer (all unmeasured) would dominate.

| | (a) Photon in the same task | (b) Separate Photon service | (c) Addresses off |
| --- | --- | --- | --- |
| Code/contract impact | None. API already requires loopback Photon origins and a sealed binding per generation | `config.py` rejects non-loopback Photon origins; N04 says no request dependency leaves the task; needs code and an ADR amendment | None (non-composite generation; `/v1/places` reports `address` as unavailable or falls back to MOTIS geocoding, 6/22) |
| Generation consistency | Task pins one complete generation | Photon index must track the API's generation across rollouts (blue/green Photon) | n/a |
| Startup chain | init, then MOTIS and Photon, then verifier, then API | Two services, discovery, readiness across services | init, MOTIS, verifier, API |
| Operational complexity | Moderate: one more JVM, longer startup, more volumes | High: discovery, two rollouts, cross-service rollback | Lowest |
| Product value | Addresses 16/22 (below the 80% target; D4 open) | Same | Addresses stay at MOTIS quality or off; D4 constrained-release decision |

**Recommendation (a proposal for root and the user, not a decision): option (a) at 1 vCPU /
3 GiB for H-0.** It keeps the accepted one-complete-generation-per-task rule and needs no code
change, leaves 2 GiB of the 8 GiB ceiling during overlap, and costs $23.07/month more than the
original candidate. Treat 3 GiB as the first measured configuration: if any container exceeds
about 85% of its limit, is OOM-killed, or startup/CPU is unacceptable, move to 4 GiB only with a
recorded decision that the ceiling is read on measured usage, because two 4 GiB tasks consume
the whole 8 GiB ceiling by allocation. Keep option (c) as the fallback if Photon cannot meet
startup or CPU limits, or while D4 is unresolved. Option (b) is not recommended.

## Startup chain and design choices

```text
init (root, SUCCESS) -> motis (HEALTHY) -> verifier (SUCCESS) -> api (essential, :8000)
init (SUCCESS) -> photon (HEALTHY) ---------------------------^
```

* `init` verifies each file twice (hash while copying the image layer, then re-reads the
  destination), refuses non-empty volumes, checks the copied manifest ID, rejects a graph built
  for a local-engine slot (`server.port` other than 8080), and checks the Photon tree digest
  against the attestation's sealed checkpoint. It then makes `/generation` read-only (root-owned,
  0444/0555), gives Photon and scratch volumes to uid 10001, and logs one JSON line.
* It runs as root only because Fargate ephemeral volumes are not known to be writable by uid
  10001 (unverified, see U1). Capabilities are limited to CHOWN, DAC_OVERRIDE and FOWNER; every
  other container drops ALL, runs as 10001, and has a read-only root filesystem.
* The verifier is the API image running `opentransit probe` against `http://127.0.0.1:8080`,
  writing `/run/opentransit/probe.json`, which the API reads (`OPENTRANSIT_PROBE`). The probe's
  `engineOrigin` must equal the API's engine URL, which is why the report is produced in the task
  and not baked into the image. The probe corpus (`probe-queries.json`) is staged with the
  generation and its SHA-256 is recorded in the probe report.
* Photon runs the measured command (`-Xms160m -Xmx160m -XX:+UseSerialGC`, listen `127.0.0.1:2322`); its OpenSearch
  admin origin is `127.0.0.1:9201`, the origin the API verifies at startup. The API does not retry a
  failed provider binding, so Photon's `HEALTHY` gate precedes the API.
* The API command adds `--timeout-graceful-shutdown 25`; `stopTimeout` is 60. `--no-access-log`
  stays. Only the API publishes a port (8000). Logs go to `awslogs` (non-blocking); whether MOTIS
  and Photon logs may be shipped is gated on the sentinel test below.

## Known gaps found while drafting (need code or decisions outside deploy/aws)

* **G1 (resolved in code).** `opentransit probe` now verifies a composite address generation: it opens the
  reference DB with the schedule *component* ID (the ID the DB embeds) and records both the public
  `generationId` and `scheduleComponentGenerationId`. `RuntimeSnapshot.load` requires the probe's
  `generationId` to equal the public ID and, for composites, the component ID to match, plus the
  unchanged engine-origin and graph/config/reference hash bindings. Plain generations are unchanged.
* **G2 (resolved in code).** The verifier accepts exactly the source-freshness states `/readyz` serves
  (`current`, `aging`, `stale`; docs/system-design.md section 9) and rejects `expired` (7 days or more,
  or a check dated more than 5 minutes ahead). The state is recorded as `sourceFreshness` in the probe
  report, with a warning when not `current`. A task replaced from a pinned image therefore starts for
  up to 7 days after its source check; after that `/readyz` would reject it too.
* **G3 (slot ports).** Generations built with `--local-engine-slot` bake `server.port` 59081 into
  `motis/config.yml` inside the hashed graph tree. The preserved M3/M4 generations are slot builds;
  the H-0 generation must be slot-free. `opentransit build-generation` writes a slot-free config by
  construction (the October 1 acceptance generation `oct1b` is one); staging it with `stage_bundle` has not been run yet.
  `init` and `stage_bundle` reject slot builds.
* **G4 (startup cost).** The reference database (about 3.0 GB in the preserved generations) is
  hashed by init twice, by the verifier once and by the API once (twice before October 2,
  [measurement](../../services/api/results/api-startup-hash-20261002-01.json)), and `ReferenceStore` runs
  `PRAGMA integrity_check` plus a content hash in both verifier and API. **Measured locally on one
  core (before the October 2 hashing change):** compose up to `/readyz` 200 in 717 s and 658 s (init 15 s, verifier 356-361 s, API lifespan
  274-338 s). One SHA-256 of the reference takes 24.5 s; `integrity_check` takes 212 s and runs twice,
  so it dominates. `healthCheckGracePeriodSeconds` is now 1200 and the API health check tolerates
  600 s (startPeriod 300, the ECS maximum, + 10 x 30 s). Fargate startup remains unmeasured.
  Since October 2 the build runs `integrity_check` once before sealing the reference digest and
  records an `integrityCheck` attestation bound to it; verifier and API skip the repeated check
  when the digest they verified carries that attestation. Natively this cut verification from
  206-251 s to about 101-120 s ([measurement](../../services/api/results/api-startup-integrity-20261002-01.json));
  container readiness was not re-measured. `oct1b` predates attestations and keeps both full
  checks until it is rebuilt.
* **G5 (disk).** Measured: unique uncompressed image layers 4.72 GB (data 4.08, Photon 0.42, API
  0.20 sharing the Python base, MOTIS 0.15), task volumes 3.95 GB, writable layers 0: about
  8.1 GiB, or 9.1 GiB if the 1.14 GB of compressed layers stay on disk, of 20 GiB. Fargate's own
  reservation and pull staging remain unmeasured.
* **G6 (fixed from measurement).** `stage_bundle` now stages zero-byte graph files (the manifest
  digest skips them, but MOTIS opens `routed_shapes_*.bin`), and health checks respect ECS limits
  (retries at most 10, startPeriod at most 300 s).

## Unverified assumptions (each is an H-0 check, not a fact)

* U1 Fargate ephemeral volume ownership and modes (hence root `init`); `readonlyRootFilesystem` works
  for MOTIS (needs only `/tmp`?) and Photon.
* U2 **Confirmed locally:** `curl` in the Temurin image, `wget` and `sh` in the MOTIS image; MOTIS
  defaults to uid 100 but runs as 10001 with init-owned scratch.
* U3 **Confirmed locally:** MOTIS reads its listener from `<data dir>/config.yml` and listens on
  `0.0.0.0:8080`, so the task security group is what keeps 8080 private.
* U4 `startTimeout` of 900 s is accepted for dependent containers and `startPeriod` limits are
  honored as written.
* U5 `capabilities.drop: ["ALL"]` and the explicit init drop list are accepted by Fargate.
* U6 MOTIS/Photon logs contain no coordinates, queries or paths. **Local sentinels: 0 hits** in all
  five containers for a unique coordinate and query (the API logs one metrics line per request);
  recheck on Fargate with the shipped log levels.
* U7 Public-subnet task pulling a private ECR image and logging works without NAT; mirror MOTIS
  and Temurin to private ECR with `docker buildx imagetools create` so the digest is preserved.

## Validate the drafts (no Docker, no network)

```sh
uv run --project services/api --locked python deploy/aws/tools/validate_drafts.py
uv run --project services/api --locked python deploy/aws/tools/render_drafts.py   # exit 0 = no drift
uv run --project services/api --locked pytest services/api/tests/test_deploy_aws.py services/api/tests/test_deploy_aws_publisher.py -q
uv run --project services/api --locked ruff check --config services/api/pyproject.toml deploy/aws
uv run --project services/api --locked ruff format --check --config services/api/pyproject.toml deploy/aws
```

The validator checks: valid Fargate CPU/memory pair; container hard limits sum within the task;
overlap allocation within 8 GiB (warns under 1 GiB headroom); exact containers, essential flags and
an acyclic dependency graph with the specified conditions; only API port 8000 published; MOTIS URL
`http://127.0.0.1:8080` and loopback Photon origins; non-root runtimes (init alone is root, with
capabilities limited); read-only root and generation mounts; no secrets, `secrets`, host volumes
or task role; digest-pinned images and the `compose.yaml` MOTIS digest; service rolling/circuit
breaker/Fargate settings; target-group health check; load-balancer logs off; least-privilege IAM;
security-group ports; log group and retention. `tests/test_deploy_aws.py` is in the normal pytest
invocation and also exercises `init_generation.py` and `stage_bundle.py` on synthetic data.

## Local commands (heavy Docker lane; run 1 October, see the evidence)

Own prefix `ot-t5-`, API published on `127.0.0.1:58500`. Never touch other containers or volumes.
Prerequisite: a candidate generation `GEN` that is slot-free (G3) and, for the Photon variant, a
host copy of the **never-served** sealed Photon checkpoint (`PHOTON`). Export a Docker volume
read-only, for example:

```sh
docker run --rm --user 0 -v <checkpoint-volume>:/c:ro -v "$PWD/.runtime/t5-h0/photon:/out" \
  alpine sh -c 'cp -a /c/. /out/'
```

```sh
WORK=.runtime/t5-h0; mkdir -p "$WORK/jar"
cp "$RT/m4-photon-spike-20260930/photon-1.3.0.jar" "$WORK/jar/"   # RT = preserved Codex .runtime, read-only use
# A corpus whose probeTime values fall inside the generation's coverage (the raw
# services/api/tools/acceptance-probe-corpus.json has none and fails J04/J22/J23 on oct1b):
PROBE=services/api/results/acceptance-oct1b-20261001-02/acceptance-oct1b-20261001-02-probe-queries.json
# Stage on the generation's own volume so hard links work. The data-image build sends about 4 GB
# of context into Docker's disk and grew a non-sparse WSL2 disk by about 8 GB.

# 1. Stage (hard links; verifies the generation and the Photon tree first)
uv run --project services/api --locked python deploy/aws/tools/stage_bundle.py \
  --generation "$GEN" --probe-queries "$PROBE" --photon-data "$PHOTON" --output "$WORK/stage"

# 2. Build (record wall time of each)
time docker build -t ot-t5-api:local services/api
time docker build --build-context bundle="$WORK/stage" -t ot-t5-data:local deploy/aws/data-image
time docker build --build-context photon_jar="$WORK/jar" -t ot-t5-photon:local deploy/aws/photon-image

# 3. Sizes: uncompressed, layers, approximate compressed pull size, unpack time
docker image inspect --format '{{.Size}} {{.Id}}' ot-t5-data:local ot-t5-api:local ot-t5-photon:local
docker history --no-trunc --format '{{.Size}}\t{{.CreatedBy}}' ot-t5-data:local | head -20
for i in data api photon; do
  docker save ot-t5-$i:local | gzip -6 > "$WORK/$i.tar.gz"; wc -c "$WORK/$i.tar.gz"
done
docker rmi ot-t5-data:local && time docker load < "$WORK/data.tar.gz"   # unpack time only, not a registry pull

# 4. Assumptions U2/U3 in the pinned images
MOTIS=ghcr.io/motis-project/motis@sha256:6055f51eec43eeed28524037ca0161b96efe9cd05728eaa9ac04c20c2826d330
docker image inspect --format 'user={{.Config.User}} entrypoint={{.Config.Entrypoint}}' $MOTIS
docker run --rm --entrypoint sh $MOTIS -c 'id; command -v wget'
docker run --rm --entrypoint sh ot-t5-photon:local -c 'id; command -v curl'

# 5. Run the task emulation (no AWS)
time docker compose -f deploy/aws/local/compose.yaml up -d
for c in init motis photon verifier api; do
  docker inspect -f '{{.Name}} {{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} start={{.State.StartedAt}} end={{.State.FinishedAt}}' ot-t5-$c
done
docker logs ot-t5-init | tail -3                     # copySeconds, bytes, freeBytesAfter
until curl -fsS http://127.0.0.1:58500/readyz; do sleep 2; done   # time to ready from `up`
curl -s -o /dev/null -w '%{http_code} %{time_total}s\n' http://127.0.0.1:58500/readyz

# 6. Memory/CPU/disk after warm-up and a few journeys (peak = high-water mark since start)
for c in motis photon api; do
  echo $c; docker exec ot-t5-$c sh -c 'cat /sys/fs/cgroup/memory.peak 2>/dev/null || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes'   # cgroup v2 || v1 (Docker Desktop)
done
docker stats --no-stream --format '{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}'
docker run --rm -v ot-t5-h0-recommended_generation:/g:ro alpine du -sm /g
docker system df -v | head -40

# 7. Failure simulations (one at a time, `down -v` between): corrupt a staged file, use a
#    slot-built generation (expect init exit 5), expired generation (expect verifier exit 1),
#    stop motis/photon after ready (expect /readyz 503 and the essential container to exit).

# 8. Log sentinels (U6): send a request with a unique coordinate/query, then
docker logs ot-t5-motis ot-t5-photon ot-t5-api 2>&1 | grep -c '<sentinel>'   # expect 0

# 9. Remove only this lane's resources
docker compose -f deploy/aws/local/compose.yaml down -v
docker rmi ot-t5-data:local ot-t5-api:local ot-t5-photon:local
```

Variants: `render_drafts.py --print-compose no-addresses` (also `1vcpu-4gib`) prints their emulation.
Compose cannot enforce a task-wide CPU quota: 1 vCPU variants pin all containers to one core with
`cpuset`; the 0.5 vCPU variant is uncapped, so its CPU numbers are not comparable.

## H-1 generation publisher

`tools/publish_generation.py` is the operator-run part of the H-1 builder/publisher
([hosting plan](../../docs/next-steps.md#runtime-and-generation-releases)). It starts from a generation
already built by `opentransit build-generation` and never fetches feeds. Its AWS paths (`push
--execute-aws`, `rollback --execute-aws`) were first executed on 31 October 2026 against the H-1
service (see [H-1](#h-1-private-preview-31-october-2026)).

| Stage | What it does | Runs when |
| --- | --- | --- |
| verify | `verify_artifacts` (manifest, hashes, address composite), slot-free graph (`stage_bundle.check_serving_port`), coverage contains now and source freshness is **current** (the new-candidate rule, `local_operator.currency_reasons`), probe corpus parsed by `opentransit probe`'s own parser with every departure inside coverage, Photon tree equal to the sealed attestation checkpoint, Photon JAR hash | always |
| stage | `stage_bundle.stage` into `<output>/stage` (hard links where possible, about 4 GB otherwise) | `--build` |
| build | the H-0 `docker build` commands (API with `--build-context web=apps/web` for the web test client's Node stage, data with a generation label, Photon), then `docker image inspect` records each local image ID; tags `ot-h1-<image>:gen-<id12>` | `--build` (heavy Docker lane) |
| render | `render_drafts` task definition with every image pinned by digest; tags `generation-id`, `schedule-component-id`, `probe-corpus-sha256`, `verifier-config-sha256` (hash of the rendered verifier container), `source-checked-at`, `coverage-until`, `digest-kind`, `purpose=h1-candidate`; checked by `validate_drafts.validate_candidate` | when digests are known (`--image-id` or `--build`); never renders an unpinned candidate |
| retention | protected digests: active, previous, MOTIS and `--pin` evidence digests; with an operator-supplied `aws ecr describe-images` listing, everything else is listed for human review only | always; **never deletes**, no lifecycle rule |
| rollback | given `--previous-release`, whether rolling back to it would be allowed now (registry-pinned, registered revision, coverage contains now, freshness serviceable: current/aging/stale, never expired) | always with a previous release |
| existing images | `--local-image name=ref` inspects already-built local images instead of building (mode `existing-images`, pushable) | instead of `--build` |
| renewal | `--source-check <fetch check record>`: a later successful same-hash paired check renews an unchanged generation (`apply_source_check`); the verifier receives it inline (`OPENTRANSIT_SOURCE_CHECK_RECORD`), writes `/run/opentransit/source-check.json`, and the API reads it (`OPENTRANSIT_SOURCE_CHECK`) | daily, when the feed pair is unchanged |
| push | ECR login into a throwaway `DOCKER_CONFIG`, MOTIS mirror only if its digest is absent, tag `gen-<id12>-<image id12>` and push only if that tag is absent, digests read back from ECR, re-render under family `opentransit-h1` / log group `/opentransit/h1`, `register-task-definition`, `update-service`, `--wait` for one COMPLETED deployment | separate `push` command; prints steps unless `--execute-aws` |
| rollback | `rollback --execute-aws` deploys the previous revision the plan allowed, and waits with `--wait` | operator or drill |

```sh
P="uv run --project services/api --locked python deploy/aws/tools/publish_generation.py"
# Dry run (default): verify + plan; renders when digests are supplied. No Docker, no AWS.
$P publish --generation "$GEN" --probe-queries "$PROBE" --photon-data "$PHOTON"   --photon-jar-dir "$WORK/jar" --output "$WORK/release-<id12>"   [--image-id api=sha256:... --image-id data=sha256:... --image-id photon=sha256:...]   [--previous-release <serving release-registered.json>] [--pin sha256:...=<evidence file>]   [--registry-images <aws ecr describe-images output>] [--variant no-addresses] [--now <iso>]
# Local build: stage + docker build (one heavy Docker lane at a time; needs ~10 GB Docker disk).
$P publish ... --build
$P retention --current <release> [--previous <release>] [--pin ...] [--registry-images ...]
$P rollback --previous <release> [--current <release>] [--now <iso>]   # exit 1 = refused
$P push --plan <release-plan.json> --region eu-north-1 --registry <acct>.dkr.ecr.<region>.amazonaws.com   --cluster <c> --service <s> --execution-role-arn <arn> --vpc-cidr <task VPC CIDR>   # prints steps only
```

Outputs in `--output` (refuses to overwrite an existing `release-plan.json`): `release-plan.json`
(clock and whether it was overridden, every stage with its status and commands, the verified
generation, the release record, retention and rollback plans; a refusal is written too) and
`task-definition.candidate.json`. Exit 0 = ok, 1 = refused, 2 = usage/IO error. A dry-run or
`--build` candidate pins **local image IDs** (`digest-kind=local-image-id`), which are not ECR
manifest digests: it is reviewable and validator-clean but not deployable. Only `push` produces
`task-definition.registered.json` and `release-registered.json` (registry digests and the
revision ARN), which later retention and rollback runs take as `--current`/`--previous`.

`push --execute-aws` shells out to `aws` (with `--profile`) and `docker`. It re-checks the local
image IDs, never deregisters or deletes anything, and so leaves the current revision serving if
any step fails; a failed deployment rolls back through the service's circuit breaker. It does not
create repositories or probe the deployed task (the daily job and `h1_preview.py probe` do).
Fixed on the first run (31 October): the Windows credential store (now a throwaway Docker config,
as in H-0), `aws` without a profile, the H-0 family/log group, reused tags in immutable
repositories and image digests read from local `RepoDigests` (now from ECR).

**Dry run, 2 October 2026 (read-only, no Docker):** `oct1b` (`D:/ot/generations/oct1b`, never-served
Photon checkpoint `photon/`, the acceptance probe corpus, the H-0 local image IDs) verified in 11 s:
freshness `current` (source check 1 October 09:19 UTC), coverage to 1 November, 10 probe cases inside
coverage, Photon tree `b5249eef…` equal to the attestation; the candidate rendered with zero validator
errors. The same run with `--now 2026-10-02T16:00Z` was refused `source_aging`. Plans stayed in the
session scratchpad, not in Git.

**Still open for H-1:** a week of unattended refreshes (the H-1 acceptance), a credential that
outlives an `aws login` session for unattended pushes, HTTPS (needs a domain), and a cloud build
host (deferred as a user decision; the operator machine builds for the preview).

## H-1 private preview, 31 October 2026

Running and left running (task from the coordinating session, 31 October; the user decisions of the
H-0 approval apply: `eu-north-1`, 1 vCPU / 3 GiB with Photon, 8 GiB ceiling on allocated memory,
reviewer CIDR `93.173.37.36/32`, HTTP only because there is no domain). Spending guard: $30/week
pre-tax; the recorded projection is about **$18.15/week** (Fargate $9.95, ALB $4.02 + LCU upper bound
$1.28, three public IPv4 addresses $2.52, rollout overlap ≈ $0.18, ECR ≤ $0.15, logs ≈ $0.06), from
Price List API rates in the [evidence](../../services/api/results/h1-preview-20261031-01.json).

Built by `tools/h1_preview.py setup` (the H-0 runner with H-1 names; tags `Project=OpenTransit`,
`Purpose=H1`): VPC `10.80.0.0/16`, internet gateway, route table, two public subnets
(`eu-north-1a`/`b`, no NAT), ALB security group (HTTP:80 from the reviewer CIDR only, egress 8000 to
the task group) and task security group (8000 from the ALB group, egress 443), target group with the
H-0 health check (`/readyz`, 10 s / 2 s / 2 / 2, 30 s deregistration), internet-facing ALB with an
HTTP:80 listener, cluster `opentransit-h1` (Container Insights off), log group `/opentransit/h1`
(14 days), execution role `opentransit-h1-execution` (pull the four repositories, write the one log
group). **No task role**: the serving task needs no AWS API access, so least privilege is none
(the validator rejects a task role). Service `opentransit-h1`: desired 1, rolling 200/100 with circuit
breaker rollback, grace 1200 s, so a rollout runs at most two 3 GiB tasks. The four H-0 ECR
repositories are reused, never created or deleted by these tools.

```sh
H1="uv run --project services/api --locked python deploy/aws/tools/h1_preview.py"
$H1 estimate && $H1 setup && $H1 adopt-images --tag h0-20261031
$H1 register && $H1 service --desired 1 && $H1 wait-ready --label first-deploy
$H1 probe --label first-deploy --queries services/api/results/h0-fargate-20261031-01/probe-queries.json
$H1 --dry-run cleanup      # prints the teardown; run without --dry-run only to remove H-1
```

Measured on 31 October (all in the evidence): task creation → `/readyz` 200 through the ALB in
**699 s** (image pull 39 s); demo exit 0 and 10/10 probe journeys; from Israel `/healthz` median
175 ms; the web client's `@real` Playwright tests passed against the ALB (2/2). Publisher runs:
revision 2 from the H-0 images (`--local-image`, pushes resolved to the H-0 digests, converged
893 s); revision 3 with this branch's API image and a renewing source check (804 s); rollback drill
3 → 2 (898 s, probe 10/10) and forward 2 → 3 (813 s), each with at most two tasks; revision 4 from
the daily job (902 s). Rollouts take 13–15 minutes because the replacement task must pass the
verifier and API startup before the old one drains. The daily job's clean run (18:42–19:04 UTC) renewed `oct31a` to 18:42 UTC as revision 5 (all pushes skipped; ALB probe 10/10, demo 0).

**Freshness renewal in the task.** `opentransit probe` accepts a later same-hash paired check
(`--source-check` or the inline `OPENTRANSIT_SOURCE_CHECK_RECORD`), writes it exclusively to
`source-check.json` beside its report and applies the same `apply_source_check` rule as the API;
the publisher's `--source-check` adds that record (only the fields the rule reads, < 1 KiB) to the
verifier and `OPENTRANSIT_SOURCE_CHECK=/run/opentransit/source-check.json` to the API. An unchanged
generation is therefore renewed by a new revision with the same data image, not by a rebuild; it
still needs a task replacement (no hot reload).

**Daily refresh** (`tools/daily_refresh.py`, `scheduler/daily-refresh.cmd`, registration
`scheduler/register-task.ps1`): see [operations](../../docs/operations.md#h-1-private-preview-eu-north-1-running-since-31-october-2026).
From 6 November 2026 the scheduled build host is the EC2 instance below; the Windows task remains a
manual fallback. The `oct31a` inputs and release records were archived in S3 on 6 November by
PORT-01 ([record](../../services/api/results/portability-20261101-01.json)); the host uses the same bucket.

## H-1 cloud build host, 6 November 2026

One stopped-by-default EC2 instance in `eu-north-1` runs the daily refresh and powers itself off
(tags `Project=OpenTransit`, `Purpose=H1-build`; every ARN and measurement in the
[evidence](../../services/api/results/h1-build-host-20261101-01.json)). Built by
`tools/build_host.py setup --ref <commit>`:

* **Instance** `opentransit-build-host`: t3.large (2 vCPU, 8 GiB, unlimited credits), AL2023 AMI
  pinned by ID at setup, 30 GiB encrypted gp3, IMDSv2 only with instance tags in metadata, in an
  H-1 public subnet with an auto-assigned public IPv4 (released while stopped; no NAT).
* **Security group** `opentransit-build-host`: no inbound rules, egress 80/443 only; one rule on the
  ALB group admits it on tcp/80 so the host probes the ALB's private address (the public listener
  admits only the reviewer CIDR). No SSH key: shell access is SSM Session Manager.
* **Role** `opentransit-build-host`: ECR push/pull on the four repositories, ECS register/describe
  task definition and update/describe the `opentransit-h1` service, `iam:PassRole` on the execution
  role only, read/write on the archive bucket, write to its log group, read its SSM parameter,
  describe network interfaces, plus `AmazonSSMManagedInstanceCore`.
* **Schedule** `opentransit-build-host-daily`: EventBridge Scheduler `cron(30 3 * * ? *)` UTC calling
  `ec2:StartInstances` with role `opentransit-build-host-scheduler` (start that one instance only).
* **Boot**: `build-host/user-data.sh` (first launch only: packages, swap, clone, `install.sh`).
  Every boot runs `opentransit-refresh.service` → `/usr/local/libexec/opentransit-run-refresh`
  (`build-host/run-refresh.sh`): read instance tag `OpenTransitMode` (`maintenance` = do nothing and
  stay up; `dry-run` = build and stage the release, stop before the publisher push, result
  `outcome=dry-run`), check out the ref in SSM parameter `/opentransit/build-host/repo-ref` (reinstall if it
  moved), find the ALB address, run `daily_refresh.py` under a 3 h timeout, then `poweroff`. A
  backstop timer powers off 4.5 h after boot regardless.
* **Pins** (`build-host/install.sh`): repository commit (SSM parameter), uv 0.11.26, Python 3.14.6,
  buildx v0.37.2, Photon 1.3.0 jar and the osmium 4.3.1 wheel, each by SHA-256; the AMI by ID. Node
  is not installed (no image build needs it).
* **Job**: fetch → validate → (bootstrap or changed pair) build-generation with addresses into a
  dated directory → local probe → publisher push → ALB probe → archive → `prune --dry-run` →
  host cleanup, stopping at the first failure. An unchanged pair is renewed, not rebuilt
  (`mode=unchanged`), rebuilding only the API image when its source trees changed. The first run on a fresh host is `mode=bootstrap`: the serving generation is
  not on its disk, so it rebuilds from the day's sources.
* **Archive**: the portability session's bucket `opentransit-archive-eun1-7c41d2` (versioned,
  private; PORT-01), in its layout: `generations/<id>/{manifest.json,pipeline/pipeline.json,probe/probe.json}`,
  `sources/snapshots/<stamp>/provenance.json`, `sources/checks/<check>.json`, `releases/<stamp>/`.
  The host adds `sources/sha256/<sha>/<file>` (source bytes stored once per hash; a snapshot's
  provenance lists the hashes), `releases/build-host-current.json` (its bootstrap pointer) and
  `runs/<stamp>.json` (one-line summary) with `runs/<stamp>/` (summary and log). Setup first created
  its own bucket and deleted it once the shared one existed (evidence step `archive-bucket-switch`).
* **Logs and alarm**: group `/opentransit/build-host` (90 days), streams `<stamp>/host` and
  `<stamp>/job`; metric filter on `OPENTRANSIT_REFRESH_RESULT outcome=ok` → `OpenTransit/BuildHost`
  `RefreshSucceeded`; alarm `opentransit-build-host-no-success-26h` → SNS topic
  `opentransit-build-host-alerts` (created with no subscription; add one in the console or with
  `aws sns subscribe`).

```sh
BH="uv run --project services/api --locked python deploy/aws/tools/build_host.py"
$BH estimate                 # refuses setup above the $8/month guard
$BH setup --ref <commit>     # creates or adopts everything above; instance starts in maintenance
$BH seed                     # the serving release record → releases/<stamp>/ + build-host-current.json
$BH mode refresh             # or dry-run / maintenance; then stop the instance
$BH trigger && $BH watch     # one manual run now, tailing CloudWatch until the host stops
$BH set-ref <commit>         # the next boot checks out and installs this commit
$BH pause | $BH resume       # disable / enable the daily schedule
$BH teardown                 # deletes everything above except the bucket and ECR
```

Measured on 6 November ([evidence](../../services/api/results/h1-build-host-20261101-01.json)): the
proof run (bootstrap build, 14:32–16:50 UTC, 2.30 h) published `opentransit-h1:8` with `:7` as the
rollback target and powered off; stages run 1.5–2.4× slower than on the operator PC (single-threaded
Python on one vCPU), fetching from MOT takes 9–12 minutes. An unchanged-feed run took 0.55 h (7 November, including an API-only
rebuild). Running cost ≈ $0.10/hour; projected $6.96/month if the feed changes every other day,
$9.57 if daily (over the $8 guard), $4.35 if never. The host keeps only the serving release's
generation and images on disk.
The first dry run failed in the Photon import on Linux file permissions (fixed in
`opentransit.build.photon`); a run needs 12 GiB free of the 30 GiB volume.

Operations (manual trigger, logs, pausing, updating the ref, teardown) are in
[docs/operations.md](../../docs/operations.md#cloud-build-host).

## Bounded H-0 test, 31 October 2026

User decisions (31 October): at most two simultaneous tasks, at most two hours of task time, $10
pre-tax ceiling; evidence images may stay in ECR; `eu-north-1`; 1 vCPU / 3 GiB with Photon; ceiling
read on allocated memory; the `opentransit` profile; reviewer CIDR `93.173.37.36/32`; no domain, so
HTTP:80 on the ALB hostname only. Every value below is in the
[evidence file](../../services/api/results/h0-fargate-20261031-01.json) with timestamps; the account ID is
stored there as `{{ACCOUNT_ID}}`.

Created (tags `Project=OpenTransit`, `Purpose=H0`): four tag-immutable ECR repositories, log group
`/opentransit/h0` (7 days), execution role `opentransit-h0-execution` with the draft inline policy (no
task role), VPC `10.80.0.0/16` with an internet gateway, one route table and two public subnets
(`eu-north-1a`/`b`, no NAT), the two security groups (default egress replaced by the draft rules),
target group, internet-facing ALB with an HTTP:80 listener, cluster (Container Insights off), task
definition revision 1 pinned to registry digests, and service `opentransit-h0` (`assignPublicIp`
enabled, `OPENTRANSIT_TRUSTED_PROXIES=10.80.0.0/16`).

```sh
P="uv run --project services/api --locked python deploy/aws/tools/h0_bounded_test.py"
$P inventory --label before && $P setup
# Photon: the 1 October image (Dockerfile unchanged) loaded from its tarball. MOTIS: mirrored by digest;
# the repository is MUTABLE for the mirror only (imagetools pushes child manifests under the tag).
# API: rebuilt from this branch. Data: staged from oct31a with the redated probe corpus.
uv run --project services/api --locked python deploy/aws/tools/stage_bundle.py \
  --generation D:/ot/generations/oct31a --photon-data D:/ot/generations/oct31a/photon \
  --probe-queries services/api/results/h0-fargate-20261031-01/probe-queries.json --output D:/ot/h0-fargate/stage
docker build -t ot-h0-api:local services/api
docker build --build-context bundle=D:/ot/h0-fargate/stage -t ot-h0-data:local deploy/aws/data-image
$P push --image photon=ot-t5-photon:local --mirror-motis
$P push --image api=ot-h0-api:local --image data=ot-h0-data:local
$P register --api-tag h0-20261031 --data-tag h0-20261031 --photon-tag h0-20261031 --motis-tag h0-20261031
$P service --desired 1 && $P wait-ready --label task1
$P probe --label task1 --queries services/api/results/h0-fargate-20261031-01/probe-queries.json
$P service --desired 2 && $P wait-ready --label task2-overlap --targets 2   # then probe again
$P metrics --since <start> && $P service --desired 0
$P export-logs --output services/api/results/h0-fargate-20261031-01/logs --sentinel <coordinate> --sentinel <query>
$P cleanup && $P inventory --label after
```

Measured: image pull 40-42 s; init copy and double verification of 3.43 GB 58 s; verifier about
380 s; API startup about 276 s; task creation to `/readyz` 200 through the ALB 777 s (task 1) and
708 s (task 2). Demo exit 0 and 10/10 probe journeys with one task and with two. From the developer
machine in Israel: TCP connect about 88 ms, `/healthz` median 176 ms (new connection each), journeys
median 222 ms. ECS service memory at most 26.95% of 3 GiB (about 0.83 GiB, page cache excluded);
11.6 GB of the 20 GiB ephemeral disk free after init. Log sentinels: 0 hits in 10 streams. U1, U4, U5,
U6 (for these requests) and U7 hold on Fargate, and `readonlyRootFilesystem` works for every
container. Estimated cost: about $0.12 one-off (Fargate $0.044, ALB $0.048 plus LCU up to $0.015,
public IPv4 $0.017) and $0.12/month for the kept images.

Fixed during the run: the Windows Docker credential store rejects ECR tokens (the tool writes a
throwaway `DOCKER_CONFIG`); `RegisterTaskDefinition` rejects an explicit 20 GiB `ephemeralStorage`
(21-200 only), so the drafts omit it. Not covered: HTTPS/ACM, load, fault injection, restore drill,
rolling deployment and circuit-breaker rollback, per-container memory on Fargate, rate-limit buckets
behind the ALB.

## Cleanup procedure (bounded H-0 test)

`h0_bounded_test.py cleanup` runs these steps from the evidence file's resource list. Each resource
gets a `deletedAt`, and the run fails if anything not marked `keep` remains. On 31 October it took
1 min 45 s.

1. Export log streams into the evidence folder (`export-logs`) and record task times (`tasks`).
2. Service desired count 0, `delete-service --force`, wait `services-inactive`.
3. Delete the listener, the load balancer (wait `load-balancers-deleted`), then the target group.
4. Deregister and delete the task-definition revisions; delete the cluster.
5. Wait until the VPC has no network interfaces; revoke both security groups' rules and delete them.
6. Disassociate and delete the route table, delete the subnets, detach and delete the internet
   gateway, delete the VPC.
7. Delete the `/opentransit/h0` log group (after step 1).
8. Delete the execution role's inline policy and the role.
9. ECR: kept (user decision). Never apply a lifecycle rule that removes evidence or rollback digests.
10. `inventory --label after`: no clusters, services, load balancers, target groups, non-default VPCs
    or security groups, ENIs, Elastic IPs, NAT gateways or log groups (`us-east-1` log groups checked
    too). The tagging API may list INACTIVE ECS records for a while. Check Cost Explorer after a day and
    record the actual spend against the ceiling.

With a domain, an ACM certificate (and its validation record) is created before step 3's resources
and deleted after them.

## Open questions for the user

The H-0 questions were answered on 31 October (see the [dashboard](../../PROJECT_STATUS.md) decisions).
Open for H-1: a DNS name for ACM/HTTPS, the scheduler/build host and the items listed above.
