"""Record API responses and compare two recordings byte for byte.

The identity check for performance work: record a request list against the baseline API,
record it again against a candidate, and ``diff`` must report no difference. Standard library
only.

    python tools/load/golden.py record --base-url http://127.0.0.1:8600 \
        --requests reqs.jsonl --output base.jsonl \
        [--order listed|reversed|shuffled --seed N] [--repeat 3] [--concurrency N]
    python tools/load/golden.py diff base.jsonl candidate.jsonl
    python tools/load/golden.py check base.jsonl          # one recording's own violations

A request line is JSON: ``{"id": "j1", "method": "POST", "path": "/v1/journeys",
"json": {...}}`` or ``{"id": "s1", "path": "/v1/stops", "query": {"near": "32.08,34.78"}}``;
optional ``"headers": {...}``. ``path`` may already carry an encoded query string.
Every such request is sent twice: plain, and with ``Accept-Encoding: gzip`` (compared after
decompression, together with how it was compressed).
A line with ``"raw": true`` is sent once exactly as written (edge cases): ``headerList``
(``[[name, value], ...]``, duplicates and order kept; only ``Host`` and, with a body,
``Content-Length`` are added unless listed) and ``body`` (text) or ``bodyBase64`` (bytes).

What is recorded and compared, per response:
- status and reason;
- ``headerList``: every header as received, in order, with name casing and duplicates; only
  the *values* of ``Date`` and ``X-Request-ID`` are masked, and ``Content-Length`` of a
  compressed body (the random ``requestId`` inside changes its compressed size by a few
  bytes; ``wireBytes`` is compared with a small tolerance instead);
- the exact body bytes after the one field that is random by design, ``requestId``
  (32 hex characters), is masked (``bodySha256``); nothing else is normalized, so run the
  APIs with a pinned clock (``perf_app``) or ``generatedAt`` differs. The origin's own
  ``host:port`` becomes ``<origin>`` in bodies and header values (a redirect's
  ``Location``), so recordings from two ports compare equal;
- for a gzip response: the 10 header bytes (time stamp zeroed) and the deflate level that
  reproduces the stream exactly from the decoded body (``null`` when none does: another
  level, strategy or flush pattern), and ``wireSha256`` of the bytes as sent, compared
  exactly only where the body has no random ``requestId``;
- ``violations`` of the response contract: exactly one ``Date``; exactly one
  ``X-Request-ID`` of 32 lowercase hex characters, equal to the body's ``requestId``
  (``meta.requestId`` or a problem's ``requestId``) when it has one, and unique in the
  recording;
- the connection: whether the request went out on a reused connection, whether the server
  announced a close, and how many attempts failed before the answer (a server that drops
  the connection shows up as ``retries`` on the next request). Nothing is retried silently:
  a retry is a difference unless the other recording has the same one at the same request.

``--repeat N`` records the list N times (cold, warm, warm ...; each repetition is its own
record ``id#rep``). ``--order`` replays in another order (shuffled by ``--seed``).
``--concurrency N`` replays on N connections at once; connection reuse is then not
compared, and a ``503 SERVER_OVERLOADED`` or ``504 ENGINE_TIMEOUT`` on either side is
reported as ``classified`` (load dependent) instead of a difference.

Recordings made by the earlier version of this tool (no ``headerList``) are still read:
their pairs are compared as before (status, case-folded header dictionary, body hash).
"""

import argparse
import base64
import gzip
import hashlib
import http.client
import json
import queue
import random
import re
import sys
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import urlencode, urlsplit

REQUEST_ID = re.compile(rb'("requestId"\s*:\s*")[0-9a-f]{32}(")')
INSTANCE_ID = re.compile(rb'("instance"\s*:\s*"[^"]*?)[0-9a-f]{32}(")')
HEX32 = re.compile(r"[0-9a-f]{32}\Z")
IGNORED_HEADERS = {"date", "x-request-id"}
MASKED_VALUES = {"date": "<date>", "x-request-id": "<requestId>"}
LOAD_DEPENDENT = {(503, "SERVER_OVERLOADED"), (504, "ENGINE_TIMEOUT")}
ATTEMPTS = 3


def mask(body: bytes) -> bytes:
    body = REQUEST_ID.sub(rb"\1<requestId>\2", body)
    return INSTANCE_ID.sub(rb"\1<requestId>\2", body)


def gzip_facts(raw: bytes, body: bytes) -> dict:
    """The gzip header (time stamp zeroed) and the level that reproduces the deflate stream."""
    header = bytearray(raw[:10])
    header[4:8] = b"\0\0\0\0"
    level = None
    if len(raw) >= 18 and not header[3]:  # no optional header fields
        stream = raw[10:-8]
        for candidate in (5, 6, 9, 1, 2, 3, 4, 7, 8):
            packer = zlib.compressobj(candidate, zlib.DEFLATED, -zlib.MAX_WBITS)
            if packer.compress(body) + packer.flush() == stream:
                level = candidate
                break
    return {"header": bytes(header).hex(), "deflateLevel": level}


class Link:
    """One client connection; reports reuse, announced closes and failed attempts."""

    def __init__(self, host: str, port: int, timeout: float):
        self.host, self.port, self.timeout = host, port, timeout
        self.connection: http.client.HTTPConnection | None = None
        self.answered = 0  # responses received on the current connection

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
        self.connection, self.answered = None, 0

    def exchange(
        self, method: str, path: str, headers: list[tuple[str, str]], body: bytes | None
    ):
        """Send once per attempt; returns (response, raw body, connection facts)."""
        errors: list[str] = []
        for _ in range(ATTEMPTS):
            if self.connection is None:
                self.connection = http.client.HTTPConnection(
                    self.host, self.port, timeout=self.timeout
                )
            reused = self.answered > 0
            try:
                connection = self.connection
                connection.putrequest(
                    method, path, skip_host=True, skip_accept_encoding=True
                )
                for name, value in headers:
                    connection.putheader(name, value)
                connection.endheaders(body)
                response = connection.getresponse()
                raw = response.read()
            except (http.client.HTTPException, OSError) as exc:
                errors.append(type(exc).__name__)
                self.close()
                continue
            facts = {
                "reused": reused,
                "announcedClose": bool(response.will_close),
                "retries": len(errors),
                "retryErrors": errors,
            }
            self.answered += 1
            if response.will_close:
                self.close()
            return response, raw, facts
        return None, b"", {"reused": False, "announcedClose": False, "retries": len(errors),
                           "retryErrors": errors}  # fmt: skip


def build(
    request: dict, host: str, accept_gzip: bool
) -> tuple[str, str, list, bytes | None]:
    """Method, request target, header list and body of one request."""
    path = request["path"]
    if request.get("query"):
        path += ("&" if "?" in path else "?") + urlencode(request["query"], doseq=True)
    method = request.get("method", "GET")
    payload = None
    if "json" in request:
        payload = json.dumps(request["json"], ensure_ascii=False).encode("utf-8")
    elif "bodyBase64" in request:
        payload = base64.b64decode(request["bodyBase64"])
    elif "body" in request:
        payload = request["body"].encode("utf-8")
    if request.get("raw"):
        headers = [(name, value) for name, value in request.get("headerList", [])]
    else:
        merged = {"Accept": "application/json", **request.get("headers", {})}
        merged["Accept-Encoding"] = "gzip" if accept_gzip else "identity"
        if "json" in request:
            merged["Content-Type"] = "application/json"
        headers = list(merged.items())
    present = {name.lower() for name, _ in headers}
    if "host" not in present:
        headers.insert(0, ("Host", host))
    if payload is not None and "content-length" not in present:
        headers.append(("Content-Length", str(len(payload))))
    return method, path, headers, payload


def send(
    link: Link, base_path: str, request: dict, accept_gzip: bool, seen: dict
) -> dict:
    method, path, headers, payload = build(
        request, f"{link.host}:{link.port}", accept_gzip
    )
    started = time.perf_counter()
    response, raw, facts = link.exchange(method, base_path + path, headers, payload)
    elapsed = (time.perf_counter() - started) * 1000
    if response is None:
        return {
            "status": 0, "reason": "no response", "headers": {}, "headerList": [],
            "bodySha256": hashlib.sha256(b"").hexdigest(), "bodyBytes": 0, "wireBytes": 0,
            "wireSha256": hashlib.sha256(b"").hexdigest(), "body": "", "violations": [],
            "conn": facts, "ms": round(elapsed, 2), "problemCode": None, "hasRequestId": False,
        }  # fmt: skip
    received = response.getheaders()
    own = f"{link.host}:{link.port}"  # two APIs on two ports must compare equal
    names = {key.lower(): value for key, value in received}
    encoding = names.get("content-encoding", "")
    try:
        body = gzip.decompress(raw) if encoding == "gzip" and method != "HEAD" else raw
    except (OSError, EOFError, zlib.error):
        body = raw
    compared = {k: v for k, v in sorted(names.items()) if k not in IGNORED_HEADERS}
    if encoding:
        compared.pop("content-length", None)
    header_list = []
    for name, value in received:
        lower = name.lower()
        if lower in MASKED_VALUES:
            value = MASKED_VALUES[lower]
        elif lower == "content-length" and encoding:
            value = "<compressed>"
        else:
            value = value.replace(own, "<origin>")
        header_list.append([name, value])
    masked = mask(body).replace(own.encode("ascii"), b"<origin>")
    violations, code = contract(received, body, response.status, seen)
    row = {
        "status": response.status,
        "reason": response.reason,
        "headers": compared,
        "headerList": header_list,
        "bodySha256": hashlib.sha256(masked).hexdigest(),
        "bodyBytes": len(body),
        "wireBytes": len(raw),
        "wireSha256": hashlib.sha256(raw).hexdigest(),
        "body": masked.decode("utf-8", errors="replace"),
        "violations": violations,
        "conn": facts,
        "problemCode": code,
        "hasRequestId": masked != body,
        "ms": round(elapsed, 2),
    }
    if encoding == "gzip" and method != "HEAD":
        row["gzipFacts"] = gzip_facts(raw, body)
        stamped = bytearray(raw)
        stamped[4:8] = b"\0\0\0\0"
        row["wireSha256"] = hashlib.sha256(bytes(stamped)).hexdigest()
    return row


def contract(
    received: list, body: bytes, status: int, seen: dict
) -> tuple[list[str], str | None]:
    """Violations of the Date / X-Request-ID contract, and a problem document's code."""
    violations = []
    dates = [value for name, value in received if name.lower() == "date"]
    ids = [value for name, value in received if name.lower() == "x-request-id"]
    if len(dates) != 1:
        violations.append(f"date-count:{len(dates)}")
    if len(ids) != 1:
        violations.append(f"x-request-id-count:{len(ids)}")
    code = body_id = None
    try:
        parsed = json.loads(body) if body[:1] == b"{" else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        meta = parsed.get("meta")
        body_id = parsed.get("requestId") or (
            meta.get("requestId") if isinstance(meta, dict) else None
        )
        if status >= 400 and isinstance(parsed.get("code"), str):
            code = parsed["code"]
    for value in ids:
        if not HEX32.fullmatch(value):
            violations.append("x-request-id-format")
        if body_id is not None and value != body_id:
            violations.append("request-id-mismatch")
        with seen["lock"]:
            if value in seen["ids"]:
                violations.append("request-id-duplicate")
            seen["ids"].add(value)
    return violations, code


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
    jobs: list[tuple[int, dict, int, bool]] = []
    for rep in range(1, args.repeat + 1):
        ordered = list(requests)
        if args.order == "reversed":
            ordered.reverse()
        elif args.order == "shuffled":
            random.Random(args.seed + rep).shuffle(ordered)
        for request in ordered:
            for accept_gzip in (False,) if request.get("raw") else (False, True):
                jobs.append((len(jobs), request, rep, accept_gzip))
    seen = {"lock": threading.Lock(), "ids": set()}
    statuses: dict[int, int] = {}
    totals = {"violations": 0, "retries": 0}
    write_lock = threading.Lock()
    base_path = base.path.rstrip("/")
    with output.open("x", encoding="utf-8", newline="\n") as sink:

        def work(source) -> None:
            link = Link(base.hostname, base.port, args.timeout)
            while True:
                try:
                    seq, request, rep, accept_gzip = source.get_nowait()
                except queue.Empty:
                    link.close()
                    return
                result = send(link, base_path, request, accept_gzip, seen)
                line = {"id": request["id"], "gzip": accept_gzip, "rep": rep, "seq": seq,
                        "conc": args.concurrency, **result}  # fmt: skip
                with write_lock:
                    statuses[result["status"]] = statuses.get(result["status"], 0) + 1
                    totals["violations"] += len(result["violations"])
                    totals["retries"] += result["conn"]["retries"]
                    sink.write(
                        json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n"
                    )

        source: queue.Queue = queue.Queue()
        for job in jobs:
            source.put(job)
        threads = [
            threading.Thread(target=work, args=(source,))
            for _ in range(max(1, args.concurrency))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    print(
        json.dumps(
            {
                "requests": len(requests), "responses": len(jobs),
                "statuses": dict(sorted(statuses.items())), "violations": totals["violations"],
                "retries": totals["retries"], "order": args.order, "repeat": args.repeat,
                "concurrency": args.concurrency, "output": str(output),
            }
        )
    )  # fmt: skip
    return 0


def load(path: str) -> dict[tuple[str, bool], dict]:
    """Rows keyed by (id, gzip); later repetitions are keyed by (``id#rep``, gzip)."""
    rows = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rep = row.get("rep", 1)
            rows[(row["id"] if rep == 1 else f"{row['id']}#{rep}", row["gzip"])] = row
    return rows


def _first_difference(x: str, y: str) -> str:
    at = next((i for i, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y)))
    return f"at char {at}: {x[max(0, at - 60) : at + 60]!r} vs {y[max(0, at - 60) : at + 60]!r}"


def compare(a: dict, b: dict, classify: bool) -> tuple[list[str], bool]:
    """Differences between two rows of one request, and whether the pair is load dependent."""
    concurrent = a.get("conc", 1) > 1 or b.get("conc", 1) > 1
    if (classify or concurrent) and (
        (a["status"], a.get("problemCode")) in LOAD_DEPENDENT
        or (b["status"], b.get("problemCode")) in LOAD_DEPENDENT
    ):
        return [], True
    found = []
    if a["status"] != b["status"]:
        found.append(f"status {a['status']} vs {b['status']}")
    modern = "headerList" in a and "headerList" in b
    if modern:
        if a.get("reason") != b.get("reason"):
            found.append(f"reason {a.get('reason')!r} vs {b.get('reason')!r}")
        if a["headerList"] != b["headerList"]:
            found.append(f"headers {a['headerList']} vs {b['headerList']}")
    elif a["headers"] != b["headers"]:
        changed = {
            name: (a["headers"].get(name), b["headers"].get(name))
            for name in sorted(set(a["headers"]) | set(b["headers"]))
            if a["headers"].get(name) != b["headers"].get(name)
        }
        found.append(f"headers {changed}")
    if a["bodySha256"] != b["bodySha256"]:
        found.append("body differs " + _first_difference(a["body"], b["body"]))
    if not modern:
        return found, False
    if a["violations"] != b["violations"]:
        found.append(f"contract violations {a['violations']} vs {b['violations']}")
    if a.get("gzipFacts") != b.get("gzipFacts"):
        found.append(f"gzip encoding {a.get('gzipFacts')} vs {b.get('gzipFacts')}")
    if not a["hasRequestId"] and not b["hasRequestId"]:
        if a["wireSha256"] != b["wireSha256"]:
            found.append("wire bytes differ (same decoded body)")
    elif abs(a["wireBytes"] - b["wireBytes"]) > 24 + 0.005 * a["wireBytes"]:
        found.append(f"wire size {a['wireBytes']} vs {b['wireBytes']}")
    if not concurrent and a.get("seq") == b.get("seq"):
        x, y = a["conn"], b["conn"]
        for field in ("retries", "reused", "announcedClose"):
            if x[field] != y[field]:
                found.append(f"connection {field} {x[field]} vs {y[field]} {x['retryErrors'] or ''}"
                             f"{y['retryErrors'] or ''}")  # fmt: skip
    return found, False


def diff(args) -> int:
    left, right = load(args.left), load(args.right)
    problems = []
    classified = legacy = 0
    for key in sorted(set(left) | set(right)):
        a, b = left.get(key), right.get(key)
        if a is None or b is None:
            problems.append((key, "missing in " + ("left" if a is None else "right")))
            continue
        legacy += "headerList" not in a or "headerList" not in b
        found, load_dependent = compare(a, b, args.classify_overload)
        classified += load_dependent
        problems.extend((key, detail) for detail in found)
    for (request_id, gz), detail in problems[: args.show]:
        print(f"DIFF {request_id} gzip={gz}: {detail}")
    summary = {
        "compared": len(set(left) & set(right)),
        "differences": len(problems),
        "differingResponses": len({key for key, _ in problems}),
        "classified": classified,
        "leftOnly": len(set(left) - set(right)),
        "rightOnly": len(set(right) - set(left)),
        "legacyPairs": legacy,
        "violations": {
            "left": sum(1 for row in left.values() if row.get("violations")),
            "right": sum(1 for row in right.values() if row.get("violations")),
        },
        "retries": {
            "left": sum(row.get("conn", {}).get("retries", 0) for row in left.values()),
            "right": sum(
                row.get("conn", {}).get("retries", 0) for row in right.values()
            ),
        },
        "statuses": {
            str(code): sum(1 for row in left.values() if row["status"] == code)
            for code in sorted({row["status"] for row in left.values()})
        },
    }
    print(json.dumps(summary))
    return 1 if problems else 0


def check(args) -> int:
    """One recording against the response contract: violations and unexplained retries."""
    rows = load(args.recording)
    bad = 0
    kinds: dict[str, int] = {}
    for (request_id, gz), row in sorted(rows.items()):
        notes = list(row.get("violations", []))
        if row.get("conn", {}).get("retries"):
            notes.append(
                f"retries:{row['conn']['retries']}:{','.join(row['conn']['retryErrors'])}"
            )
        if row["status"] == 0:
            notes.append("no-response")
        for note in notes:
            kinds[note.split(":")[0]] = kinds.get(note.split(":")[0], 0) + 1
        if notes:
            bad += 1
            if bad <= args.show:
                print(f"CHECK {request_id} gzip={gz} status={row['status']}: {notes}")
    print(
        json.dumps(
            {
                "responses": len(rows),
                "flagged": bad,
                "kinds": dict(sorted(kinds.items())),
            }
        )
    )
    return 1 if bad else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--base-url", required=True)
    rec.add_argument("--requests", required=True)
    rec.add_argument("--output", required=True)
    rec.add_argument("--timeout", type=float, default=30)
    rec.add_argument(
        "--order", default="listed", choices=["listed", "reversed", "shuffled"]
    )
    rec.add_argument("--seed", type=int, default=1, help="for --order shuffled")
    rec.add_argument(
        "--repeat", type=int, default=1, help="record the list this many times"
    )
    rec.add_argument(
        "--concurrency", type=int, default=1, help="connections replaying at once"
    )
    rec.set_defaults(fn=record)
    cmp_ = sub.add_parser("diff")
    cmp_.add_argument("left")
    cmp_.add_argument("right")
    cmp_.add_argument("--show", type=int, default=20)
    cmp_.add_argument("--classify-overload", action="store_true",
                      help="treat 503 SERVER_OVERLOADED / 504 ENGINE_TIMEOUT as load dependent")  # fmt: skip
    cmp_.set_defaults(fn=diff)
    chk = sub.add_parser("check")
    chk.add_argument("recording")
    chk.add_argument("--show", type=int, default=20)
    chk.set_defaults(fn=check)
    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
