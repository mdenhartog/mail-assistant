import type { PauseReason, PlanState, PlanView } from "@/api/plan/plan.types";
import { countText } from "@/features/categories/copy";

export { countText };

const DAY = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short" });
const CLOCK = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit" });

/** "14:20" in the reader's own time zone; an unreadable value gives null. */
export function clockText(iso: string | null): string | null {
  if (iso === null) {
    return null;
  }
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : CLOCK.format(date);
}

/** "15 Nov" in the reader's own time zone: the one date format of the review; an unreadable value gives null. */
function dayText(iso: string | null): string | null {
  if (iso === null) {
    return null;
  }
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : DAY.format(date);
}

/** " on 15 Nov at 14:20" for the end of a plan, or "" when the time is unknown, so a sentence stays true. */
export function onDayAtText(iso: string | null): string {
  const day = dayText(iso);
  const clock = clockText(iso);
  return day === null || clock === null ? "" : ` on ${day} at ${clock}`;
}

export const SKIPPED_FALLBACK = "You moved this mail yourself, so I left it alone.";
export const FAILED_FALLBACK = "Gmail did not accept the change. It stays where it was.";

/** The button of the sticky bar says what it does; the line beside it says that only labels change. */
export function moveLabel(count: number): string {
  return `Move ${countText(count)} to their new categories`;
}

export const LABELS_ONLY_HELPER = "Only labels change, nothing is deleted";

export const DECISION_TEXT = {
  approved: "Will move",
  rejected: "Stays in place",
  pending: "Not decided yet",
} as const;

export const TIP_LABEL = "This is a suggestion, nothing was changed.";

/** What the pair of a mail is: the old or new topic and extra label, as full names, or "none" when it has no such label. */
export function pairText(side: "From" | "To", topic: string | null, extra: string | null): string {
  return `${side} topic ${topic ?? "none"}, extra ${extra ?? "none"}`;
}

export function confidenceText(pct: number): string {
  return `Model confidence ${String(pct)} %`;
}

export interface AutoCounts {
  moved: number;
  scheduled: number;
  skipped: number;
}

function plural(count: number, one: string, many: string): string {
  return count === 1 ? one : many;
}

/** "5 mails were already moved on their own, 12 are scheduled and 1 was skipped."; null when all three are 0. */
export function autoText({ moved, scheduled, skipped }: AutoCounts): string | null {
  const parts = [
    { count: moved, text: plural(moved, "was already moved on its own", "were already moved on their own") },
    { count: scheduled, text: plural(scheduled, "is scheduled", "are scheduled") },
    { count: skipped, text: plural(skipped, "was skipped", "were skipped") },
  ].filter((part) => part.count > 0);
  const words = parts.map((part, index) => `${String(part.count)} ${index === 0 ? `${plural(part.count, "mail", "mails")} ` : ""}${part.text}`);
  const last = words.pop();
  if (last === undefined) {
    return null;
  }
  return `${words.length === 0 ? last : `${words.join(", ")} and ${last}`}.`;
}

const PAUSE_TEXT: Record<PauseReason, (part: number) => string> = {
  budget: () => "Paused: the daily budget is used. It continues tomorrow.",
  pace: () => "Paused: the agent spreads the work over the day. It continues in a few hours.",
  waiting_for_part: (part) => `The next part waits until you have finished part ${String(part)}.`,
  cursor_lost: () => "The place where this part ended is gone, so no further part comes. You can sort again after this one.",
  expired: () => "This series ended because it was open for 14 days.",
  ended: () => "This series ended.",
};

/** The states of a part that closed and that the user or the apply still has to finish. */
const OPEN_PART: ReadonlySet<PlanState | null> = new Set<PlanState>(["ready", "scheduled", "applying"]);

/** One plain sentence on why the series does not go on; null while it does or when there is no series. */
export function pauseText({ part, pauseReason, state }: PlanView): string | null {
  if (part === null || pauseReason === null) {
    return null;
  }
  // The build stopped for the budget or the pace, but what the next part waits for now is the open part.
  const stopped = pauseReason === "budget" || pauseReason === "pace";
  return PAUSE_TEXT[stopped && OPEN_PART.has(state) ? "waiting_for_part" : pauseReason](part);
}

/** The reasons after which another part still comes. */
const GOES_ON: ReadonlySet<PauseReason | null> = new Set<PauseReason>(["budget", "pace", "waiting_for_part"]);

/** Whether more parts are still to come: the series waits, but it has not ended. */
export function seriesGoesOn({ part, pauseReason }: PlanView): boolean {
  return part !== null && GOES_ON.has(pauseReason);
}

/** Whether the user decided on every mail and keeps them all: finishing such a review moves nothing. */
export function keepsAll({ counts }: PlanView): boolean {
  return counts.items > 0 && counts.rejected === counts.items;
}

/** "Part 2, 340 mails checked over all parts."; null without a series or while nothing was checked. */
export function seriesText({ part, seriesChecked }: PlanView): string | null {
  return part === null || seriesChecked === 0 ? null : `Part ${String(part)}, ${countText(seriesChecked)} checked over all parts.`;
}
