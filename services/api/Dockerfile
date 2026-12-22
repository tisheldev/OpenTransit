# Build with the web client as a named context (BuildKit), from the repository root:
#   docker build --build-context web=apps/web -t opentransit-api services/api
# The built client lands in /app/client; it is served at /app/ only when the container
# sets OPENTRANSIT_CLIENT_DIR=/app/client (off by default; root compose.yaml sets it).
FROM node:22.23.4-bookworm-slim@sha256:4b150b48b4116e2a22f2c39cc27025fbf4f153e2078fd3b14d159fdb5c7279da AS client
WORKDIR /web
COPY --from=web package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY --from=web tsconfig.json vite.config.ts index.html ./
COPY --from=web public ./public
COPY --from=web src ./src
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.11.26@sha256:3d868e555f8f1dbc324afa005066cd11e1053fc4743b9808ca8025283e65efa5 AS uv
FROM python:3.14.6-slim-bookworm@sha256:4c92ffcde4dd6f1ff72a24518f49fd4990b27134987dfa31a733badde66df9f8
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=0
COPY pyproject.toml uv.lock .python-version ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable
COPY --from=client /web/dist /app/client
RUN useradd --uid 10001 --create-home api
USER 10001
# Keep idle client connections open longer than a load balancer's idle timeout (ALB default
# 60 s), so the proxy never reuses a connection uvicorn already closed (sporadic 502s). The
# uvicorn CLI reads it, so it also applies to commands that replace CMD (ECS task definitions).
ENV UVICORN_TIMEOUT_KEEP_ALIVE=75
# uvloop (in the lock for Linux) is picked up by uvicorn's default `--loop auto`: the same
# bytes on the wire for less CPU per request. The HTTP parser stays h11 by name: `--http auto`
# would switch to httptools as soon as that package were installed, and httptools answers
# malformed and unusual requests differently (other 400 bodies, no 16 KiB head limit,
# missing Host accepted). Changing the parser is a decision about those responses.
ENV UVICORN_HTTP=h11
# glibc gives every thread that allocates while another holds the lock its own arena, and
# an arena keeps what its thread once used. The request threads (SQLite reads) come and go,
# so with the default of eight arenas a core the process spread the same live data over
# up to twelve of them; two (the main one and one shared by the threads) held 30 MiB less
# after twenty thousand mixed requests at the same CPU per request. One arena was no
# smaller than two. Read by glibc at start, so it applies to any command run in the image.
ENV MALLOC_ARENA_MAX=2
# A fixed threshold keeps every block of 128 KiB or more (response bodies, engine answers,
# large lists) in its own mapping that returns to the system when freed. Left to adjust
# itself, glibc raises the threshold to the largest block it has seen freed and then cuts
# such blocks from the heap, where the holes they leave are not given back. Measured: 25 MiB
# less after 400 of the heaviest stop pages and 7 to 15 MiB less after twenty thousand
# mixed requests, for under one percent more CPU. Setting either value fixes both.
ENV MALLOC_MMAP_THRESHOLD_=131072
ENV MALLOC_TRIM_THRESHOLD_=131072
CMD ["/app/.venv/bin/uvicorn", "opentransit.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--log-level", "info"]
