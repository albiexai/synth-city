import type { HealthBottleneckStage } from "@/types/factory";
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

/** "a", "a and b", "a, b and c". */
export function joinWithAnd(names: string[]): string {
  return names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

export const stageName = (stage: HealthBottleneckStage) => stage.stage.replaceAll("_", " ");

/**
 * The stage with the actor that had to act, on every surface: "Waiting for the Leader (decision)" or
 * "Required check: e2e". Two waits of one actor (a decision and an effort wait, say) are different stages, so the label
 * of a wait names both.
 */
export function bottleneckStageLabel(stage: HealthBottleneckStage, labels?: ActorLabels): string {
  const actor = actorText(stage.actor, labels);
  const name = stageName(stage);
  if (stage.group === "waiting") return `Waiting for ${actor} (${name})`;
  return `${name.charAt(0).toUpperCase()}${name.slice(1)}: ${actor}`;
}

/** A share above zero and below 0.1 percent reads as "<0.1%", never as 0. The caller keeps its own number format. */
export const isTinyPercent = (percent: number) => percent > 0 && percent < 0.1;

/** A share, in percent, to one decimal. */
export function formatPercent(percent: number): string {
  return isTinyPercent(percent) ? "<0.1%" : `${Number(percent.toFixed(1))}%`;
}

export const CAMPAIGN_STATUS = { active: "Live", finishing: "Finishing", finished: "Finished" } as const;
export const ASK_ROLE = { leader: "Leader", supervisor: "Supervisor", verifier: "Verifier" } as const;

/** What an Ask pinned to an older snapshot says, wherever it is shown. */
export const STALE_NOTICE = "Stale: the pinned snapshot is out of date.";
