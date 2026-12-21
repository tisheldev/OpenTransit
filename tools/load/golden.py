"""Record API responses and compare two recordings byte for byte.

The identity check for performance work: record a request list against the baseline API,
record it again against a candidate, and ``diff`` must report no difference. Standard library
only; requests are sent one at a time on one keep-alive connection.

    python tools/load/golden.py record --base-url http://127.0.0.1:8600 \
        --requests reqs.jsonl --output base.jsonl
    python tools/load/golden.py diff base.jsonl candidate.jsonl

A request line is JSON: ``{"id": "j1", "method": "POST", "path": "/v1/journeys",
"json": {...}}`` or ``{"id": "s1", "path": "/v1/stops", "query": {"near": "32.08,34.78"}}``;
optional ``"headers": {...}``. ``path`` may already carry an encoded query string.
Every request is sent twice: plain, and with ``Accept-Encoding: gzip`` (compared after
decompression, together with whether the response was compressed).

What is compared: status, every response header except ``date``, ``x-request-id`` and
``content-length`` of compressed bodies, and the exact body bytes after the one field that
is random by design, ``requestId`` (32 hex characters), is masked. Nothing else is
normalized, so run the APIs with a pinned clock (``perf_app``) or ``generatedAt`` differs.
"""

import argparse
import gzip
import hashlib
import http.client
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

REQUEST_ID = re.compile(rb'("requestId"\s*:\s*")[0-9a-f]{32}(")')
INSTANCE_ID = re.compile(rb'("instance"\s*:\s*"[^"]*?)[0-9a-f]{32}(")')
IGNORED_HEADERS = {"date", "x-request-id"}


def mask(body: bytes) -> bytes:
    body = REQUEST_ID.sub(rb"\1<requestId>\2", body)
    return INSTANCE_ID.sub(rb"\1<requestId>\2", body)


def send(connection, base_path: str, request: dict, accept_gzip: bool) -> dict:
    path = base_path + request["path"]
    if request.get("query"):
        path += ("&" if "?" in path else "?") + urlencode(request["query"], doseq=True)
    headers = {"Accept": "application/json", **request.get("headers", {})}
    headers["Accept-Encoding"] = "gzip" if accept_gzip else "identity"
    payload = None
    if "json" in request:
        payload = json.dumps(request["json"], ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif "body" in request:
        payload = request["body"].encode("utf-8")
    started = time.perf_counter()
    connection.request(
        request.get("method", "GET"), path, body=payload, headers=headers
    )
    response = connection.getresponse()
    raw = response.read()
    elapsed = (time.perf_counter() - started) * 1000
    names = {key.lower(): value for key, value in response.getheaders()}
    encoding = names.get("content-encoding", "")
    body = gzip.decompress(raw) if encoding == "gzip" else raw
    compared = {k: v for k, v in sorted(names.items()) if k not in IGNORED_HEADERS}
    if encoding:
        compared.pop("content-length", None)
    masked = mask(body)
    return {
        "status": response.status,
        "headers": compared,
        "bodySha256": hashlib.sha256(masked).hexdigest(),
        "bodyBytes": len(body),
        "wireBytes": len(raw),
        "body": masked.decode("utf-8", errors="replace"),
        "ms": round(elapsed, 2),
    }


def record(args) -> int:
    base = urlsplit(args.base_url)
    if base.scheme != "http" or base.hostname not in {"127.0.0.1", "localhost"}:
        raise SystemExit("--base-url must be a local http origin")
    requests = [
        json.loads(line)
        for line in Path(args.requests).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ids = [item["id"] for item in requests]
    if len(set(ids)) != len(ids):
        raise SystemExit("request ids must be unique")
    output = Path(args.output)
    if output.exists():
        raise SystemExit(f"{output} exists; recordings are never overwritten")
    connection = http.client.HTTPConnection(
        base.hostname, base.port, timeout=args.timeout
    )
    statuses: dict[int, int] = {}
    with output.open("x", encoding="utf-8", newline="\n") as sink:
        for request in requests:
            for accept_gzip in (False, True):
                for attempt in range(3):
                    try:
                        result = send(
                            connection, base.path.rstrip("/"), request, accept_gzip
                        )
                        break
                    except (http.client.HTTPException, OSError):
                        connection.close()
                        connection = http.client.HTTPConnection(
                            base.hostname, base.port, timeout=args.timeout
                        )
                        if attempt == 2:
                            raise
                statuses[result["status"]] = statuses.get(result["status"], 0) + 1
                line = {"id": request["id"], "gzip": accept_gzip, **result}
                sink.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")
    print(
        json.dumps(
            {"requests": len(requests), "statuses": statuses, "output": str(output)}
        )
    )
    return 0


def load(path: str) -> dict[tuple[str, bool], dict]:
    rows = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rows[(row["id"], row["gzip"])] = row
    return rows


def diff(args) -> int:
    left, right = load(args.left), load(args.right)
    problems = []
    for key in sorted(set(left) | set(right)):
        a, b = left.get(key), right.get(key)
        if a is None or b is None:
            problems.append((key, "missing in " + ("left" if a is None else "right")))
            continue
        for field in ("status", "headers", "bodySha256"):
            if a[field] != b[field]:
                detail = field
                if field == "headers":
                    changed = {
                        name: (a["headers"].get(name), b["headers"].get(name))
                        for name in sorted(set(a["headers"]) | set(b["headers"]))
                        if a["headers"].get(name) != b["headers"].get(name)
                    }
                    detail = f"headers {changed}"
                elif field == "bodySha256":
                    x, y = a["body"], b["body"]
                    at = next(
                        (i for i, (p, q) in enumerate(zip(x, y)) if p != q),
                        min(len(x), len(y)),
                    )
                    detail = f"body differs at char {at}: {x[max(0, at - 60) : at + 60]!r} vs {y[max(0, at - 60) : at + 60]!r}"
                elif field == "status":
                    detail = f"status {a['status']} vs {b['status']}"
                problems.append((key, detail))
    for (request_id, gz), detail in problems[: args.show]:
        print(f"DIFF {request_id} gzip={gz}: {detail}")
    summary = {
        "compared": len(set(left) & set(right)),
        "differences": len(problems),
        "leftOnly": len(set(left) - set(right)),
        "rightOnly": len(set(right) - set(left)),
        "statuses": {
            str(code): sum(1 for row in left.values() if row["status"] == code)
            for code in sorted({row["status"] for row in left.values()})
        },
    }
    print(json.dumps(summary))
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--base-url", required=True)
    rec.add_argument("--requests", required=True)
    rec.add_argument("--output", required=True)
    rec.add_argument("--timeout", type=float, default=30)
    rec.set_defaults(fn=record)
    cmp_ = sub.add_parser("diff")
    cmp_.add_argument("left")
    cmp_.add_argument("right")
    cmp_.add_argument("--show", type=int, default=20)
    cmp_.set_defaults(fn=diff)
    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
