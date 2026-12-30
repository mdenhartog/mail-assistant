import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { expectNoAxeViolations } from "@/test/axe";
import { json } from "@/test/categories";
import { NO_PLAN, PLAN_ID, READY, wirePlan } from "@/test/plan";
import { renderReview } from "@/test/review";

afterEach(() => {
  vi.unstubAllGlobals();
});

const LAST = { id: PLAN_ID, state: "applied", endedAt: "2026-11-15T13:00:00Z", movedCount: 3 };
const PART_1 = { part: 1, seriesChecked: 250, seriesEstimate: 4800 };
const PART_2 = { part: 2, seriesChecked: 340, seriesEstimate: 4800 };
const BUDGET = "Paused: the daily budget is used. It continues tomorrow.";
const PACE = "Paused: the agent spreads the work over the day. It continues in a few hours.";
const WAITING = "The next part waits until you have finished part 1.";

async function show(plan: object): Promise<HTMLElement> {
  wirePlan({ plan: () => json(plan), items: () => json({ items: [], page: 1, hasMore: false }) });
  return renderReview();
}

/** The live region that holds the sentence. */
async function status(sentence: string): Promise<HTMLElement> {
  const region = (await screen.findByText(sentence)).closest<HTMLElement>('[role="status"]');
  if (region === null) {
    throw new Error("the sentence is not in a status region");
  }
  return region;
}

describe("Review moves: why a plan in parts waits (AC 11)", () => {
  it.each([
    ["budget", BUDGET],
    ["pace", PACE],
    ["waiting_for_part", WAITING],
    ["cursor_lost", "The place where this part ended is gone, so no further part comes. You can sort again after this one."],
    ["expired", "This series ended because it was open for 14 days."],
    ["ended", "This series ended."],
  ])("given %s between two parts, then a polite status has the plain sentence and the counts", async (reason, sentence) => {
    const container = await show({ ...NO_PLAN, ...PART_1, pauseReason: reason });

    const region = await status(sentence);

    expect(region).toHaveTextContent("Part 1, 250 mails checked over all parts.");
    expect(region.querySelector("a, button")).toBeNull();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it.each([
    ["budget", BUDGET],
    ["pace", PACE],
  ])("given a part that is being built stops for %s, then no progress is claimed", async (reason, sentence) => {
    await show({ ...READY, state: "building", groups: [], ...PART_2, pauseReason: reason });

    expect(await status(sentence)).toHaveTextContent("Part 2, 340 mails checked over all parts.");
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    expect(document.querySelector('[aria-busy="true"]')).toBeNull();
    expect(screen.queryByText(/of about|being prepared/)).not.toBeInTheDocument();
  });

  it("given nothing was checked yet, then the sentence stands without a count", async () => {
    await show({ ...READY, state: "building", groups: [], part: 1, seriesChecked: 0, seriesEstimate: 0, pauseReason: "budget" });

    await status(BUDGET);

    expect(screen.queryByText(/checked/)).not.toBeInTheDocument();
  });

  it("given one mail was checked, then the count is singular", async () => {
    await show({ ...NO_PLAN, part: 1, seriesChecked: 1, seriesEstimate: 9, pauseReason: "budget" });

    expect(await status(BUDGET)).toHaveTextContent("Part 1, 1 mail checked over all parts.");
  });
});

describe("Review moves: the part and the totals over the series (AC 12, AC 5)", () => {
  it("given part 2 is being built, then its number and the totals over all parts show", async () => {
    await show({ ...READY, state: "building", groups: [], ...PART_2 });

    expect(await screen.findByText("Part 2: 340 of about 4800 checked, nothing moves yet.")).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Mails checked" })).toHaveAttribute("aria-valuenow", "340");
  });

  it.each([0, null])("given a build with nothing checked and an estimate of %s, then no count is claimed", async (estimate) => {
    await show({
      ...READY,
      state: "building",
      groups: [],
      progress: { ...READY.progress, checked: 0, estimate },
      part: 1,
      seriesChecked: 0,
      seriesEstimate: estimate,
    });

    expect(await screen.findByText(/The review is being prepared/)).toBeInTheDocument();
    expect(screen.queryByText(/checked/)).not.toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it.each(["budget", "pace", "waiting_for_part"])(
    "given part 1 is ready and more mail waits (%s), then it says that part 2 waits for part 1",
    async (reason) => {
      const container = await show({ ...READY, ...PART_1, pauseReason: reason });

      expect(await status(WAITING)).toHaveTextContent("Part 1, 250 mails checked over all parts.");
      expect(await screen.findByRole("heading", { name: "Mails that would move" })).toBeInTheDocument();
      expect(screen.queryByText(BUDGET)).not.toBeInTheDocument();
      await expectNoAxeViolations(container);
    },
  );

  it.each(["scheduled", "applying"])("given part 1 is %s, then the wait shows above its own notice", async (state) => {
    await show({ ...READY, state, applyAfter: "2026-11-15T14:20:00Z", ...PART_1, pauseReason: "waiting_for_part" });

    await status(WAITING);
    expect(screen.getByText(/^Your mails/)).toBeInTheDocument();
  });

  it("given the last part is ready, then the number and the total show without a wait", async () => {
    await show({ ...READY, ...PART_2 });

    expect(await screen.findByText("Part 2, 340 mails checked over all parts.")).toBeInTheDocument();
    expect(screen.queryByText(/next part waits/)).not.toBeInTheDocument();
  });

  it("given an ended series with an open part, then the end shows and the part can still be reviewed", async () => {
    await show({ ...READY, ...PART_2, pauseReason: "ended" });

    await status("This series ended.");
    expect(await screen.findByRole("heading", { name: "Mails that would move" })).toBeInTheDocument();
  });

  it("given part 1 was applied and part 2 comes tomorrow, then Move back of part 1 stays there", async () => {
    await show({ ...NO_PLAN, ...PART_1, pauseReason: "budget", lastPlan: LAST });

    await status(BUDGET);
    expect(await screen.findByRole("button", { name: "Move back" })).toBeInTheDocument();
  });

  it("given a part without anything to review was closed, then nothing says that the review was replaced", async () => {
    await show({ ...NO_PLAN, ...PART_1, pauseReason: "budget", lastPlan: { ...LAST, state: "replaced", movedCount: 0 } });

    await status(BUDGET);
    expect(screen.queryByText(/was replaced|No review is open/)).not.toBeInTheDocument();
  });

  it("given the last part of a series left older mail out, then the note counts the mails of all parts", async () => {
    await show({ ...READY, ...PART_2, progress: { ...READY.progress, checked: 90, notLookedAt: 7 } });

    expect(await screen.findByText(/^This series covers the newest 340 mails\. 7 older mails were not looked at/)).toBeInTheDocument();
  });

  it("given a series the user cancelled, then the end and the cancelled review both show", async () => {
    await show({ ...NO_PLAN, ...PART_1, pauseReason: "ended", lastPlan: { ...LAST, state: "cancelled", movedCount: 0 } });

    await status("This series ended.");
    expect(screen.getByText(/^This review was cancelled/)).toBeInTheDocument();
  });

  it("given a series that is done, then only the last review shows", async () => {
    await show({ ...NO_PLAN, ...PART_2, lastPlan: LAST });

    expect(await screen.findByText(/^3 mails were moved/)).toBeInTheDocument();
    expect(screen.queryByText(/over all parts/)).not.toBeInTheDocument();
  });
});
