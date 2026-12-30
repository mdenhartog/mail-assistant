import { expect } from "@playwright/test";
import type { Page } from "@playwright/test";

import { NO_PLAN, PLAN, reply, stubApi } from "./stubs";
import type { Handlers } from "./stubs";
import type { UiState } from "./states";

const PART_1 = { part: 1, seriesChecked: 250, seriesEstimate: 4800 } as const;
const PART_2 = { part: 2, seriesChecked: 340, seriesEstimate: 4800 } as const;
const PROGRESS = { ...PLAN.progress, estimate: 4800 } as const;

/** What `GET /api/plan` answers for a sort-again request that is done in parts (INT-011, ADR-0063). */
export const SERIES_PLANS = {
  /** Part 2 is being built and the daily budget is used. */
  paused: { ...NO_PLAN, id: PLAN.id, state: "building", progress: { ...PROGRESS, checked: 90 }, ...PART_2, pauseReason: "budget" },
  /** Part 1 has just closed: the build stopped for the budget and more mail waits. */
  ready: { ...PLAN, progress: { ...PROGRESS, checked: 250 }, ...PART_1, pauseReason: "budget" },
  /** The agent has looked: part 2 waits for part 1. */
  waiting: { ...PLAN, progress: { ...PROGRESS, checked: 250 }, ...PART_1, pauseReason: "waiting_for_part" },
  /** Part 1 is done and part 2 comes tomorrow. */
  between: { ...NO_PLAN, ...PART_1, pauseReason: "budget" },
  /** A part stayed open for 14 days. */
  expired: { ...NO_PLAN, ...PART_2, pauseReason: "expired" },
} as const;

export const SENTENCES = {
  paused: "Paused: the daily budget is used. It continues tomorrow.",
  ready: "The next part waits until you have finished part 1.",
  waiting: "The next part waits until you have finished part 1.",
  between: "Paused: the daily budget is used. It continues tomorrow.",
  expired: "This series ended because a part stayed open for 14 days.",
} as const satisfies Record<keyof typeof SERIES_PLANS, string>;

export const REFUSED = "A plan is still open, or its next part has yet to come. Wait until it is finished or cancelled.";

type SeriesPlan = keyof typeof SERIES_PLANS;

/** Opens "Review moves" on the plan and waits for its sentence. */
export async function openSeries(page: Page, plan: SeriesPlan): Promise<void> {
  await stubApi(page, { signedIn: true, getPlan: reply(200, SERIES_PLANS[plan]) });
  await page.goto("/review");
  await expect(page.getByRole("status").filter({ hasText: SENTENCES[plan] })).toBeVisible();
}

/** Asks to sort again between two parts; the api refuses with a 409. */
export async function askBetweenParts(page: Page, handlers: Handlers = {}): Promise<void> {
  await stubApi(page, { signedIn: true, getPlan: reply(200, SERIES_PLANS.between), postResort: reply(409), ...handlers });
  await page.goto("/categories");
  await page.getByRole("button", { name: "Sort everything again" }).click();
  await expect(page.getByRole("alert").filter({ hasText: REFUSED })).toBeVisible();
}

function state(name: string, reach: (page: Page) => Promise<void>): UiState {
  return {
    name,
    open: async (page) => {
      await reach(page);
      return () => undefined;
    },
  };
}

/** The states of a plan in parts; the same checks run on them as on the other states. */
export function seriesStates(): UiState[] {
  return [
    state("review: part 2 paused for the budget", (page) => openSeries(page, "paused")),
    state("review: part 1 ready with more mail waiting", (page) => openSeries(page, "ready")),
    state("review: part 2 waits for part 1", (page) => openSeries(page, "waiting")),
    state("review: between two parts", (page) => openSeries(page, "between")),
    state("review: series expired", (page) => openSeries(page, "expired")),
    state("categories: sort again between two parts", (page) => askBetweenParts(page)),
  ];
}
