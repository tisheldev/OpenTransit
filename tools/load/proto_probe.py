"""Raw-socket protocol probes of an API origin, and a byte comparison of two origins.

Measurement tooling only, standard library only. ``golden.py`` speaks well-formed HTTP
through ``http.client``; this sends the bytes a client library never would (HTTP/1.0, no
``Host``, bare LF, obsolete line folding, oversized heads, pipelining, ``Content-Length``
with ``Transfer-Encoding``, ``Expect: 100-continue``, upgrade requests, segmented writes,
garbage after a request) and records exactly what comes back: every byte, how many
responses arrived on the connection, whether and when the server closed it.

    python tools/load/proto_probe.py run http://127.0.0.1:8600 --output base.json
    python tools/load/proto_probe.py diff http://127.0.0.1:8600 http://127.0.0.1:8621
    python tools/load/proto_probe.py diff base.json http://127.0.0.1:8621

``diff`` exits 1 when any probe differs. Compared per probe: the response bytes after
masking only the values of ``Date`` and ``X-Request-ID``, 32-hex request identifiers in
bodies, and the origin's own ``host:port`` (so two ports compare equal); whether the server
closed the connection; and the close time when the two differ by more than
``--close-tolerance`` seconds (a keep-alive or drain timeout that changed).
"""

import argparse
import json
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

MASKS = [
    (re.compile(rb"(?im)^(date:)[^\r\n]*"), rb"\1 <date>"),
    (re.compile(rb"(?im)^(x-request-id:)[^\r\n]*"), rb"\1 <id>"),
    (re.compile(rb"[0-9a-f]{32}"), rb"<id>"),
]
JOURNEY = b'{"from":{"kind":"coordinate","latitude":32.0757,"longitude":34.7748}}'


def exchange(
    host: str, port: int, request: bytes, wait: float, segment: int = 0
) -> dict:
    """Send the bytes (optionally in segments), read until close or ``wait`` s of silence."""
    started = time.perf_counter()
    data, closed, closed_at, error = b"", False, None, None
    try:
        with socket.create_connection((host, port), timeout=wait) as sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if segment:
                for at in range(0, len(request), segment):
                    sock.sendall(request[at : at + segment])
                    time.sleep(0.01)
            else:
                sock.sendall(request)
            sent = time.perf_counter()
            try:
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        closed, closed_at = True, time.perf_counter() - sent
                        break
                    data += chunk
            except TimeoutError:
                pass
    except OSError as exc:  # reset while sending: part of the observed behaviour
        error = type(exc).__name__
    return {
        "bytes": data, "closedByServer": closed, "error": error,
        "closedAfterS": round(closed_at, 2) if closed_at is not None else None,
        "seconds": round(time.perf_counter() - started, 2),
    }  # fmt: skip


def probes(host: str, port: int) -> list[tuple[str, bytes, dict]]:
    h = f"Host: {host}:{port}\r\n".encode()
    close = b"Connection: close\r\n\r\n"
    post = b"POST /v1/journeys HTTP/1.1\r\n" + h + b"Content-Type: application/json\r\n"
    length = b"Content-Length: %d\r\n" % len(JOURNEY)
    big = b'{"x":"' + b"a" * 17000 + b'"}'
    chunks = b"".join(
        b"%x\r\n" % len(c) + c + b"\r\n"
        for c in (JOURNEY[:10], JOURNEY[10:40], JOURNEY[40:])
    )
    stops = b"GET /v1/stops?near=32.0757,34.7748&limit=2"
    out = [
        ("keep-alive-idle", b"GET /healthz HTTP/1.1\r\n" + h + b"\r\n", {"wait": 8}),
        ("http10", b"GET /healthz HTTP/1.0\r\n\r\n", {}),
        ("http10-keep-alive", b"GET /healthz HTTP/1.0\r\nConnection: keep-alive\r\n\r\n", {}),
        ("http10-large-body", stops + b" HTTP/1.0\r\n\r\n", {}),
        ("http10-gzip", stops + b"0 HTTP/1.0\r\nAccept-Encoding: gzip\r\n\r\n", {}),
        ("head", b"HEAD /healthz HTTP/1.1\r\n" + h + close, {}),
        ("head-large", b"HEAD /v1/stops?near=32.0757,34.7748&limit=20 HTTP/1.1\r\n" + h + close, {}),
        ("options", b"OPTIONS /v1/stops HTTP/1.1\r\n" + h + close, {}),
        ("no-host", b"GET /healthz HTTP/1.1\r\n" + close, {}),
        ("two-hosts", b"GET /healthz HTTP/1.1\r\n" + h + h + close, {}),
        ("bare-lf", b"GET /healthz HTTP/1.1\n" + h.replace(b"\r\n", b"\n") + b"Connection: close\n\n", {}),
        ("space-before-colon", b"GET /healthz HTTP/1.1\r\n" + h + b"X-Foo : bar\r\n" + close, {}),
        ("obs-fold", b"GET /healthz HTTP/1.1\r\n" + h + b"X-Foo: a\r\n b\r\n" + close, {}),
        ("non-ascii-path", b"GET /v1/stops/mot:stop:\xff HTTP/1.1\r\n" + h + close, {}),
        ("fragment", stops + b"#frag HTTP/1.1\r\n" + h + close, {}),
        ("absolute-form", b"GET http://example.invalid/healthz HTTP/1.1\r\n" + h + close, {}),
        ("lowercase-method", b"get /healthz HTTP/1.1\r\n" + h + close, {}),
        ("unknown-method", b"BREW /healthz HTTP/1.1\r\n" + h + close, {}),
        ("http2-preface", b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", {}),
        ("query-20k", b"GET /healthz?x=" + b"a" * 20000 + b" HTTP/1.1\r\n" + h + close, {}),
        ("header-17k", b"GET /healthz HTTP/1.1\r\n" + h + b"X-Big: " + b"a" * 17000 + b"\r\n" + close, {}),
        ("pipelined-3", (b"GET /healthz HTTP/1.1\r\n" + h + b"\r\n") * 2 + b"GET /healthz HTTP/1.1\r\n" + h + close, {}),
        ("pipelined-mixed", stops + b" HTTP/1.1\r\n" + h + b"\r\n" + b"GET /v1/status HTTP/1.1\r\n" + h + close, {}),
        ("post-cl-and-te", post + length + b"Transfer-Encoding: chunked\r\n" + close + b"%x\r\n" % len(JOURNEY) + JOURNEY + b"\r\n0\r\n\r\n", {}),
        ("post-two-equal-cl", post + length + length + close + JOURNEY, {}),
        ("post-two-unequal-cl", post + length + b"Content-Length: 5\r\n" + close + JOURNEY, {}),
        ("post-chunked", post + b"Transfer-Encoding: chunked\r\n" + close + chunks + b"0\r\n\r\n", {}),
        ("post-17k-then-get", post + b"Content-Length: %d\r\n\r\n" % len(big) + big + b"GET /healthz HTTP/1.1\r\n" + h + close, {}),
        ("post-short-body", post + b"Content-Length: %d\r\n" % (len(JOURNEY) + 10) + close + JOURNEY, {"wait": 8}),
        ("post-expect-100", post + b"Expect: 100-continue\r\n" + length + close + JOURNEY, {}),
        ("post-text-plain", post.replace(b"application/json", b"text/plain") + length + close + JOURNEY, {}),
        ("upgrade-h2c", b"GET /healthz HTTP/1.1\r\n" + h + b"Connection: Upgrade, HTTP2-Settings\r\nUpgrade: h2c\r\nHTTP2-Settings: AAMAAABkAARAAAAAAAIAAAAA\r\n\r\n", {"wait": 2}),
        ("upgrade-websocket", b"GET /healthz HTTP/1.1\r\n" + h + b"Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n", {"wait": 2}),
        ("slash-redirect", b"GET /healthz/ HTTP/1.1\r\n" + h + close, {}),
        ("slash-redirect-other-host", b"GET /healthz/ HTTP/1.1\r\nHost: evil.invalid\r\n" + close, {}),
        ("trailing-garbage", b"GET /healthz HTTP/1.1\r\n" + h + b"\r\nGARBAGE\r\n\r\n", {}),
        ("partial-request", b"GET /healthz HTTP/1.1\r\n" + h, {"wait": 8}),
        ("empty-connection", b"", {"wait": 8}),
    ]  # fmt: skip
    for size in (15000, 17000, 30000):
        request = b"GET /healthz?x=" + b"a" * size + b" HTTP/1.1\r\n" + h + close
        out.append((f"head-{size}-one-write", request, {}))
        out.append((f"head-{size}-segments", request, {"segment": 1000}))
    return out


def origin(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost"}:
        raise SystemExit(f"{url}: only a local http origin is probed")
    return parts.hostname, parts.port


def run(url: str, wait: float) -> dict:
    host, port = origin(url)
    own = f"{host}:{port}".encode()
    results = {}
    for name, request, options in probes(host, port):
        result = exchange(
            host, port, request, options.get("wait", wait), options.get("segment", 0)
        )
        masked = result.pop("bytes").replace(own, b"<origin>")
        for pattern, replacement in MASKS:
            masked = pattern.sub(replacement, masked)
        result["responses"] = len(re.findall(rb"(?m)^HTTP/1\.[01] \d{3}", masked))
        result["statusLines"] = [
            line.decode("latin-1")
            for line in re.findall(rb"(?m)^HTTP/1\.[01] \d{3}[^\r\n]*", masked)
        ]
        result["length"] = len(masked)
        result["masked"] = masked.decode("latin-1")
        results[name] = result
    return {"origin": url, "probes": results}


def load(source: str, wait: float) -> dict:
    if source.startswith("http://"):
        return run(source, wait)
    return json.loads(Path(source).read_text(encoding="utf-8"))


def diff(args) -> int:
    left, right = load(args.left, args.wait), load(args.right, args.wait)
    different = []
    for name in sorted(set(left["probes"]) | set(right["probes"])):
        a, b = left["probes"].get(name), right["probes"].get(name)
        notes = []
        if a is None or b is None:
            notes.append("missing on one side")
        else:
            if a["masked"] != b["masked"]:
                at = next((i for i, (x, y) in enumerate(zip(a["masked"], b["masked"])) if x != y),
                          min(len(a["masked"]), len(b["masked"])))  # fmt: skip
                notes.append(f"bytes differ at {at}: {a['masked'][max(0, at - 40):at + 60]!r} vs "
                             f"{b['masked'][max(0, at - 40):at + 60]!r}")  # fmt: skip
            for field in ("closedByServer", "error", "responses"):
                if a[field] != b[field]:
                    notes.append(f"{field} {a[field]} vs {b[field]}")
            if (a["closedAfterS"] is not None and b["closedAfterS"] is not None
                    and abs(a["closedAfterS"] - b["closedAfterS"]) > args.close_tolerance):  # fmt: skip
                notes.append(
                    f"closed after {a['closedAfterS']} s vs {b['closedAfterS']} s"
                )
        if notes:
            different.append(name)
            print(f"DIFF {name}: " + "; ".join(notes))
    print(json.dumps({"probes": len(left["probes"]), "different": different,
                      "left": left["origin"], "right": right["origin"]}))  # fmt: skip
    return 1 if different else 0


def record(args) -> int:
    result = run(args.url, args.wait)
    if args.output:
        with open(args.output, "x", encoding="utf-8", newline="\n") as sink:
            json.dump(result, sink, indent=1)
    for name, item in result["probes"].items():
        print(f"{name:<28} {item['statusLines']} closed={item['closedByServer']} "
              f"after={item['closedAfterS']} bytes={item['length']} {item['error'] or ''}")  # fmt: skip
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    one = sub.add_parser("run")
    one.add_argument("url")
    one.add_argument("--output", help="write the results as JSON (new file)")
    one.add_argument(
        "--wait", type=float, default=3, help="seconds of silence that end a read"
    )
    one.set_defaults(fn=record)
    two = sub.add_parser("diff")
    two.add_argument("left", help="an origin URL or a file written by run --output")
    two.add_argument("right")
    two.add_argument("--wait", type=float, default=3)
    two.add_argument("--close-tolerance", type=float, default=1.0)
    two.set_defaults(fn=diff)
    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
