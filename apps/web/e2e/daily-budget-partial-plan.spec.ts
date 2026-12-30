import { expect, test } from "@playwright/test";
import type { Route } from "@playwright/test";

import { axeProblems, overflowProblem, SCHEMES, settle, VIEWPORTS } from "./support/checks";
import { contractProblems } from "./support/contract";
import type { Answer } from "./support/contract";
import { askBetweenParts, openSeries, REFUSED, SENTENCES, SERIES_PLANS, seriesStates } from "./support/series";
import { defaultStubs } from "./support/stubs";
import type { Handler } from "./support/stubs";

// The `daily-budget-partial-plan` project (U-daily-budget-partial-plan-13, INT-011): a sort-again request that is done in
// parts, against a stubbed API. The last tests hold every stub against the OpenAPI document of the real api.

const JSON_TYPE = "application/json";
const THREE_VIEWPORTS = VIEWPORTS.filter((viewport) => [375, 768, 1280].includes(viewport.width));

for (const viewport of THREE_VIEWPORTS) {
  test.describe(`${String(viewport.width)} px`, () => {
    test.use({ viewport: { width: viewport.width, height: viewport.height } });

    // AC 11
    test("a plan paused for the budget says so with the checked count and claims no progress", async ({ page }) => {
      await openSeries(page, "paused");

      await expect(page.getByRole("status").filter({ hasText: SENTENCES.paused })).toContainText("Part 2, 340 mails checked over all parts.");
      await expect(page.getByRole("progressbar")).toHaveCount(0);
    });

    // AC 12
    test("part 1 is ready: its number, the total and that the next part follows, with the mails to decide on", async ({ page }) => {
      await openSeries(page, "ready");

      await expect(page.getByText("Part 1, 250 mails checked over all parts.")).toBeVisible();
      await expect(page.getByRole("heading", { name: "Mails that would move" })).toBeVisible();
      await expect(page.getByText(SENTENCES.paused)).toHaveCount(0);
    });

    // AC 5
    test("part 2 waits for part 1", async ({ page }) => {
      await openSeries(page, "waiting");

      await expect(page.getByText(SENTENCES.waiting)).toBeVisible();
    });

    // AC 16
    test("an expired series says so and offers no part", async ({ page }) => {
      await openSeries(page, "expired");

      await expect(page.getByRole("heading", { name: "Mails that would move" })).toHaveCount(0);
      await expect(page.getByRole("button", { name: /^Move|^Approve/ })).toHaveCount(0);
    });

    // AC 17
    test("sorting again between two parts is refused in plain words and the form stays usable", async ({ page }) => {
      await askBetweenParts(page);

      await expect(page.getByRole("alert")).toHaveText(REFUSED);
      await expect(page.getByRole("textbox", { name: "Confidence threshold (%)" })).toBeEditable();
      await expect(page.getByRole("button", { name: "Sort everything again" })).toBeEnabled();
    });

    for (const scheme of SCHEMES) {
      for (const state of seriesStates()) {
        test(`${state.name}, ${scheme}: no axe violation and no horizontal scroll`, async ({ page }) => {
          await page.emulateMedia({ colorScheme: scheme });
          await state.open(page);
          await settle(page);

          expect.soft(await axeProblems(page), "axe with colour contrast").toEqual([]);
          expect.soft(await overflowProblem(page), "horizontal scroll").toBeNull();
        });
      }
    }
  });
}

const planProblems = (body: unknown): string[] => contractProblems("GET", "/api/plan", { status: 200, type: JSON_TYPE, body });

/** Runs a handler against a route that only remembers what was sent. */
async function answerOf(handler: Handler, path: string): Promise<Answer> {
  const sent: Answer[] = [];
  const route = {
    request: () => ({ url: () => `http://stub${path}`, postDataJSON: () => null }),
    fulfill: ({ status, contentType, body }: { status: number; contentType?: string; body?: string }) => {
      sent.push({ status, type: contentType, body: contentType === JSON_TYPE ? (JSON.parse(body ?? "null") as unknown) : body });
      return Promise.resolve();
    },
  };
  await handler(route as unknown as Route, { n: 0, state: { signedIn: true } });
  const [answer] = sent;
  if (answer === undefined) {
    throw new Error(`the stub of ${path} answered nothing`);
  }
  return answer;
}

test.describe("the stubs match the contract of the api", () => {
  for (const [name, plan] of Object.entries(SERIES_PLANS)) {
    test(`the plan "${name}"`, () => {
      expect(planProblems(plan)).toEqual([]);
    });
  }

  for (const [name, path, method, handler] of defaultStubs()) {
    test(`the default answer of ${name}`, async () => {
      expect(contractProblems(method, path, await answerOf(handler, path))).toEqual([]);
    });
  }

  test("a body that drifts is caught", () => {
    expect(planProblems({ ...SERIES_PLANS.paused, pauseReason: "lunch" })).not.toEqual([]);
    expect(planProblems({ ...SERIES_PLANS.paused, cursor: "x" })).toEqual(["body.cursor is not in the contract"]);
    expect(planProblems({ ...SERIES_PLANS.paused, part: "2" })).not.toEqual([]);
  });
});
