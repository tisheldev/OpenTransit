import { expect, test } from "@playwright/test";
import type { Lang } from "../src/i18n/messages";
import {
  LINE,
  MAP_READY_MS,
  PHONE,
  label,
  openCompare,
  openHome,
  openNavigate,
  openStop,
  seed,
  seedPlan,
  seedTrip,
  settle,
  shoot,
  stopRows,
  type Theme,
} from "./helpers";

// README screenshots (see media/README.md): each screen is its own test, so one that fails
// leaves the others' files in place.

test.use(PHONE);

const SHOTS: Array<{ lang: Lang; theme: Theme; screens: string[] }> = [
  { lang: "en", theme: "dark", screens: ["home", "stop", "stop-line", "line", "compare", "route", "navigate"] },
  { lang: "he", theme: "dark", screens: ["home", "stop", "compare", "navigate"] },
  { lang: "en", theme: "light", screens: ["home", "stop", "compare"] },
];

test.describe("screenshots", () => {
  for (const { lang, theme, screens } of SHOTS) {
    for (const screen of screens) {
      test(`${lang} ${theme} ${screen}`, async ({ page }) => {
        const name = `${lang}-${theme}-${screen}`;
        await seed(page, lang, theme);
        switch (screen) {
          case "home":
            await openHome(page);
            break;
          case "stop":
            await openStop(page, lang);
            break;
          case "stop-line":
            await openStop(page, lang);
            await stopRows(page, lang).nth(3).click();
            await settle(page, 2_500);
            break;
          case "line":
            await page.goto(`./${LINE}`);
            await expect(page.getByRole("list", { name: label(lang, "line.stops") })).toBeVisible({ timeout: MAP_READY_MS });
            await settle(page, 3_000);
            break;
          case "compare":
            await seedPlan(page);
            await openCompare(page, lang);
            break;
          case "route":
            await seedPlan(page);
            await openCompare(page, lang);
            await page.getByRole("button", { name: label(lang, "compare.details") }).click();
            await expect(page.locator("button.compare-tl-leg").first()).toBeVisible();
            await settle(page, 2_500);
            break;
          case "navigate":
            await seedTrip(page);
            await openNavigate(page);
            break;
          default:
            throw new Error(`unknown screen ${screen}`);
        }
        await shoot(page, name);
      });
    }
  }
});

