import type { HealthBottleneckStage, SnapshotReviewStats, SnapshotReviews } from "@/types/factory";
import { formatServerTime } from "@/lib/serverTime";
import { actorText, type ActorLabels } from "../../actorNames";

// #1663 part B: the campaign views format money, lists, stage labels, percentages and role names in one place.

const USD = new Map<number, Intl.NumberFormat>();
/** US dollars. A figure of 100 or more has no cents. One formatter is made for each fraction setting, not for each call. */
export function formatUsd(value: number): string {
  const digits = value >= 100 ? 0 : 2;
  let format = USD.get(digits);
  if (!format) {
    format = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: digits });
    USD.set(digits, format);
  }
  return format.format(value);
}

/** #2037: the one date-time format of the retrospective page: a medium date and the time to the minute. A span of seconds
 * (a pause) asks for the seconds. */
export function formatCampaignTime(value: string, { seconds = false }: { seconds?: boolean } = {}): string {
  return formatServerTime(value, { dateStyle: "medium", ...(seconds ? { timeStyle: "medium" } : { timeStyle: "short" }) });
}

/** "a", "a and b", "a, b and c". */
export function joinWithAnd(names: string[]): string {
  return names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

export const stageName = (stage: HealthBottleneckStage) =>
  stage.stage === "dispatch_builder_free" ? "dispatch (a builder was free)" : stage.stage.replaceAll("_", " ");

/**
 * The stage with the actor that had to act, on every surface: "Waiting for the Leader (decision)" or
 * "Required check: e2e". Two waits of one actor (a decision and an effort wait, say) are different stages, so the label
 * of a wait names both.
 */
export function bottleneckStageLabel(stage: HealthBottleneckStage, labels?: ActorLabels): string {
  const name = stageName(stage);
  if (stage.stage === "dispatch_builder_free") return `Waiting for ${name}`;
  const actor = actorText(stage.actor, labels);
  if (stage.group === "waiting") return `Waiting for ${actor} (${name})`;
  return `${name.charAt(0).toUpperCase()}${name.slice(1)}: ${actor}`;
}

/** A share above zero and below 0.1 percent reads as "<0.1%", never as 0. The caller keeps its own number format. */
export const isTinyPercent = (percent: number) => percent > 0 && percent < 0.1;

/** A share, in percent, to one decimal. */
export function formatPercent(percent: number): string {
  return isTinyPercent(percent) ? "<0.1%" : `${Number(percent.toFixed(1))}%`;
}

export const REVIEW_ROUNDS = ["0", "1", "2", "3+"] as const;
export const reviewBand = { "0-100": "0–100", "101-400": "101–400", "over-400": "Over 400", unknown: "Unknown" };

export function reviewFirstPass(stats: SnapshotReviewStats): string {
  return stats.first_pass_rate === null ? "Unavailable"
    : `${stats.first_pass_accepted} of ${stats.items} (${formatPercent(stats.first_pass_rate * 100)})`;
}

export const reviewCause = (cause: string | null) => cause ?? "Cause not recorded";

export function reviewEvidence(reviews: SnapshotReviews): string {
  const row = (label: string, stats: SnapshotReviewStats) => {
    const rounds = REVIEW_ROUNDS.map((round) => `${round} rounds = ${stats.rounds[round]}`).join(", ");
    const causes = stats.causes.map(({ cause, count }) => `${reviewCause(cause)} (${count})`).join(", ") || "None";
    return `${label} · n = ${stats.items} · ${rounds} · Median ${stats.median_rounds ?? "unavailable"} · First pass ${reviewFirstPass(stats)} · Blocking causes ${causes} · Unknown review evidence ${stats.unknown_items ?? 0}`;
  };
  const coverage = [reviews.coverage, ...reviews.unknown_reasons.map((reason) => reason.replaceAll("_", " "))];
  return ["Review rounds and first-pass acceptance", row("Overall", reviews.overall),
    ...reviews.by_size.map((stats) => row(reviewBand[stats.band], stats)), `Coverage · ${coverage.join(" · ")}`].join("\n");
}

export const CAMPAIGN_STATUS = { active: "Live", finishing: "Finishing", finished: "Finished" } as const;
export const ASK_ROLE = { leader: "Leader", supervisor: "Supervisor", verifier: "Verifier" } as const;

/** What an Ask pinned to an older snapshot says, wherever it is shown. */
export const STALE_NOTICE = "Stale: the pinned snapshot is out of date.";
