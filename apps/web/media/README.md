# README media

Screenshots and short screen recordings of the web test client for the repository's
[README](../../../README.md). Not tests: the specs only check that each screen is there
before they take its picture.

## Record

Node 22.12 or later and Playwright's Chromium (`npx playwright install chromium`, once).
From `apps/web`:

```bash
npm ci
npm run media:readme
```

The dev server starts in fixtures mode (MSW answers `/v1`; no API, Docker or credentials)
with `VITE_MAP_STYLE=openfreemap`, so the map draws real streets from OpenFreeMap. A browser
window opens and runs each flow at a 390 × 844 phone size; leave it alone until the run
ends (a few minutes). `HEADLESS=1` hides the window, but headless WebGL draws the map less
reliably. `OT_MEDIA_PORT` changes the dev server's port (default 5175).

Everything lands in `docs/media/readme/`:

- `{lang}-{theme}-{screen}.png`: screenshots at 2× (`screenshots.spec.ts`).
- `clip-{name}.webm` and `clip-{name}.json`: a recording per flow and the seconds to keep
  from it (`recordings.spec.ts`).

Each screen and each recording is its own test, so one that fails leaves the rest in place;
rerun just one with `npm run media:readme -- -g "stop-lines"` (any part of a test's name).

## Turn the recordings into GIFs

The README shows GIFs. With ffmpeg, for each `clip-{name}` (start and end from its JSON):

```bash
ffmpeg -ss <start> -to <end> -i clip-<name>.webm \
  -vf "fps=10,scale=270:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle" \
  -loop 0 <name>.gif
```

Keep each GIF under about 3 MB. The navigation clip moves the whole map, so it gets the
first 9 seconds only, at `fps=8` and `max_colors=80`. Delete the WebM and JSON files once
the GIFs are in.

## What it shows

Fixture data only: the sanitised recorded responses in `src/api/fixtures/` and the labelled
synthetic answers in `src/mocks/` (the Technion trip of 1 October 2026, Dizengoff Center's
lines). Navigation positions are simulated. None of it is a live timetable.
