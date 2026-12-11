import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { expect, type Page } from "@playwright/test";
import { dictionaries, type Lang, type MessageKey } from "../src/i18n/messages";

// Shared by the README media specs (see media/README.md). Flows follow the mocked e2e specs
// (e2e/*.spec.ts) and use the same fixture data.

export type Theme = "dark" | "light";

export const OUT = fileURLToPath(new URL("../../../docs/media/readme/", import.meta.url));
mkdirSync(OUT, { recursive: true });

/** A phone the size of an iPhone 12–15 (390 × 844), drawn at 2× for sharp screenshots. */
export const PHONE = {
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 2,
  isMobile: true,
  hasTouch: true,
  // The passenger 40 m from Dizengoff Center, as in the e2e specs.
  permissions: ["geolocation"],
  geolocation: { latitude: 32.0753, longitude: 34.7749, accuracy: 20 },
};

export const STOP_ID = "mot:stop:13583";
export const STOP = "#/stop/mot%3Astop%3A13583";
export const LINE = "#/line/5%3A10008";
/** Pins, tags and basemap tiles can take a while on a cold dev server. */
export const MAP_READY_MS = 45_000;

// ---------------------------------------------------------------- helpers

function escapeRe(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** An accessible name from the app's own dictionary; unfilled {placeholders} match anything. */
export function label(lang: Lang, key: MessageKey, values: Record<string, string | number> = {}): RegExp {
  const source = dictionaries[lang][key]
    .split(/(\{\w+\})/)
    .map((part) => {
      const name = part.match(/^\{(\w+)\}$/)?.[1];
      if (name === undefined) return escapeRe(part);
      return name in values ? escapeRe(String(values[name])) : ".+?";
    })
    .join("");
  return new RegExp(`^${source}$`);
}

const saved = (id: string, text: string, latitude: number, longitude: number) => ({
  id,
  label: text,
  latitude,
  longitude,
  stopId: null,
  placeRefHint: null,
  savedAt: "2026-10-31T10:00:00+02:00",
});

/** Language, theme and a saved Home and favourite, written once per tab before the app starts. */
export async function seed(page: Page, lang: Lang, theme: Theme): Promise<void> {
  const state = {
    version: 1,
    settings: { lang, theme },
    home: saved("home", lang === "he" ? "דיזנגוף 50, תל־אביב–יפו" : "Dizengoff 50, Tel Aviv-Yafo", 32.075215, 34.775697),
    work: null,
    favourites: [saved("fav-1", lang === "he" ? "טכניון" : "Technion", 32.7767, 35.0231)],
    recents: [],
  };
  await page.addInitScript((value) => {
    if (!sessionStorage.getItem("media-seeded")) {
      localStorage.setItem("opentransit", value);
      sessionStorage.setItem("media-seeded", "1");
    }
  }, JSON.stringify(state));
}

/** The plan draft Compare opens with (Dizengoff Center to the Technion, as in compare.spec). */
const draft = {
  from: {
    type: "place",
    place: {
      label: "דיזנגוף סנטר",
      locality: "תל אביב-יפו",
      kind: "stop",
      latitude: 32.0753,
      longitude: 34.7749,
      stopId: STOP_ID,
      placeRef: null,
      refGenerationId: null,
    },
  },
  to: {
    type: "place",
    place: {
      label: "טכניון",
      locality: "חיפה",
      kind: "pin",
      latitude: 32.7767,
      longitude: 35.0231,
      stopId: null,
      placeRef: null,
      refGenerationId: null,
    },
  },
  when: { mode: "depart_at", wall: "2026-10-01T08:00", offset: "auto" },
};

export async function seedPlan(page: Page): Promise<void> {
  await page.addInitScript((value) => sessionStorage.setItem("opentransit:plan", value), JSON.stringify(draft));
}

interface Recorded {
  journeys: { data: { journeys: Array<{ legs: Array<{ transit: { engineTripId: string } | null }> }> }; meta: unknown };
  trips: Record<string, unknown>;
}

/** An active trip from the recorded oct31a journeys (as navigate.spec seeds it). */
export async function seedTrip(page: Page, index = 2): Promise<void> {
  const recorded = JSON.parse(
    readFileSync(new URL("../src/nav/testdata/recorded-oct31a-dizengoff-technion.json", import.meta.url), "utf8"),
  ) as Recorded;
  const journey = recorded.journeys.data.journeys[index]!;
  const refs = journey.legs.flatMap((leg) => (leg.transit ? [leg.transit.engineTripId] : []));
  const trip = {
    version: 1,
    journey,
    meta: recorded.journeys.meta,
    trips: Object.fromEntries(refs.map((ref) => [ref, recorded.trips[ref]])),
    startedAt: "2026-10-31T10:00:00.000Z",
    nav: { stepIndex: 0 },
    labels: { origin: "Dizengoff Center", destination: "Technion" },
  };
  await page.addInitScript((value) => {
    if (!sessionStorage.getItem("media-trip")) {
      sessionStorage.setItem("opentransit:activeTrip", value);
      sessionStorage.setItem("media-trip", "1");
    }
  }, JSON.stringify(trip));
}

/** Let the basemap tiles, fonts and any entrance motion finish before a picture. */
export async function settle(page: Page, ms = 2_000): Promise<void> {
  await page.waitForLoadState("networkidle", { timeout: 15_000 }).catch(() => undefined);
  await page.waitForTimeout(ms);
}

export const stopsLayer = (page: Page) => page.getByTestId("stops-layer");

export async function openHome(page: Page): Promise<void> {
  await page.goto("./#/");
  await expect(stopsLayer(page)).toHaveAttribute("data-level", "signs", { timeout: MAP_READY_MS });
  await settle(page, 2_500);
}

export const stopRows = (page: Page, lang: Lang) =>
  page.getByRole("list", { name: label(lang, "stop.lines") }).getByRole("button");

export async function openStop(page: Page, lang: Lang): Promise<void> {
  await page.goto(`./${STOP}`);
  await expect(stopRows(page, lang).first()).toBeVisible({ timeout: MAP_READY_MS });
  await settle(page, 3_000);
}

export const optionButtons = (page: Page, lang: Lang) =>
  page.getByRole("list", { name: label(lang, "compare.options") }).getByRole("button");

export async function openCompare(page: Page, lang: Lang): Promise<void> {
  await page.goto("./#/compare");
  await expect(page.locator(".compare")).toBeVisible({ timeout: MAP_READY_MS });
  await expect(optionButtons(page, lang).first()).toBeVisible({ timeout: MAP_READY_MS });
  await settle(page, 2_500);
}

export async function openNavigate(page: Page): Promise<void> {
  await page.goto("./#/navigate");
  await expect(page.locator(".nav-answer, .nav-missed")).toBeVisible({ timeout: MAP_READY_MS });
  await settle(page, 2_500);
}

export async function shoot(page: Page, name: string): Promise<void> {
  await page.screenshot({ path: `${OUT}${name}.png` });
}

/**
 * A recording: the video runs from the moment the page opens, so the loading frames are
 * cut away later with the trim file written here (seconds from the page's first frame).
 */
export function clipClock() {
  const t0 = Date.now();
  let start = 0;
  return {
    start: () => {
      start = (Date.now() - t0) / 1_000;
    },
    save: async (page: Page, name: string) => {
      const end = (Date.now() - t0) / 1_000;
      const video = page.video();
      await page.close();
      if (!video) throw new Error("no video: the recording tests need video on");
      await video.saveAs(`${OUT}clip-${name}.webm`);
      writeFileSync(`${OUT}clip-${name}.json`, `${JSON.stringify({ start, end }, null, 2)}\n`);
    },
  };
}

