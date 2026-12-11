import { expect, test } from "@playwright/test";
import {
  MAP_READY_MS,
  PHONE,
  STOP_ID,
  clipClock,
  label,
  openCompare,
  openHome,
  openNavigate,
  optionButtons,
  seed,
  seedPlan,
  seedTrip,
  stopRows,
  stopsLayer,
} from "./helpers";

// README recordings (see media/README.md): each is its own test and writes a WebM with a
// trim file; the GIFs in docs/media/readme/ are cut from them.

test.use({ ...PHONE, video: { mode: "on", size: { width: 390, height: 844 } } });

test.describe("recordings", () => {
  test("stop: the lines draw out from the stop, then one line's whole route", async ({ page }) => {
    const clip = clipClock();
    await seed(page, "en", "dark");
    await openHome(page);
    clip.start();
    await page.waitForTimeout(1_000);
    // Pins sit close together and under tags: open the stop with the keyboard, as the e2e specs do.
    await stopsLayer(page).locator(`[data-stop-id="${STOP_ID}"]`).getByRole("button").first().press("Enter");
    await expect(page).toHaveURL(/#\/stop\//);
    await expect(stopRows(page, "en").first()).toBeVisible({ timeout: MAP_READY_MS });
    await page.waitForTimeout(3_000);
    await stopRows(page, "en").nth(3).click();
    await page.waitForTimeout(3_000);
    await stopRows(page, "en").nth(3).click();
    await page.waitForTimeout(1_500);
    await clip.save(page, "stop-lines");
  });

  test("home: a group of stops zooms in and lists its stops", async ({ page }) => {
    const clip = clipClock();
    await seed(page, "en", "dark");
    await openHome(page);
    const group = stopsLayer(page).getByRole("button", { name: label("en", "stops.group") }).first();
    await expect(group).toBeAttached({ timeout: MAP_READY_MS });
    clip.start();
    await page.waitForTimeout(1_000);
    await group.press("Enter");
    const rows = page.locator(".stop-group__row");
    await expect(rows.first()).toBeVisible();
    await page.waitForTimeout(2_500);
    await rows.nth(1).click();
    await page.waitForTimeout(2_500);
    await clip.save(page, "stop-groups");
  });

  test("plan: choose an option, its details leg by leg, then start", async ({ page }) => {
    const clip = clipClock();
    await seed(page, "en", "dark");
    await seedPlan(page);
    await openCompare(page, "en");
    clip.start();
    await page.waitForTimeout(1_000);
    await optionButtons(page, "en").nth(1).click();
    await page.waitForTimeout(2_000);
    await page.getByRole("button", { name: label("en", "compare.details") }).click();
    const legs = page.locator("button.compare-tl-leg");
    await expect(legs.first()).toBeVisible();
    await page.waitForTimeout(2_500);
    await legs.nth(2).click();
    await page.waitForTimeout(2_500);
    await page.getByRole("button", { name: label("en", "route.all") }).click();
    await page.waitForTimeout(2_000);
    await page.getByRole("button", { name: label("en", "compare.start") }).click();
    await expect(page.locator(".nav-answer, .nav-missed")).toBeVisible({ timeout: MAP_READY_MS });
    await page.waitForTimeout(3_000);
    await clip.save(page, "plan-trip");
  });

  test("navigate: simulated positions move along the trip and the steps advance", async ({ page }) => {
    const clip = clipClock();
    await seed(page, "en", "dark");
    await seedTrip(page);
    await openNavigate(page);
    const sheet = page.locator(".sheet");
    for (let i = 0; i < 3 && (await sheet.getAttribute("data-snap")) !== "full"; i += 1) {
      await page.locator(".sheet-handle").click();
    }
    await expect(sheet).toHaveAttribute("data-snap", "full");
    await page.getByRole("combobox", { name: label("en", "nav.sim.speed") }).selectOption("120");
    await page.waitForTimeout(500);
    clip.start();
    await page.waitForTimeout(800);
    await page.getByRole("checkbox", { name: label("en", "nav.sim.toggle") }).check();
    await page.waitForTimeout(12_000);
    await clip.save(page, "navigate-sim");
  });
});
