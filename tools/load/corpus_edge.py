"""Edge-case request list for the identity gate: what a broad corpus does not reach.

Measurement tooling only. Writes requests in ``golden.py``'s format with ``"raw": true``, so
each is sent once exactly as written (header lines, duplicates, raw query strings and body
bytes); record the list against two APIs with ``golden.py record`` and ``diff``.

    python tools/load/corpus_edge.py --api http://127.0.0.1:8600 --output C:/ot/perf/harness/edge.jsonl

A few values come from the API it is given (a stop and its coordinates, pagination cursors,
a response body exactly at the 1024-byte compression minimum): with a pinned clock they are
the same on every run, so the list is reproducible. Groups (the ``class`` of each line):

    accept-encoding   GZIP, gzip;q=0, x-gzip, br, *, "identity, gzip", two header lines, none
    gzip-boundary     bodies of 1023, 1024 and 1025 bytes when the API has such answers
    query             +5, " 5 ", 05, 5.0, 1e1, duplicate and wrongly cased keys, radius=5e2,
                      3_2.07 coordinates, + / %20 / %2B and invalid UTF-8 in q, type order,
                      spaced mode lists, bbox with radius, cursor padding, from as +02:00 /
                      Z / fractional seconds
    tiny-float        coordinates 1e-10 beside a stop, radius 0.00001
    post              UTF-8 BOM, UTF-16-LE, lone surrogate escape, text/plain, snake_case
                      alias, both aliases, 7+ fractional digits, duplicate keys, bodies of
                      exactly 16,384 and 16,385 bytes, no content type, empty body
    surface           /openapi.json, /docs, /redoc, /healthz/ redirect, HEAD, OPTIONS,
                      percent-encoded path identifiers, unmatched paths
"""

import argparse
import base64
import http.client
import json
import sys
from urllib.parse import quote, urlsplit

NEAR = "32.0757,34.7748"  # Dizengoff Center
FROM = "2026-11-16T08:00:00+02:00"
JOURNEY = {
    "from": {"kind": "coordinate", "latitude": 32.0757, "longitude": 34.7748},
    "to": {"kind": "coordinate", "latitude": 32.0838, "longitude": 34.8044},
    "departAt": FROM,
    "results": 1,
}


class Api:
    def __init__(self, url: str):
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost"}:
            raise SystemExit("--api must be a local http origin")
        self.connection = http.client.HTTPConnection(
            parts.hostname, parts.port, timeout=30
        )

    def get(self, path: str) -> tuple[int, bytes]:
        self.connection.request("GET", path, headers={"Accept-Encoding": "identity"})
        response = self.connection.getresponse()
        return response.status, response.read()

    def json(self, path: str) -> dict:
        status, body = self.get(path)
        if status != 200:
            raise SystemExit(
                f"{path}: status {status}; the edge corpus needs a serving API"
            )
        return json.loads(body)


class Corpus:
    def __init__(self):
        self.rows: list[dict] = []

    def add(
        self, group: str, name: str, path: str, method: str = "GET", headers=(), **body
    ):
        row = {
            "id": f"edge-{group}-{len(self.rows):03d}-{name}", "class": group, "raw": True,
            "method": method, "path": path,
            "headerList": [["Accept", "application/json"], *[list(h) for h in headers]],
        }  # fmt: skip
        if "data" in body:
            row["bodyBase64"] = base64.b64encode(body["data"]).decode("ascii")
        self.rows.append(row)

    def post(
        self, name: str, data: bytes, content_type: str | None = "application/json"
    ):
        headers = [("Content-Type", content_type)] if content_type else []
        self.add("post", name, "/v1/journeys", "POST", headers, data=data)


def sized(body: dict, size: int) -> bytes:
    """The JSON of ``body`` padded with trailing spaces to exactly ``size`` bytes."""
    data = json.dumps(body).encode()
    return data + b" " * (size - len(data))


def boundary_paths(api: Api, stop_ids: list[str], limit: int = 2500) -> dict[int, str]:
    """Paths whose uncompressed answers are 1023, 1024 or 1025 bytes (the gzip minimum)."""
    found: dict[int, str] = {}
    candidates = [f"/v1/stops/{quote(stop_id, safe=':')}" for stop_id in stop_ids]
    candidates += [f"/v1/routes/mot:route:{n}" for n in range(1, 400)]
    # One-result place searches: the body is a fixed frame plus one name, so sizes cluster
    # around the minimum; try prefixes until all three sizes turned up.
    letters = "אבגדהוזחטיכלמנסעפצקרשת"
    prefixes = [a + b for a in letters for b in letters] + [
        f"{n:02d}" for n in range(100)
    ]
    for kind in ("stop", "station"):
        for lang in ("he", "en"):
            candidates += [
                f"/v1/places?q={quote(prefix)}&type={kind}&limit=1&lang={lang}"
                for prefix in prefixes
            ]
    for path in candidates[:limit]:
        status, body = api.get(path)
        if status == 200 and len(body) in (1023, 1024, 1025) and len(body) not in found:
            found[len(body)] = path
        if len(found) == 3:
            break
    return found


def build(api: Api) -> tuple[list[dict], dict]:
    corpus = Corpus()
    stops = api.json(f"/v1/stops?near={NEAR}&limit=20")["data"]
    stop = stops[0]
    stop_id, lat, lon = stop["stopId"], stop["latitude"], stop["longitude"]
    page = api.json(f"/v1/stops?near={NEAR}&limit=2")
    cursor = page["page"]["nextCursor"]
    big, small = f"/v1/stops?near={NEAR}&limit=20", "/healthz"

    for label, values in (
        ("upper", ["GZIP"]), ("q0", ["gzip;q=0"]), ("x-gzip", ["x-gzip"]), ("br", ["br"]),
        ("star", ["*"]), ("identity-gzip", ["identity, gzip"]), ("gzip-br", ["gzip, br"]),
        ("two-lines", ["identity", "gzip"]), ("two-lines-reversed", ["gzip", "identity"]),
        ("q-weights", ["gzip;q=0.5, identity;q=1"]), ("empty", [""]), ("none", []),
    ):  # fmt: skip
        headers = [("Accept-Encoding", value) for value in values]
        for target, path in (
            ("big", big),
            ("small", small),
            ("openapi", "/openapi.json"),
        ):
            corpus.add("accept-encoding", f"{label}-{target}", path, headers=headers)
    corpus.add(
        "accept-encoding", "head-gzip", big, "HEAD", [("Accept-Encoding", "gzip")]
    )

    sizes = boundary_paths(api, [item["stopId"] for item in stops])
    for size, path in sorted(sizes.items()):
        for encoding in ("gzip", "identity"):
            corpus.add("gzip-boundary", f"{size}-{encoding}", path,
                       headers=[("Accept-Encoding", encoding)])  # fmt: skip

    stops_q = f"/v1/stops?near={NEAR}"
    for name, query in (
        ("limit-plus", "&limit=+5"), ("limit-spaces", "&limit=%205%20"), ("limit-zero-pad", "&limit=05"),
        ("limit-float", "&limit=5.0"), ("limit-exp", "&limit=1e1"), ("limit-twice", "&limit=5&limit=6"),
        ("limit-case", "&Limit=5"), ("limit-empty", "&limit="), ("limit-underscore", "&limit=1_0"),
        ("radius-exp", "&radius=5e2"), ("radius-plus", "&radius=+500"), ("radius-inf", "&radius=inf"),
        ("radius-nan", "&radius=nan"), ("radius-hex", "&radius=0x10"),
    ):  # fmt: skip
        corpus.add("query", name, stops_q + query)
    corpus.add("query", "near-underscore", "/v1/stops?near=3_2.0757,34.7748")
    corpus.add("query", "near-spaces", "/v1/stops?near=%2032.0757%20,%2034.7748")
    corpus.add("query", "near-plus", "/v1/stops?near=+32.0757,+34.7748")
    corpus.add("query", "near-twice", f"/v1/stops?near={NEAR}&near=32.1,34.8")
    corpus.add("query", "near-exp", "/v1/stops?near=3.20757e1,3.47748e1")
    corpus.add(
        "query", "bbox-radius", "/v1/stops?bbox=34.77,32.07,34.78,32.08&radius=500"
    )
    corpus.add(
        "query",
        "bbox-mode-spaced",
        "/v1/stops?bbox=34.77,32.07,34.78,32.08&mode=%20rail%20,%20bus",
    )
    corpus.add(
        "query", "bbox-mode-case", "/v1/stops?bbox=34.77,32.07,34.78,32.08&mode=Rail"
    )
    corpus.add(
        "query",
        "bbox-mode-twice",
        "/v1/stops?bbox=34.77,32.07,34.78,32.08&mode=rail&mode=bus",
    )
    for name, value in (
        ("cursor", quote(cursor)), ("cursor-unpadded", quote(cursor.rstrip("="))),
        ("cursor-padded", quote(cursor.rstrip("=") + "==")), ("cursor-extra-pad", quote(cursor + "=")),
        ("cursor-plus-slash", quote(cursor.replace("-", "+").replace("_", "/"))),
        ("cursor-raw", cursor), ("cursor-space", quote(cursor) + "%20"),
    ):  # fmt: skip
        corpus.add("query", name, f"/v1/stops?near={NEAR}&limit=2&cursor={value}")
    for name, query in (
        ("q-plus", "q=tel+aviv"), ("q-space", "q=tel%20aviv"), ("q-literal-plus", "q=tel%2Baviv"),
        ("q-invalid-utf8", "q=%FF%FE"), ("q-nul", "q=ab%00cd"), ("q-twice", "q=tel&q=haifa"),
        ("type-stop-station", "q=savidor&type=stop&type=station"),
        ("type-station-stop", "q=savidor&type=station&type=stop"),
        ("type-comma", "q=savidor&type=stop,station"), ("lang-case", "q=savidor&lang=EN"),
        ("limit-plus", "q=savidor&limit=+5"), ("q-padded", "q=%20%20savidor%20"),
        ("q-fullwidth", "q=%EF%BC%B4el"), ("q-hebrew-nfd", "q=%D7%A9%D6%B8%D7%9C%D7%95%D7%9D"),
    ):  # fmt: skip
        corpus.add("query", f"places-{name}", f"/v1/places?{query}")
    departures = f"/v1/stops/{quote(stop_id, safe=':')}/departures"
    for name, value in (
        ("offset", "2026-11-16T08:00:00%2B02:00"), ("zulu", "2026-11-16T06:00:00Z"),
        ("fraction", "2026-11-16T08:00:00.5%2B02:00"), ("fraction7", "2026-11-16T08:00:00.1234567%2B02:00"),
        ("raw-plus", "2026-11-16T08:00:00+02:00"), ("lower-t", "2026-11-16t08:00:00%2B02:00"),
        ("minus-zero", "2026-11-16T06:00:00-00:00"), ("leap-second", "2026-11-16T07:59:60%2B02:00"),
    ):  # fmt: skip
        corpus.add(
            "query", f"departures-from-{name}", f"{departures}?from={value}&limit=5"
        )
        corpus.add("query", f"nearby-from-{name}",
                   f"/v1/departures/nearby?near={NEAR}&from={value}&stops=2&perStop=2")  # fmt: skip

    beside = f"{lat + 1e-10!r},{lon!r}"
    corpus.add("tiny-float", "stops-near", f"/v1/stops?near={beside}&limit=5")
    corpus.add(
        "tiny-float", "stops-near-exact", f"/v1/stops?near={lat!r},{lon!r}&limit=5"
    )
    corpus.add("tiny-float", "places-near", f"/v1/places?q=savidor&near={beside}")
    corpus.add(
        "tiny-float",
        "nearby",
        f"/v1/departures/nearby?near={beside}&from={quote(FROM)}",
    )
    corpus.add("tiny-float", "nearby-radius", f"/v1/departures/nearby?near={lat!r},{lon!r}"
               f"&from={quote(FROM)}&radius=0.00001")  # fmt: skip
    corpus.add(
        "tiny-float", "stops-radius", f"/v1/stops?near={lat!r},{lon!r}&radius=0.00001"
    )
    corpus.add(
        "tiny-float", "lines-position", f"/v1/lines?q=1&lat={lat + 1e-10!r}&lon={lon!r}"
    )

    plain = json.dumps(JOURNEY).encode()
    corpus.post("plain", plain)
    corpus.post("utf8-bom", b"\xef\xbb\xbf" + plain)
    corpus.post("utf16-le", json.dumps(JOURNEY).encode("utf-16-le"))
    corpus.post("utf16-bom", json.dumps(JOURNEY).encode("utf-16"))
    corpus.post("lone-surrogate", json.dumps(JOURNEY | {"lang": "\ud800"}).encode())
    corpus.post("surrogate-stop", plain.replace(
        b'{"kind": "coordinate", "latitude": 32.0838, "longitude": 34.8044}',
        b'{"kind": "stop", "stopId": "mot:stop:\\ud83d"}'))  # fmt: skip
    corpus.post("text-plain", plain, "text/plain")
    corpus.post("json-charset", plain, "application/json; charset=utf-8")
    corpus.post("json-upper", plain, "APPLICATION/JSON")
    corpus.post("no-content-type", plain, None)
    snake = {k: v for k, v in JOURNEY.items() if k != "departAt"} | {"depart_at": FROM}
    corpus.post("snake-alias", json.dumps(snake).encode())
    corpus.post("both-aliases", json.dumps(JOURNEY | {"depart_at": FROM}).encode())
    corpus.post("origin-name", json.dumps(
        {"origin": JOURNEY["from"], "destination": JOURNEY["to"], "departAt": FROM}).encode())  # fmt: skip
    for digits in (6, 7, 9, 12):
        stamp = f"2026-11-16T08:00:00.{'1234567890123'[:digits]}+02:00"
        corpus.post(
            f"fraction-{digits}", json.dumps(JOURNEY | {"departAt": stamp}).encode()
        )
    corpus.post("duplicate-keys", plain[:-1] + b', "results": 2, "results": 3}')
    corpus.post(
        "duplicate-from",
        b'{"from": {"kind": "stop", "stopId": "mot:stop:1"}, ' + plain[1:],
    )
    corpus.post("int-as-float", json.dumps(JOURNEY | {"results": 1.0}).encode())
    corpus.post(
        "int-coordinates", plain.replace(b"32.0757", b"32").replace(b"34.7748", b"35")
    )
    corpus.post("exp-coordinates", plain.replace(b"32.0757", b"3.20757e1"))
    corpus.post("nan", plain.replace(b"32.0757", b"NaN"))
    corpus.post("empty", b"")
    corpus.post("array", b"[]")
    corpus.post("trailing-comma", plain[:-1] + b",}")
    corpus.post("size-16384", sized(JOURNEY, 16384))
    corpus.post("size-16385", sized(JOURNEY, 16385))
    corpus.post("size-16383", sized(JOURNEY, 16383))

    encoded = quote(stop_id, safe="")
    for name, path in (
        ("openapi", "/openapi.json"), ("docs", "/docs"), ("redoc", "/redoc"),
        ("docs-oauth", "/docs/oauth2-redirect"), ("healthz-slash", "/healthz/"),
        ("stops-slash", f"/v1/stops/?near={NEAR}"), ("root", "/"), ("v1", "/v1"), ("app", "/app/"),
        ("app-index", "/app/index.html"), ("unmatched", "/v1/nothing"), ("double-slash", "//healthz"),
        ("dot-segment", "/v1/../healthz"), ("stop-encoded", f"/v1/stops/{encoded}"),
        ("stop-lower-hex", f"/v1/stops/{encoded.lower()}"), ("stop-plain", f"/v1/stops/{stop_id}"),
        ("stop-encoded-slash", f"/v1/stops/{encoded}%2F"), ("stop-space", f"/v1/stops/{encoded}%20"),
        ("stop-query-mark", f"/v1/stops/{encoded}?"), ("stop-semicolon", f"/v1/stops/{encoded};x=1"),
        ("stop-lines-encoded", f"/v1/stops/{encoded}/lines?limit=1"),
        ("trip-encoded-unknown", "/v1/trips/20261116_08%3A00_mot60day_1"),
    ):  # fmt: skip
        corpus.add("surface", name, path)
    for method in ("HEAD", "OPTIONS", "DELETE", "PUT"):
        corpus.add("surface", f"{method.lower()}-healthz", "/healthz", method)
        corpus.add(
            "surface",
            f"{method.lower()}-stops",
            f"/v1/stops?near={NEAR}&limit=2",
            method,
        )
    corpus.add("surface", "head-openapi", "/openapi.json", "HEAD")
    corpus.add("surface", "get-journeys", "/v1/journeys")
    corpus.add(
        "surface", "connection-close", "/healthz", headers=[("Connection", "close")]
    )
    corpus.add("surface", "after-close", "/healthz")
    info = {
        "stopId": stop_id, "gzipBoundaryBodiesFound": sorted(sizes),
        "groups": {g: sum(1 for row in corpus.rows if row["class"] == g)
                   for g in dict.fromkeys(row["class"] for row in corpus.rows)},
    }  # fmt: skip
    return corpus.rows, info


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default="http://127.0.0.1:8600")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    rows, info = build(Api(args.api))
    with open(args.output, "x", encoding="utf-8", newline="\n") as sink:
        sink.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    print(json.dumps({"requests": len(rows), "output": args.output} | info))
    return 0


if __name__ == "__main__":
    sys.exit(main())
