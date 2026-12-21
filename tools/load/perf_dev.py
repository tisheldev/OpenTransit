"""Shared development engines for performance work: one MOTIS and one Photon, many APIs.

Measurement tooling only (not part of any image, not acceptance evidence). It serves an
existing generation from a Docker volume (native ext4 speed instead of the Windows share),
runs the structural probe once, and lets several API containers, each with its own source
tree and port, share those engines. The clock is pinned (``--now``), so an expired
generation still serves and responses are byte-stable apart from ``requestId``.

    python tools/load/perf_dev.py engines-up --generation C:/ot/generations/20261114
    python tools/load/perf_dev.py api-up --name a1 --port 8601 --src services/api/src
    python tools/load/perf_dev.py api-down --name a1
    python tools/load/perf_dev.py engines-down          # containers only; volumes stay

Engine: http://127.0.0.1:59181 (MOTIS). API ports 8600-8639 are published by the MOTIS
container, whose network namespace every API container joins (as in the Fargate task).
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from urllib.parse import quote
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MOTIS_IMAGE = (
    "ghcr.io/motis-project/motis@"
    "sha256:6055f51eec43eeed28524037ca0161b96efe9cd05728eaa9ac04c20c2826d330"
)
JAVA_IMAGE = (
    "eclipse-temurin:21.0.12.1_1-jre@"
    "sha256:628467024d428251da635661936d6180717b1ac1119d41c76d28a03b7293c43c"
)
PHOTON_JAR = Path(
    "C:/Users/nhenr/.codex/worktrees/8007/OpenTransit/.runtime/m4-photon-spike-20260930/"
    "photon-1.3.0.jar"
)
DEFAULT_NOW = "2026-11-15T10:00:00+02:00"
PORTS = (8600, 8639)
ENV = {**os.environ, "MSYS_NO_PATHCONV": "1"}


def docker(
    *args: str, check: bool = True, timeout: float = 600
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, env=ENV
    )
    if check and proc.returncode != 0:
        raise SystemExit(
            f"docker {' '.join(args[:3])} failed:\n{proc.stdout}\n{proc.stderr}"
        )
    return proc


def exists(kind: str, name: str) -> bool:
    return docker(kind, "inspect", name, check=False).returncode == 0


def bind(source: Path, target: str, readonly: bool = True) -> list[str]:
    text = Path(source).resolve().as_posix()
    return [
        "--mount",
        f"type=bind,src={text},dst={target}" + (",readonly" if readonly else ""),
    ]


def volume(name: str, target: str, readonly: bool = False) -> list[str]:
    return [
        "--mount",
        f"type=volume,src={name},dst={target}" + (",readonly" if readonly else ""),
    ]


def wait(what: str, probe, timeout: float) -> float:
    started = time.time()
    while time.time() - started < timeout:
        if probe():
            return time.time() - started
        time.sleep(1)
    raise SystemExit(f"{what} not ready after {timeout:.0f} s")


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return response.status == 200
    except OSError:
        return False


def names(stack: str) -> dict[str, str]:
    return {
        "generation": f"ot-perf-{stack}-generation",
        "photon": f"ot-perf-{stack}-photon",
        "run": f"ot-perf-{stack}-run",
        "motis_c": f"ot-perf-{stack}-motis",
        "photon_c": f"ot-perf-{stack}-photon",
    }


def engines_up(args) -> None:
    n = names(args.stack)
    generation = Path(args.generation)
    if not (generation / "manifest.json").is_file():
        raise SystemExit("--generation must be a complete generation directory")
    if not exists("volume", n["generation"]):
        docker("volume", "create", n["generation"])
        print("copying the generation into a volume (once)...", flush=True)
        docker(
            "run", "--rm", "--user", "0:0", "--network", "none",
            *volume(n["generation"], "/generation"), *bind(generation, "/src"),
            "alpine:3.20", "sh", "-c",
            "cp -a /src/. /generation/ && chown -R 10001:10001 /generation",
            timeout=1800,
        )  # fmt: skip
    for name in (n["photon"], n["run"]):
        fresh = not exists("volume", name)
        if fresh:
            docker("volume", "create", name)
        if fresh and name == n["photon"]:
            docker(
                "run", "--rm", "--user", "0:0", "--network", "none",
                *volume(n["generation"], "/generation", True), *volume(name, "/photon_data"),
                "alpine:3.20", "sh", "-c",
                "cp -a /generation/photon/. /photon_data/ && chown -R 10001:10001 /photon_data"
                " && chmod 0750 /photon_data",
            )  # fmt: skip
        if fresh and name == n["run"]:
            docker(
                "run", "--rm", "--user", "0:0", "--network", "none", *volume(name, "/run/ot"),
                "alpine:3.20", "sh", "-c", "chown 10001:10001 /run/ot",
            )  # fmt: skip
    cpus = ["--cpuset-cpus", args.cpuset] if args.cpuset else []
    if not exists("container", n["motis_c"]):
        docker(
            "run", "--detach", "--name", n["motis_c"], "--init", "--user", "10001",
            "--memory", args.motis_memory, "--memory-swap", args.motis_memory, *cpus,
            "--tmpfs", "/tmp", "--publish", f"127.0.0.1:{args.engine_port}:8080",
            "--publish", f"127.0.0.1:{PORTS[0]}-{PORTS[1]}:{PORTS[0]}-{PORTS[1]}",
            *volume(n["generation"], "/generation", True),
            MOTIS_IMAGE, "/motis", "server", "-d", "/generation/motis",
        )  # fmt: skip
    took = wait(
        "MOTIS",
        lambda: http_ok(
            f"http://127.0.0.1:{args.engine_port}/api/v6/plan"
            "?fromPlace=32.0836,34.7981&toPlace=32.0838,34.8044"
            f"&time={quote(args.now)}"
        ),
        600,
    )
    print(f"MOTIS ready on 127.0.0.1:{args.engine_port} ({took:.0f} s)", flush=True)
    if not exists("container", n["photon_c"]):
        docker(
            "run", "--detach", "--name", n["photon_c"], "--init", "--user", "10001:10001",
            "--memory", args.photon_memory, "--memory-swap", args.photon_memory, *cpus,
            "--tmpfs", "/tmp", "--network", f"container:{n['motis_c']}",
            *volume(n["photon"], "/photon_data"),
            *bind(PHOTON_JAR, "/opt/photon/photon-1.3.0.jar"),
            JAVA_IMAGE, "java", "-Xms256m", "-Xmx512m", "-jar", "/opt/photon/photon-1.3.0.jar",
            "-data-dir", "/photon_data", "serve", "-listen-ip", "127.0.0.1",
            "-listen-port", "2322",
        )  # fmt: skip
    took = wait(
        "Photon",
        lambda: (
            docker(
                "exec",
                n["photon_c"],
                "curl",
                "-fsS",
                "http://127.0.0.1:2322/status",
                check=False,
            ).returncode
            == 0
        ),
        900,
    )
    print(f"Photon ready ({took:.0f} s)", flush=True)
    has_probe = docker(
        "run", "--rm", "--network", "none", *volume(n["run"], "/run/ot", True),
        "alpine:3.20", "test", "-f", "/run/ot/probe.json", check=False,
    ).returncode == 0  # fmt: skip
    if not has_probe:
        print("probing (verifies every artifact; about two minutes)...", flush=True)
        proc = docker(
            "run", "--rm", "--user", "10001", "--network", f"container:{n['motis_c']}", *cpus,
            "--env", "PYTHONPATH=/src:/loadtools", "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--env", f"OT_PERF_NOW={args.now}", "--env", "TMPDIR=/run/opentransit",
            *volume(n["generation"], "/generation", True), *volume(n["run"], "/run/opentransit"),
            *bind(REPO / "services/api/src", "/src"), *bind(REPO / "tools/load", "/loadtools"),
            *bind(REPO / "services/api/tools", "/apitools"),
            args.image, "/app/.venv/bin/python", "/loadtools/perf_probe.py",
            "--generation", "/generation", "--engine-url", "http://127.0.0.1:8080",
            "--corpus", "/apitools/acceptance-probe-corpus.json",
            "--output", "/run/opentransit/probe.json",
            check=False, timeout=3600,
        )  # fmt: skip
        print(proc.stdout.strip(), proc.stderr.strip()[-2000:], flush=True)
        if proc.returncode != 0:
            raise SystemExit("probe failed")
    print(
        json.dumps({"stack": args.stack, "now": args.now, "engine": args.engine_port})
    )


def api_up(args) -> None:
    n = names(args.stack)
    if not PORTS[0] <= args.port <= PORTS[1]:
        raise SystemExit(f"--port must be within {PORTS[0]}-{PORTS[1]}")
    name = f"ot-perf-{args.stack}-api-{args.name}"
    if exists("container", name):
        docker("rm", "-f", name)
    src = Path(args.src).resolve()
    if not (src / "opentransit").is_dir():
        raise SystemExit("--src must be a services/api/src directory")
    extra: list[str] = []
    for item in args.env or []:
        extra += ["--env", item]
    for item in args.docker_arg or []:
        extra += item.split(" ")
    cpus = ["--cpuset-cpus", args.cpuset] if args.cpuset else []
    command = args.command or [
        "/app/.venv/bin/uvicorn", "perf_app:create_app", "--factory", "--host", "0.0.0.0",
        "--port", str(args.port), "--no-access-log", "--log-level", "info",
        "--timeout-graceful-shutdown", "25",
    ]  # fmt: skip
    docker(
        "run", "--detach", "--name", name, "--init", "--user", "10001", "--read-only",
        "--tmpfs", "/tmp", "--memory", args.memory, "--memory-swap", args.memory, *cpus,
        "--network", f"container:{n['motis_c']}",
        "--env", "PYTHONPATH=/src:/loadtools", "--env", "PYTHONDONTWRITEBYTECODE=1",
        "--env", f"OT_PERF_NOW={args.now}",
        "--env", "OPENTRANSIT_MANIFEST=/generation/manifest.json",
        "--env", "OPENTRANSIT_MOTIS_URL=http://127.0.0.1:8080",
        "--env", "OPENTRANSIT_PROBE=/run/opentransit/probe.json",
        "--env", f"OPENTRANSIT_RATE_LIMIT_ENABLED={args.rate_limit}",
        "--env", "OPENTRANSIT_PHOTON_ADMIN_URL=http://127.0.0.1:9201",
        "--env", "OPENTRANSIT_PHOTON_URL=http://127.0.0.1:2322",
        *extra,
        *volume(n["generation"], "/generation", True),
        *volume(n["run"], "/run/opentransit", True),
        *bind(src, "/src"), *bind(Path(args.loadtools).resolve(), "/loadtools"),
        args.image, *command,
    )  # fmt: skip
    if args.no_wait:
        print(name)
        return
    started = time.time()

    def ready() -> bool:
        state = docker(
            "inspect", "-f", "{{.State.Running}}", name, check=False
        ).stdout.strip()
        if state != "true":
            logs = docker("logs", "--tail", "40", name, check=False)
            raise SystemExit(f"{name} exited:\n{logs.stdout}\n{logs.stderr}")
        return http_ok(f"http://127.0.0.1:{args.port}/readyz")

    wait("API /readyz", ready, args.timeout)
    print(
        json.dumps(
            {
                "container": name,
                "url": f"http://127.0.0.1:{args.port}",
                "readySeconds": round(time.time() - started, 1),
            }
        )
    )


def api_down(args) -> None:
    docker("rm", "-f", f"ot-perf-{args.stack}-api-{args.name}", check=False)


def engines_down(args) -> None:
    n = names(args.stack)
    listing = docker("ps", "-a", "--format", "{{.Names}}").stdout.split()
    for name in listing:
        if name.startswith(f"ot-perf-{args.stack}-api-") or name in (
            n["photon_c"],
            n["motis_c"],
        ):
            docker("rm", "-f", name, check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument(
            "--stack", default="dev", help="names containers/volumes ot-perf-<stack>-*"
        )
        p.add_argument(
            "--now", default=DEFAULT_NOW, help="pinned clock (ISO with offset)"
        )
        p.add_argument(
            "--image", default="ot-perf-api:base", help="API image (deps only)"
        )
        p.add_argument("--cpuset", help="docker --cpuset-cpus for these containers")

    up = sub.add_parser("engines-up")
    common(up)
    up.add_argument("--generation", required=True)
    up.add_argument("--engine-port", type=int, default=59181)
    up.add_argument("--motis-memory", default="3g")
    up.add_argument("--photon-memory", default="1g")
    up.set_defaults(fn=engines_up)

    api = sub.add_parser("api-up")
    common(api)
    api.add_argument("--name", required=True)
    api.add_argument("--port", type=int, required=True)
    api.add_argument("--src", default=str(REPO / "services/api/src"))
    api.add_argument("--loadtools", default=str(REPO / "tools/load"))
    api.add_argument("--memory", default="1g")
    api.add_argument("--rate-limit", default="0", choices=["0", "1"])
    api.add_argument(
        "--env", action="append", help="extra KEY=VALUE for the API container"
    )
    api.add_argument("--docker-arg", action="append", help="extra docker run arguments")
    api.add_argument("--timeout", type=float, default=1800)
    api.add_argument("--no-wait", action="store_true")
    api.add_argument("command", nargs="*", help="replace the uvicorn command")
    api.set_defaults(fn=api_up)

    down = sub.add_parser("api-down")
    common(down)
    down.add_argument("--name", required=True)
    down.set_defaults(fn=api_down)

    edown = sub.add_parser("engines-down")
    common(edown)
    edown.set_defaults(fn=engines_down)

    args = parser.parse_args()
    args.fn(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
