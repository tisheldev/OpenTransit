"""Production-shaped measurement stack: one Fargate task emulated on pinned CPUs.

Measurement tooling only (not part of any image, not acceptance evidence, not a Fargate
test). It starts MOTIS, Photon and the API with the commands, users, read-only roots,
dropped capabilities, memory limits (1280/768/512 MiB) and environment of
``deploy/aws/ecs/task-definition.json``, in one network namespace, **all pinned to the same
CPU(s)** so they compete as the task's containers do, plus a generator container on other
CPUs (see ``perf_load.py``).

    python tools/load/perf_stack.py up --stack h1 --cpu 2 --src C:/ot/perf/base/services/api/src
    python tools/load/perf_stack.py api --stack h1 --src <candidate>/services/api/src
    python tools/load/perf_stack.py status --stack h1
    python tools/load/perf_stack.py calibrate --cpu 2
    python tools/load/perf_stack.py down --stack h1 [--volumes] [--images]

What differs from production, on purpose:
- The clock is pinned (``--now``, through ``perf_app``/``perf_probe``) so an expired
  generation serves and responses are byte-stable.
- The API source under test is baked into a small image built from ``--image`` (default
  ``ot-perf-api:base``): the tree replaces ``site-packages/opentransit`` exactly where the
  production image installs it, and ``perf_app.py``/``perf_probe.py`` sit beside it. Nothing
  is bind-mounted from Windows onto ``sys.path`` (that costs milliseconds of failed-import
  stat calls per engine request and would falsify CPU numbers). The image tag is a hash of
  the tree, so the source cannot change during a run. ``layout`` in the state says so.
- The generation is the shared read-only volume (``--generation-volume``); Photon gets a
  private copy of its index and the probe a private volume, as in ``perf_dev.py``. ``/tmp``
  is a disk volume as in the task (a tmpfs would be charged to the memory limit).
- Rate limiting is off unless ``--rate-limit 1`` (capacity runs come from one address).

Shapes: ``--cpu 2`` is one vCPU; ``--cpu 2,3`` two vCPUs; ``--cpu 2 --cpu-quota 0.5`` half a
vCPU **shared by the three containers**: they run under one parent cgroup whose CPU quota is
set to 50% of a period (docker's ``--cpus`` would give each container its own half).
``--motis-memory``/``--photon-memory``/``--api-memory``/``--photon-heap`` vary the sizes.

Startup. ``up`` runs the task's start order (MOTIS and Photon together; the verifier once
MOTIS answers; the API once the verifier passed and Photon answers) and records the seconds
of each step and the total to the first ``/readyz`` 200, polled from the generator container
every 0.2 s. Real ECS adds health-check intervals, image pulls and the data copy on top.

``down`` removes only this stack's containers; ``--volumes`` also its private volumes and
``--images`` the source images this tool built. The generation volume is never removed.
State is written to ``<state-dir>/<stack>.json`` for ``perf_run.py``.
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from perf_dev import (
    DEFAULT_NOW,
    ENV,
    JAVA_IMAGE,
    MOTIS_IMAGE,
    PHOTON_JAR,
    bind,
    docker,
    exists,
    volume,
)

REPO = Path(__file__).resolve().parents[2]
LOAD = Path(__file__).resolve().parent
STATE_DIR = Path("C:/ot/perf/harness/stacks")
BUILD_DIR = Path("C:/ot/perf/harness/build")
GEN_WORK = "/work"
ROLES = ("api", "verifier", "photon", "motis", "gen")
PROBES = {
    # The ALB target-group check of the deployment drafts, and a liveness stall indicator.
    "readyz": {
        "path": "/readyz",
        "intervalS": 10,
        "timeoutS": 2,
        "unhealthyThreshold": 2,
    },
    "healthz": {"path": "/healthz", "intervalS": 1, "timeoutS": 2},
}
CALIBRATION = """
import hashlib, json, time
def loop():
    t = time.perf_counter(); x = 0
    for i in range(3_000_000):
        x = (x + i * i) % 1000003
    return (time.perf_counter() - t) * 1000
def sha():
    data = bytes(64 * 1024 * 1024); t = time.perf_counter()
    hashlib.sha256(data).digest()
    return (time.perf_counter() - t) * 1000
a = sorted(loop() for _ in range(5)); b = sorted(sha() for _ in range(5))
print(json.dumps({"pythonLoopMs": {"min": round(a[0], 2), "median": round(a[2], 2)},
                  "sha256Of64MiBMs": {"min": round(b[0], 2), "median": round(b[2], 2)}}))
"""


def names(stack: str) -> dict[str, str]:
    out = {role: f"ot-perf-{stack}-{role}" for role in ROLES}
    out |= {
        "photon_volume": f"ot-perf-{stack}-photon",
        "run_volume": f"ot-perf-{stack}-run",
        "opt_volume": f"ot-perf-{stack}-opt",
        "parent": f"ot-perf-{stack}",
    }
    return out


def parse_cpus(text: str) -> list[int]:
    cpus: list[int] = []
    for part in text.split(","):
        low, _, high = part.partition("-")
        cpus.extend(range(int(low), int(high or low) + 1))
    return cpus


def state_path(stack: str, state_dir: Path = STATE_DIR) -> Path:
    return Path(state_dir) / f"{stack}.json"


def load_state(stack: str, state_dir: Path = STATE_DIR) -> dict:
    path = state_path(stack, state_dir)
    if not path.is_file():
        raise SystemExit(f"no state for stack {stack} ({path}); run `up` first")
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(state: dict, state_dir: Path = STATE_DIR) -> None:
    path = state_path(state["stack"], state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1), encoding="utf-8", newline="\n")


# --------------------------------------------------------------------------- source image


def tree_sha256(src: Path) -> tuple[str, int]:
    """Hash of every file of the ``opentransit`` package (path and content), and the count."""
    digest = hashlib.sha256()
    package = src / "opentransit"
    files = sorted(
        path
        for path in package.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )
    for path in files:
        digest.update(path.relative_to(src).as_posix().encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest(), len(files)


def image_id(reference: str) -> str:
    return docker("image", "inspect", "-f", "{{.Id}}", reference).stdout.strip()


def git_commit(path: Path) -> dict:
    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True, check=False
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    return {
        "commit": git("rev-parse", "HEAD") or None,
        "dirty": bool(git("status", "--porcelain", "--", ".")),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD") or None,
    }


# Packages whose versions decide how the server behaves on the wire and what it costs.
TREE_PACKAGES = ("uvicorn", "uvloop", "httptools", "h11", "httpx", "httpcore", "anyio",
                 "starlette", "fastapi", "pydantic", "pydantic-core", "orjson")  # fmt: skip
TREE_INPUTS = {
    "services/api": ("Dockerfile", ".dockerignore", ".python-version", "pyproject.toml",
                     "uv.lock", "src"),
    "apps/web": ("package.json", "package-lock.json", "tsconfig.json", "vite.config.ts",
                 "index.html", "public", "src"),
}  # fmt: skip
EXPORT_MARKER = "EXPORTED_FROM.json"


def image_facts(reference: str) -> dict:
    """What an API image is: id, environment, command and the versions that matter."""
    raw = json.loads(docker("image", "inspect", reference).stdout)[0]
    env = dict(item.split("=", 1) for item in raw["Config"].get("Env") or [])
    code = (
        "import importlib.metadata as m, json, sys\n"
        "def v(n):\n"
        "    try: return m.version(n)\n"
        "    except m.PackageNotFoundError: return None\n"
        f"print(json.dumps({{'python': sys.version.split()[0], "
        f"'packages': {{n: v(n) for n in {TREE_PACKAGES!r}}}}}))"
    )
    proc = docker(
        "run", "--rm", "--network", "none", "--entrypoint", "/app/.venv/bin/python",
        reference, "-c", code, check=False,
    )  # fmt: skip
    versions = (
        json.loads(proc.stdout)
        if proc.returncode == 0
        else {"error": proc.stderr[-400:]}
    )
    return {
        "image": reference, "imageId": raw["Id"], "repoDigests": raw.get("RepoDigests"),
        "created": raw.get("Created"), "cmd": raw["Config"].get("Cmd"),
        "user": raw["Config"].get("User"), "env": env,
        "envOfInterest": {
            key: value for key, value in sorted(env.items())
            if key.startswith(("UVICORN_", "MALLOC_", "PYTHON", "UV_", "OPENTRANSIT_"))
        },
        "labels": raw["Config"].get("Labels"),
    } | versions  # fmt: skip


def tree_content_sha256(tree: Path) -> tuple[str, int]:
    """Hash of everything the API image is built from (the Dockerfile's two contexts)."""
    digest, count = hashlib.sha256(), 0
    skip = {"__pycache__", "node_modules", "dist", ".venv"}
    for base, names in TREE_INPUTS.items():
        for name in names:
            root = tree / base / name
            files = [root] if root.is_file() else sorted(
                path for path in root.rglob("*")
                if path.is_file() and not skip.intersection(path.parts)
            ) if root.is_dir() else []  # fmt: skip
            for path in files:
                digest.update(path.relative_to(tree).as_posix().encode())
                digest.update(b"\0")
                digest.update(hashlib.sha256(path.read_bytes()).digest())
                count += 1
    return digest.hexdigest(), count


def export_tree(commit: str, out: Path) -> dict:
    """``git archive`` of one commit's ``services/api`` and ``apps/web`` into a new directory
    (the inputs of its API image), with a marker file naming the commit."""
    import io
    import tarfile

    if out.exists():
        raise SystemExit(f"{out} exists; an export is never overwritten")
    full = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", f"{commit}^{{commit}}"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    data = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", full, "services/api", "apps/web"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    out.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(out, filter="data")
    content, count = tree_content_sha256(out)
    marker = {"commit": full, "exportedUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "contentSha256": content, "files": count}  # fmt: skip
    (out / EXPORT_MARKER).write_text(json.dumps(marker, indent=1), encoding="utf-8")
    return marker | {"tree": str(out)}


def build_tree_image(tree: Path) -> dict:
    """The API image of one tree, built from that tree's own ``services/api/Dockerfile``
    and ``uv.lock`` exactly as production builds it (``apps/web`` as the named context).

    Two sources that differ in dependencies or image environment (an event loop package, a
    ``UVICORN_*`` or ``MALLOC_*`` variable) are only compared fairly when each runs in its
    own image. ``tree`` is a repository checkout or an ``export`` directory. The tag is
    ``ot-perf-tree:<commit12>-<content12>``: the commit and a hash of every build input, so
    an uncommitted change gets its own image; an existing tag is reused.
    """
    tree = Path(tree).resolve()
    api, web = tree / "services" / "api", tree / "apps" / "web"
    for path in (api / "Dockerfile", api / "uv.lock", api / "src" / "opentransit", web):
        if not path.exists():
            raise SystemExit(f"--tree {tree}: {path} is missing")
    content, count = tree_content_sha256(tree)
    marker = tree / EXPORT_MARKER
    if marker.is_file():
        exported = json.loads(marker.read_text(encoding="utf-8"))
        git = {"commit": exported["commit"], "dirty": exported["contentSha256"] != content,
               "export": True}  # fmt: skip
    else:
        git = git_commit(tree)
        proc = subprocess.run(
            ["git", "-C", str(tree), "status", "--porcelain", "--", "services/api", "apps/web"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        git["dirty"] = bool(proc.stdout.strip())
    tag = f"ot-perf-tree:{(git.get('commit') or 'nogit')[:12]}-{content[:12]}"
    info = {"tree": str(tree), "git": git, "contentSha256": content, "contentFiles": count,
            "dockerfileSha256": sha256_bytes((api / "Dockerfile").read_bytes()),
            "lockSha256": sha256_bytes((api / "uv.lock").read_bytes()), "built": False}  # fmt: skip
    if not exists("image", tag):
        started = time.time()
        print(f"building {tag} from {api / 'Dockerfile'} ...", flush=True)
        proc = subprocess.run(
            ["docker", "build", "--build-context", f"web={web}", "--label",
             "ot-perf-harness=tree", "--label", f"ot-perf-tree-content={content}",
             "-t", tag, str(api)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=ENV | {"DOCKER_BUILDKIT": "1"}, timeout=3600, check=False,
        )  # fmt: skip
        if proc.returncode != 0:
            raise SystemExit(f"docker build of {tree} failed:\n{proc.stderr[-4000:]}")
        info["built"], info["buildSeconds"] = True, round(time.time() - started, 1)
    return info | image_facts(tag)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_source_image(src: Path, base: str) -> dict:
    """Bake ``src/opentransit`` into ``base`` where the production image installs the package."""
    src = Path(src).resolve()
    if not (src / "opentransit" / "api" / "app.py").is_file():
        raise SystemExit("--src must be a services/api/src directory")
    tree, count = tree_sha256(src)
    tools = hashlib.sha256()
    extras = [LOAD / "perf_app.py", LOAD / "perf_probe.py",
              REPO / "services/api/tools/acceptance-probe-corpus.json"]  # fmt: skip
    for path in extras:
        tools.update(path.read_bytes())
    base_id = image_id(base)
    key = hashlib.sha256(f"{tree}{tools.hexdigest()}{base_id}".encode()).hexdigest()[
        :16
    ]
    tag = f"ot-perf-src:{key}"
    info = {
        "image": tag, "baseImage": base, "baseImageId": base_id, "sourceDir": str(src),
        "sourceTreeSha256": tree, "sourceFiles": count, "git": git_commit(src),
        "layout": "source baked into the image at site-packages/opentransit (production "
                  "layout); perf_app.py and perf_probe.py beside it; no bind mounts",
    }  # fmt: skip
    if exists("image", tag):
        info["imageId"] = image_id(tag)
        return info
    site = docker(
        "run", "--rm", "--network", "none", base, "/app/.venv/bin/python", "-c",
        "import opentransit, os; print(os.path.dirname(os.path.dirname(opentransit.__file__)))",
    ).stdout.strip()  # fmt: skip
    context = BUILD_DIR / key
    if context.exists():
        shutil.rmtree(context)
    shutil.copytree(
        src / "opentransit",
        context / "opentransit",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for path in extras:
        shutil.copy2(path, context / path.name)
    (context / "Dockerfile").write_text(
        f"FROM {base}\nUSER 0\nRUN rm -rf {site}/opentransit /app/src\n"
        f"COPY opentransit {site}/opentransit\n"
        f"COPY perf_app.py perf_probe.py {site}/\n"
        "COPY acceptance-probe-corpus.json /app/perf/acceptance-probe-corpus.json\n"
        "USER 10001\n"
        f'LABEL ot-perf-harness="src" ot-perf-source-sha256="{tree}"\n',
        encoding="utf-8",
        newline="\n",
    )
    proc = subprocess.run(
        ["docker", "build", "--pull=false", "-q", "-t", tag, str(context)],
        capture_output=True, text=True, env=ENV, timeout=900, check=False,
    )  # fmt: skip
    if proc.returncode != 0:
        raise SystemExit(f"docker build failed:\n{proc.stdout}\n{proc.stderr}")
    shutil.rmtree(context, ignore_errors=True)
    info["imageId"] = image_id(tag)
    return info


# --------------------------------------------------------------------------- containers


_TOPOLOGY: dict | None = None


def cpu_topology() -> dict:
    """Which logical CPUs of the Docker VM share a core, as the VM's kernel reports it.

    Two logical CPUs of one core share its execution resources: a busy one slows the other
    (measured here with ``perf_stack.py siblings``), so nothing may run on the sibling of a
    measurement CPU. The VM's numbering is virtual: it says which of its CPUs the
    hypervisor schedules as hyperthreads of one core, not which host core that is.
    """
    global _TOPOLOGY
    if _TOPOLOGY is None:
        proc = docker(
            "run", "--rm", "--network", "none", "alpine:3.20", "sh", "-c",
            "for c in /sys/devices/system/cpu/cpu[0-9]*; do "
            'echo "${c##*cpu} $(cat $c/topology/thread_siblings_list 2>/dev/null)"; done',
            check=False,
        )  # fmt: skip
        siblings = {}
        for line in proc.stdout.splitlines():
            cpu, _, listed = line.partition(" ")
            if cpu.isdigit():
                siblings[int(cpu)] = (
                    sorted(parse_cpus(listed)) if listed else [int(cpu)]
                )
        cores = sorted({tuple(group) for group in siblings.values()})
        _TOPOLOGY = {
            "source": "thread_siblings_list of the Docker VM's kernel",
            "cores": [list(group) for group in cores],
            "smt": any(len(group) > 1 for group in cores),
            "siblingsOf": {str(cpu): group for cpu, group in sorted(siblings.items())},
        }
    return _TOPOLOGY


def same_core(cpus: list[int]) -> set[int]:
    """The given CPUs and every CPU sharing a core with one of them."""
    siblings = cpu_topology()["siblingsOf"]
    return {other for cpu in cpus for other in siblings.get(str(cpu), [cpu])} | set(
        cpus
    )


def default_gen_cpus(cpus: list[int]) -> str:
    """The first whole core after the measured core(s): the generator's default cpuset."""
    taken = same_core(cpus)
    for group in cpu_topology()["cores"]:
        if min(group) > max(taken):
            return ",".join(str(cpu) for cpu in group)
    return f"{max(taken) + 1}-{max(taken) + 2}"


def check_cpus(
    stack: str, cpus: list[int], gen_cpus: list[int], allow_shared: bool
) -> dict:
    """Fail when a container outside this stack is pinned to a measurement CPU, or when
    the generator or another container is pinned to a CPU on the same core as one."""
    ids = docker("ps", "-q").stdout.split()
    rows = (
        docker(
            "inspect", "-f", "{{.Name}}|{{.HostConfig.CpusetCpus}}", *ids
        ).stdout.split()
        if ids
        else []
    )
    own = set(names(stack).values())
    clash, unpinned, on_generator, on_sibling = [], [], [], []
    siblings = same_core(cpus) - set(cpus)
    for row in rows:
        name, _, cpuset = row.partition("|")
        name = name.lstrip("/")
        if name in own:
            continue
        if not cpuset:
            unpinned.append(name)
        elif set(parse_cpus(cpuset)) & set(cpus):
            clash.append(f"{name} ({cpuset})")
        elif set(parse_cpus(cpuset)) & siblings:
            on_sibling.append(f"{name} ({cpuset})")
        elif set(parse_cpus(cpuset)) & set(gen_cpus):
            on_generator.append(f"{name} ({cpuset})")
    if clash and not allow_shared:
        raise SystemExit(
            f"containers pinned to measurement CPU(s) {cpus}: {', '.join(clash)}. "
            "Stop them, choose another --cpu, or pass --allow-shared-cpu for a shakedown."
        )
    generator_on_core = sorted(set(gen_cpus) & siblings)
    if (generator_on_core or on_sibling) and not allow_shared:
        raise SystemExit(
            f"CPU(s) {sorted(siblings)} share a core with measurement CPU(s) {cpus} and "
            f"must stay idle, but the generator is on {generator_on_core} and these "
            f"containers are pinned there: {on_sibling}. Choose --gen-cpus on another core "
            f"(default {default_gen_cpus(cpus)}), stop them, or pass --allow-shared-cpu "
            "for a shakedown."
        )
    return {
        "pinnedToMeasurementCpus": clash,
        "sameCoreAsMeasurementCpus": sorted(siblings),
        "generatorCpusOnMeasuredCore": generator_on_core,
        "pinnedToSameCoreAsMeasurementCpus": on_sibling,
        "pinnedToGeneratorCpus": on_generator,
        "unpinnedContainers": sorted(unpinned),
        "note": "unpinned containers may be scheduled on any CPU; perf_load reports what "
                "ran on the measurement CPUs besides the stack (unattributedMs)",
    }  # fmt: skip


def shape_args(cfg: dict, memory: str) -> list[str]:
    return [
        "--init", "--read-only", "--cap-drop", "ALL", "--memory", memory, "--memory-swap", memory,
        "--cpuset-cpus", cfg["cpuset"], "--cgroup-parent", f"/{names(cfg['stack'])['parent']}",
        "--mount", "type=volume,dst=/tmp",
    ]  # fmt: skip


def gen_exec(
    stack: str, *args: str, stdin: str | None = None, timeout: float = 3600, check=True
):
    """Run perf_load.py inside the stack's generator container."""
    proc = subprocess.run(
        ["docker", "exec", "-i", names(stack)["gen"], "/app/.venv/bin/python",
         f"{GEN_WORK}/perf_load.py", *args],
        input=stdin, capture_output=True, text=True, encoding="utf-8", env=ENV, timeout=timeout,
        check=False,
    )  # fmt: skip
    if check and proc.returncode != 0:
        raise SystemExit(
            f"generator {args[:1]} failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}"
        )
    return proc


def gen_wait(stack: str, url: str, timeout: float) -> float:
    proc = gen_exec(stack, "wait", "--url", url, "--timeout", str(timeout), check=False,
                    timeout=timeout + 30)  # fmt: skip
    seconds = json.loads(proc.stdout or "{}").get("readySeconds")
    if seconds is None:
        raise SystemExit(f"{url} not ready after {timeout:.0f} s")
    return seconds


def push_tools(stack: str) -> None:
    docker(
        "cp",
        str(LOAD / "perf_load.py"),
        f"{names(stack)['gen']}:{GEN_WORK}/perf_load.py",
    )


def cgroup_paths(stack: str, roles=("motis", "photon", "api")) -> dict:
    n = names(stack)
    groups = {"task": n["parent"]}
    for role in roles:
        full = docker("inspect", "-f", "{{.Id}}", n[role], check=False).stdout.strip()
        if full:
            groups[role] = f"{n['parent']}/{full}"
    return groups


def set_quota(stack: str, quota: float | None) -> None:
    """A CPU quota shared by the whole task: written to the parent cgroup of its containers."""
    parent = names(stack)["parent"]
    value = "-1" if quota is None else str(int(quota * 100000))
    script = (
        f"for f in /hostcg/cpu/{parent}/cpu.cfs_quota_us; do echo {value} > $f; done; "
        f"cat /hostcg/cpu/{parent}/cpu.cfs_quota_us"
        if not _cgroup_v2()
        else f"echo '{'max' if quota is None else value} 100000' > /hostcg/{parent}/cpu.max; "
        f"cat /hostcg/{parent}/cpu.max"
    )
    proc = docker(
        "run", "--rm", "--privileged", "--cgroupns", "host", "--network", "none",
        "-v", "/sys/fs/cgroup:/hostcg", "alpine:3.20", "sh", "-c", script,
    )  # fmt: skip
    print(f"task CPU quota ({parent}): {proc.stdout.strip()}", flush=True)


def _cgroup_v2() -> bool:
    return docker("info", "-f", "{{.CgroupVersion}}").stdout.strip() == "2"


def start_engines(cfg: dict) -> dict:
    n = names(cfg["stack"])
    timings = {}
    if not exists("volume", cfg["generation_volume"]):
        raise SystemExit(
            f"generation volume {cfg['generation_volume']} is missing (perf_dev.py)"
        )
    generation = volume(cfg["generation_volume"], "/generation", True)
    if not exists("volume", n["photon_volume"]):
        docker("volume", "create", n["photon_volume"])
        docker(
            "run", "--rm", "--user", "0:0", "--network", "none", *generation,
            *volume(n["photon_volume"], "/photon_data"), "alpine:3.20", "sh", "-c",
            "cp -a /generation/photon/. /photon_data/ && chown -R 10001:10001 /photon_data"
            " && chmod 0750 /photon_data",
        )  # fmt: skip
    if not exists("volume", n["opt_volume"]):
        docker("volume", "create", n["opt_volume"])
        docker(
            "run", "--rm", "--user", "0:0", "--network", "none",
            *bind(PHOTON_JAR, "/in/photon.jar"), *volume(n["opt_volume"], "/out"),
            "alpine:3.20", "sh", "-c", "cp /in/photon.jar /out/photon-1.3.0.jar && chmod 0444 /out/*",
        )  # fmt: skip
    for name in (n["run_volume"],):
        if exists("volume", name):
            docker("volume", "rm", name)
        docker("volume", "create", name)
        docker(
            "run", "--rm", "--user", "0:0", "--network", "none", *volume(name, "/run/ot"),
            "alpine:3.20", "sh", "-c", "chown 10001:10001 /run/ot",
        )  # fmt: skip
    base = cfg["port_base"]
    started = time.time()
    docker(
        "run", "--detach", "--name", n["motis"], "--user", "10001",
        *shape_args(cfg, cfg["motis_memory"]),
        "--publish", f"127.0.0.1:{base}:8000", "--publish", f"127.0.0.1:{base + 1}:8080",
        *generation, MOTIS_IMAGE, "/motis", "server", "-d", "/generation/motis",
    )  # fmt: skip
    if cfg.get("cpu_quota"):
        set_quota(cfg["stack"], cfg["cpu_quota"])
    heap = cfg["photon_heap"]
    docker(
        "run", "--detach", "--name", n["photon"], "--user", "10001",
        *shape_args(cfg, cfg["photon_memory"]), "--network", f"container:{n['motis']}",
        *volume(n["photon_volume"], "/photon_data"), *volume(n["opt_volume"], "/opt/photon", True),
        JAVA_IMAGE, "java", "-Xms256m", f"-Xmx{heap}", "-jar", "/opt/photon/photon-1.3.0.jar",
        "-data-dir", "/photon_data", "serve", "-listen-ip", "127.0.0.1", "-listen-port", "2322",
    )  # fmt: skip
    docker(
        "run", "--detach", "--name", n["gen"], "--init", "--user", "0", "--memory", "3g",
        "--cpuset-cpus", cfg["gen_cpuset"], "--network", f"container:{n['motis']}",
        # Host cgroup tree (read-only) and host process ids: the generator reads the
        # server containers' CPU and memory counters and their processes' RssAnon/RssFile
        # from its own CPUs, without running anything inside the measured containers.
        "--cgroupns", "host", "--pid", "host", "-v", "/sys/fs/cgroup:/hostcg:ro",
        "--workdir", GEN_WORK,
        "--entrypoint", "sleep", cfg["base_image"], "infinity",
    )  # fmt: skip
    push_tools(cfg["stack"])
    plan = (
        "http://127.0.0.1:8080/api/v6/plan?fromPlace=32.0836,34.7981&toPlace=32.0838,34.8044"
        f"&time={cfg['now'].replace('+', '%2B')}"
    )
    gen_wait(cfg["stack"], plan, 900)
    timings["motisReadyS"] = round(time.time() - started, 1)
    return {"startedAt": started, "timings": timings}


def run_verifier(cfg: dict, image: str) -> float:
    """The task's verifier (the structural probe) on the pinned clock; returns its seconds."""
    n = names(cfg["stack"])
    docker(
        "run", "--rm", "--user", "0:0", "--network", "none", *volume(n["run_volume"], "/run/ot"),
        "alpine:3.20", "sh", "-c", "rm -f /run/ot/probe.json",
    )  # fmt: skip
    docker("rm", "-f", "-v", n["verifier"], check=False)
    started = time.time()
    proc = docker(
        "run", "--name", n["verifier"], "--user", "10001", *shape_args(cfg, "192m"),
        "--network", f"container:{n['motis']}",
        "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "TMPDIR=/run/opentransit",
        "--env", f"OT_PERF_NOW={cfg['now']}",
        *volume(cfg["generation_volume"], "/generation", True),
        *volume(n["run_volume"], "/run/opentransit"),
        image, "/app/.venv/bin/python", "-m", "perf_probe",
        "--generation", "/generation", "--engine-url", "http://127.0.0.1:8080",
        "--corpus", "/app/perf/acceptance-probe-corpus.json",
        "--output", "/run/opentransit/probe.json",
        check=False, timeout=3600,
    )  # fmt: skip
    seconds = time.time() - started
    docker("rm", "-f", "-v", n["verifier"], check=False)
    if proc.returncode != 0:
        raise SystemExit(
            f"verifier failed:\n{proc.stdout[-1500:]}\n{proc.stderr[-3000:]}"
        )
    return round(seconds, 1)


def start_api(cfg: dict, image: str, timeout: float = 1800) -> float:
    """(Re)start the API container on the measurement CPUs; returns seconds to /readyz 200."""
    n = names(cfg["stack"])
    docker("rm", "-f", "-v", n["api"], check=False)
    env = {
        "OPENTRANSIT_MANIFEST": "/generation/manifest.json",
        "OPENTRANSIT_MOTIS_URL": "http://127.0.0.1:8080",
        "OPENTRANSIT_PROBE": "/run/opentransit/probe.json",
        "OPENTRANSIT_RATE_LIMIT_ENABLED": str(cfg["rate_limit"]),
        "OPENTRANSIT_TRUSTED_PROXIES": "127.0.0.1/32",
        "OPENTRANSIT_CLIENT_DIR": "/app/client",
        "OPENTRANSIT_PHOTON_ADMIN_URL": "http://127.0.0.1:9201",
        "OPENTRANSIT_PHOTON_URL": "http://127.0.0.1:2322",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OT_PERF_NOW": cfg["now"],
    }
    for item in cfg.get("env") or []:
        key, _, value = item.partition("=")
        env[key] = value
    command = cfg.get("command") or [
        "/app/.venv/bin/uvicorn", "perf_app:create_app", "--factory", "--host", "0.0.0.0",
        "--port", "8000", "--no-access-log", "--log-level", "info",
        "--timeout-graceful-shutdown", "25",
    ]  # fmt: skip
    started = time.time()
    docker(
        "run", "--detach", "--name", n["api"], "--user", "10001",
        *shape_args(cfg, cfg["api_memory"]), "--network", f"container:{n['motis']}",
        *[part for key, value in env.items() for part in ("--env", f"{key}={value}")],
        *volume(cfg["generation_volume"], "/generation", True),
        *volume(n["run_volume"], "/run/opentransit", True),
        image, *command,
    )  # fmt: skip
    proc = gen_exec(cfg["stack"], "wait", "--url", "http://127.0.0.1:8000/readyz",
                    "--timeout", str(timeout), check=False, timeout=timeout + 30)  # fmt: skip
    if proc.returncode != 0:
        logs = docker("logs", "--tail", "60", n["api"], check=False)
        raise SystemExit(
            f"API not ready:\n{logs.stdout[-3000:]}\n{logs.stderr[-3000:]}"
        )
    return round(time.time() - started, 1)


def import_cost(stack: str) -> dict:
    """Microseconds of one failed import inside the API container (layout sanity check)."""
    proc = docker(
        "exec", names(stack)["api"], "/app/.venv/bin/python", "-c",
        "import sys, time\nt = time.perf_counter()\n"
        "for _ in range(200):\n    try:\n        import ot_perf_absent_module\n"
        "    except ImportError:\n        pass\n"
        "print(round((time.perf_counter() - t) / 200 * 1e6, 1), len(sys.path))",
        check=False,
    )  # fmt: skip
    parts = proc.stdout.split()
    return {
        "failedImportMicroseconds": float(parts[0]) if parts else None,
        "sysPathEntries": int(parts[1]) if len(parts) > 1 else None,
        "note": "tens of microseconds expected; milliseconds mean a slow mount on sys.path",
    }


def calibrate(cpus: str, image: str = "ot-perf-api:base") -> dict:
    """A fixed CPU micro-benchmark on the measurement CPU: detects a slow core or a busy host."""
    proc = docker(
        "run", "--rm", "--network", "none", "--cpuset-cpus", cpus.split(",")[0].split("-")[0],
        image, "/app/.venv/bin/python", "-c", CALIBRATION,
    )  # fmt: skip
    return json.loads(proc.stdout)


HYPERVISOR_SCHEDULERS = {
    1: "classic, SMT disabled",
    2: "classic",
    3: "core: sibling virtual CPUs share one host core",
    4: "root: the Windows scheduler places every virtual CPU on any host CPU",
}


def hypervisor_scheduler() -> dict | None:
    """The Hyper-V scheduler type of a Windows host (it decides whether the VM's CPU
    numbering means anything for host cores), or None where it cannot be read."""
    if sys.platform != "win32":
        return None
    query = (
        "(Get-WinEvent -FilterHashtable @{ProviderName="
        "'Microsoft-Windows-Hyper-V-Hypervisor'; ID=2} -MaxEvents 1).Message"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", query],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"0x([0-9a-fA-F]+)", proc.stdout)
    if not found:
        return None
    kind = int(found.group(1), 16)
    return {"type": kind, "meaning": HYPERVISOR_SCHEDULERS.get(kind)}


def measure_siblings(cpu: str, others: str, image: str, rounds: int = 3) -> dict:
    """The calibration loop on ``cpu`` alone and with each of ``others`` kept busy: whether
    two logical CPUs share a core is what the slowdown shows, whatever the VM reports."""
    busy_name = "ot-perf-siblings-busy"
    out = {"cpu": cpu, "reported": cpu_topology()["siblingsOf"].get(cpu), "rounds": rounds,
           "alone": [], "withBusy": {}}  # fmt: skip

    def loop() -> float:
        return calibrate(cpu, image)["pythonLoopMs"]["min"]

    for _ in range(rounds):
        out["alone"].append(loop())
        for other in parse_cpus(others):
            docker("rm", "-f", busy_name, check=False)
            docker(
                "run", "--detach", "--name", busy_name, "--network", "none",
                "--cpuset-cpus", str(other), image, "/app/.venv/bin/python", "-c",
                "while True: pass",
            )  # fmt: skip
            try:
                time.sleep(1.0)
                out["withBusy"].setdefault(str(other), []).append(loop())
            finally:
                docker("rm", "-f", busy_name, check=False)
    base = min(out["alone"])
    out["slowdown"] = {
        other: round(min(values) / base, 3) for other, values in out["withBusy"].items()
    }
    out["note"] = "slowdown: best loop time with that CPU busy / best loop time alone"
    return out


def host_facts() -> dict:
    info = json.loads(docker("info", "-f", "{{json .}}").stdout)
    facts = {
        "dockerServerVersion": info.get("ServerVersion"),
        "vmCpus": info.get("NCPU"),
        "vmMemoryBytes": info.get("MemTotal"),
        "kernel": info.get("KernelVersion"),
        "cgroupVersion": info.get("CgroupVersion"),
        "operatingSystem": info.get("OperatingSystem"),
    }
    proc = docker(
        "run", "--rm", "--network", "none", "alpine:3.20", "sh", "-c",
        "grep -m1 'model name' /proc/cpuinfo | cut -d: -f2",
        check=False,
    )  # fmt: skip
    facts["cpuModel"] = proc.stdout.strip() or None
    facts["cpuTopology"] = cpu_topology()
    facts["hypervisorScheduler"] = hypervisor_scheduler()
    return facts


def stack_up(cfg: dict, state_dir: Path = STATE_DIR) -> dict:
    n = names(cfg["stack"])
    for role in ROLES:
        if exists("container", n[role]):
            raise SystemExit(
                f"{n[role]} exists; run `down --stack {cfg['stack']}` first"
            )
    neighbours = check_cpus(
        cfg["stack"], parse_cpus(cfg["cpuset"]), parse_cpus(cfg["gen_cpuset"]),
        cfg.get("allow_shared_cpu", False),
    )  # fmt: skip
    source = build_source_image(Path(cfg["src"]), cfg["base_image"])
    print(f"source image {source['image']} ({source['sourceFiles']} files)", flush=True)
    calibration = calibrate(cfg["cpuset"], cfg["base_image"])
    engines = start_engines(cfg)
    timings = engines["timings"]
    print(f"MOTIS ready ({timings['motisReadyS']} s); verifier...", flush=True)
    timings["verifierS"] = run_verifier(cfg, source["image"])
    gen_wait(cfg["stack"], "http://127.0.0.1:2322/status", 900)
    # Polled only after the verifier finished, so this is an upper bound for Photon alone.
    timings["photonReadyBySinceStartS"] = round(time.time() - engines["startedAt"], 1)
    print(f"verifier {timings['verifierS']} s; Photon ready; API...", flush=True)
    timings["apiReadyS"] = start_api(cfg, source["image"])
    timings["totalToReadyS"] = round(time.time() - engines["startedAt"], 1)
    state = {
        "stack": cfg["stack"],
        "config": cfg,
        "names": n,
        "source": source,
        "builtImages": [source["image"]],
        "startup": timings
        | {
            "note": "task start order on the pinned CPU(s); data already on disk; pinned clock"
        },
        "calibrationAtStart": calibration,
        "neighbours": neighbours,
        "cgroups": {
            "root": "/hostcg",
            "groups": cgroup_paths(cfg["stack"]),
            "stack": ["motis", "photon", "api"],
            "cpus": parse_cpus(cfg["cpuset"]),
        },
        "targets": {
            "api": {"host": "127.0.0.1", "port": 8000},
            "motis": {"host": "127.0.0.1", "port": 8080},
            "photon": {"host": "127.0.0.1", "port": 2322},
        },
        "hostUrls": {
            "api": f"http://127.0.0.1:{cfg['port_base']}",
            "motis": f"http://127.0.0.1:{cfg['port_base'] + 1}",
        },
        "probes": PROBES,
        "importCost": import_cost(cfg["stack"]),
        "images": {
            "motis": MOTIS_IMAGE,
            "java": JAVA_IMAGE,
            "photonJar": str(PHOTON_JAR),
            "apiBase": cfg["base_image"],
        },
        "host": host_facts(),
        "createdUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    save_state(state, state_dir)
    return state


def api_swap(
    stack: str, src: str, verify: bool, state_dir: Path = STATE_DIR, **overrides
) -> dict:
    """Replace only the API (another source tree) on a running stack; engines stay warm."""
    state = load_state(stack, state_dir)
    cfg = state["config"] | {
        key: value for key, value in overrides.items() if value is not None
    }
    cfg["src"] = src
    source = build_source_image(Path(src), cfg["base_image"])
    timings = {}
    if verify:
        docker("rm", "-f", "-v", names(stack)["api"], check=False)
        timings["verifierS"] = run_verifier(cfg, source["image"])
    timings["apiReadyS"] = start_api(cfg, source["image"])
    state["config"], state["source"] = cfg, source
    state["builtImages"] = sorted({*state.get("builtImages", []), source["image"]})
    state["restart"] = timings | {"note": "API replaced on warm engines"}
    state["cgroups"]["groups"] = cgroup_paths(stack)
    state["importCost"] = import_cost(stack)
    save_state(state, state_dir)
    return state


def stack_down(
    stack: str, volumes: bool, images: bool, state_dir: Path = STATE_DIR
) -> None:
    n = names(stack)
    for role in ROLES:
        docker("rm", "-f", "-v", n[role], check=False)
    if volumes:
        for key in ("photon_volume", "run_volume", "opt_volume"):
            docker("volume", "rm", n[key], check=False)
    if images and state_path(stack, state_dir).is_file():
        # Only the per-source images this stack built (another stack may share one: docker
        # refuses to remove an image a container still uses, which is the wanted outcome).
        for tag in load_state(stack, state_dir).get("builtImages", []):
            docker("rmi", tag, check=False)
    state_path(stack, state_dir).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def shape(p):
        p.add_argument("--stack", default="h1", help="containers are ot-perf-<stack>-*")
        p.add_argument("--state-dir", type=Path, default=STATE_DIR)

    up = sub.add_parser("up")
    shape(up)
    up.add_argument("--src", required=True, help="a services/api/src directory")
    up.add_argument("--cpu", default="2", help="measurement cpuset, e.g. 2 or 2,3")
    up.add_argument(
        "--gen-cpus", help="generator cpuset (default: the next whole core)"
    )
    up.add_argument("--cpu-quota", type=float, help="task-wide CPU quota, e.g. 0.5")
    up.add_argument(
        "--port-base", type=int, default=8700, help="host ports base (API), +1 MOTIS"
    )
    up.add_argument("--generation-volume", default="ot-perf-dev-generation")
    up.add_argument(
        "--image", default="ot-perf-api:base", help="dependency image to build on"
    )
    up.add_argument("--now", default=DEFAULT_NOW)
    up.add_argument("--rate-limit", default="0", choices=["0", "1"])
    up.add_argument("--motis-memory", default="1280m")
    up.add_argument("--photon-memory", default="768m")
    up.add_argument("--photon-heap", default="512m")
    up.add_argument("--api-memory", default="512m")
    up.add_argument(
        "--env", action="append", help="extra KEY=VALUE for the API container"
    )
    up.add_argument("--allow-shared-cpu", action="store_true")
    up.add_argument("command", nargs="*", help="replace the API command")

    api = sub.add_parser("api")
    shape(api)
    api.add_argument("--src", required=True)
    api.add_argument("--verify", action="store_true", help="re-run the verifier first")
    api.add_argument("--rate-limit", choices=["0", "1"])
    api.add_argument("--now")
    api.add_argument("--env", action="append")
    api.add_argument("command", nargs="*")

    down = sub.add_parser("down")
    shape(down)
    down.add_argument("--volumes", action="store_true")
    down.add_argument("--images", action="store_true")

    status = sub.add_parser("status")
    shape(status)

    export = sub.add_parser("export", help="git archive of a commit's image inputs")
    export.add_argument("--commit", required=True)
    export.add_argument("--out", required=True, type=Path)
    image = sub.add_parser("image", help="build (or find) the API image of a tree")
    image.add_argument("--tree", required=True, type=Path)
    sib = sub.add_parser(
        "siblings", help="measure how much a busy CPU slows the loop on another"
    )
    sib.add_argument("--cpu", required=True, help="the CPU that runs the timed loop")
    sib.add_argument("--others", required=True, help="CPUs to keep busy, one at a time")
    sib.add_argument("--image", default="ot-perf-api:base")
    sib.add_argument("--rounds", type=int, default=3)
    cal = sub.add_parser("calibrate")
    cal.add_argument("--cpu", default="2")

    args = parser.parse_args()
    if args.cmd == "up":
        cpus = parse_cpus(args.cpu)
        cfg = {
            "stack": args.stack, "src": args.src, "cpuset": args.cpu,
            "gen_cpuset": args.gen_cpus or default_gen_cpus(cpus),
            "cpu_quota": args.cpu_quota, "port_base": args.port_base,
            "generation_volume": args.generation_volume, "base_image": args.image,
            "now": args.now, "rate_limit": args.rate_limit, "motis_memory": args.motis_memory,
            "photon_memory": args.photon_memory, "photon_heap": args.photon_heap,
            "api_memory": args.api_memory, "env": args.env, "command": args.command or None,
            "allow_shared_cpu": args.allow_shared_cpu,
        }  # fmt: skip
        state = stack_up(cfg, args.state_dir)
        print(json.dumps({k: state[k] for k in ("stack", "startup", "source", "hostUrls",
                                                "calibrationAtStart", "importCost")}, indent=1))  # fmt: skip
    elif args.cmd == "api":
        state = api_swap(
            args.stack, args.src, args.verify, args.state_dir, rate_limit=args.rate_limit,
            now=args.now, env=args.env, command=args.command or None,
        )  # fmt: skip
        print(
            json.dumps(
                {"restart": state["restart"], "source": state["source"]}, indent=1
            )
        )
    elif args.cmd == "down":
        stack_down(args.stack, args.volumes, args.images, args.state_dir)
    elif args.cmd == "status":
        print(json.dumps(load_state(args.stack, args.state_dir), indent=1))
    elif args.cmd == "export":
        print(json.dumps(export_tree(args.commit, args.out), indent=1))
    elif args.cmd == "image":
        print(json.dumps(build_tree_image(args.tree), indent=1))
    elif args.cmd == "siblings":
        print(
            json.dumps(
                measure_siblings(args.cpu, args.others, args.image, args.rounds),
                indent=1,
            )
        )
    elif args.cmd == "calibrate":
        print(json.dumps(calibrate(args.cpu), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
