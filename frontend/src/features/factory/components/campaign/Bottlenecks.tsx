import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import type { CampaignSnapshot, HealthBottleneckStage, HealthBottleneckWindow } from "@/types/factory";
import { actorEvidence, type ActorLabels } from "../../actorNames";
import { formatDuration } from "../../auditSummary";
import { anchor } from "../styles";
import type { AskRole } from "./AskDialog";
import { ASK_ROLE, bottleneckStageLabel, reviewEvidence, stageName } from "./campaignFormat";
import { Coverage, UnrankedBottleneck } from "./CampaignMeasures";
import { Section } from "./SectionShell";
import { reasonsText, Unknown } from "./campaignReasons";
import type { Verifier } from "../../useVerifiers";

// #1493 (#1253 piece 4): the top bottlenecks of the live campaign page (design sections 5 and 8). The ranking and its
// thresholds are the snapshot's. This section shows them with their evidence, over the whole campaign so far. It names
// no kind of fix and never applies anything. A ranking that is unknown never reads as "none".

const SHOWN = 3;
const ASK_BUTTON = "h-auto min-h-11 max-w-full whitespace-normal wrap-anywhere py-2 text-left";
type BottleneckAsk = (role: AskRole, evidence: string, verifier?: Verifier) => void;

export function BottleneckStageLabel({ stage, labels }: { stage: HealthBottleneckStage; labels?: ActorLabels }) {
  return <>{bottleneckStageLabel(stage, labels)}</>;
}

const groupLabel = (stage: HealthBottleneckStage) => (stage.group === "waiting" ? "Waiting on someone" : "Process");
const percent = (share: number) => `${Math.round(share * 100)}%`;
/** The share of a stage. The ranking service decides which stages qualify, so a ranked stage always shows its rounded
 * share, also when the share serializes a hair under the cutoff. Only a stage that it did not qualify shows one
 * decimal, rounded down, so that it never reads as the cutoff. */
const shareText = (share: number, minShare: number, qualified: boolean) => {
  const rounded = Math.round(share * 100);
  return !qualified && share < minShare && rounded >= Math.round(minShare * 100) ? `${Math.floor(share * 1000) / 10}%` : `${rounded}%`;
};
const items = (count: number) => `${count} ${count === 1 ? "item" : "items"}`;
const total = (window: HealthBottleneckWindow) => (window.credited_seconds === null ? "unknown" : formatDuration(window.credited_seconds));
/** The time that shares are measured against, with the number of items of the window that it covers. */
const denominator = (window: HealthBottleneckWindow) =>
  `${total(window)} across ${window.items === null ? "an unknown number of items" : items(window.items)}`;

// The last top stage that the Director saw, per campaign. Browser storage can be blocked: the page works without it.
const storageKey = (campaignId: number) => `deck:campaign-top:${campaignId}`;
function lastSeen(campaignId: number): string | null {
  try {
    return window.localStorage.getItem(storageKey(campaignId));
  } catch {
    return null;
  }
}
function remember(campaignId: number, key: string) {
  try {
    window.localStorage.setItem(storageKey(campaignId), key);
  } catch {
    // Without storage there is no "new since your last visit", and nothing else changes.
  }
}

/** A part of the queue that rounds to 0% or 100% says so, so that it never reads as none or all of the queue. */
const queueShare = (share: number) => {
  const rounded = Math.round(share * 100);
  return share > 0 && rounded === 0 ? "less than 1%" : share < 1 && rounded === 100 ? "more than 99%" : percent(share);
};
/** #1906: what the free-builder wait (#1853) cannot show: the queue is measured per team scope, and time whose limit or
 * occupancy is unknown is never counted below the limit. */
function queueNotes(stage: HealthBottleneckStage): string[] {
  if (stage.stage !== "dispatch_builder_free") return [];
  const unknown = stage.queue_unknown_share;
  return ["Queue measured per team scope, not per repository",
    ...(unknown != null ? [`Partial: ${queueShare(unknown)} of the queue had an unknown limit or occupancy`] : [])];
}

/** The plain text of one card: exactly the figures that the card shows, and the rule that counted them. */
function evidence(rank: number, stage: HealthBottleneckStage, window: HealthBottleneckWindow, minShare: number, minItems: number,
  labels?: ActorLabels) {
  return [
    `Top bottleneck ${rank} of the live campaign page`,
    `Window: ${window.label}`,
    `Stage: ${stageName(stage)} (${stage.group === "waiting" ? "waiting on someone" : "process"})`,
    `Actor: ${actorEvidence(stage.actor, labels)}`,
    `Time: ${formatDuration(stage.credited_seconds)} · ${shareText(stage.share, minShare, true)} of waiting and process time (${denominator(window)})`,
    `Items: ${stage.items}`,
    `Median per item: ${formatDuration(stage.median_seconds)}`,
    ...(stage.small_sample ? ["Small sample: yes"] : []),
    `Counted at ${percent(minShare)} or more and ${minItems} or more items`,
    `Coverage: ${stage.coverage}`,
    ...queueNotes(stage),
  ].join("\n");
}

function Card({ rank, stage, window, minShare, minItems, teamId, campaignId, repository, isNew, onAsk, supervisor = false, verifiers, pinned, labels, reviewText }: {
  rank: number; campaignId: number; repository: string | null; stage: HealthBottleneckStage; window: HealthBottleneckWindow; minShare: number; minItems: number;
  teamId: number | null; isNew: boolean; onAsk?: BottleneckAsk; supervisor?: boolean; verifiers: Verifier[]; pinned: boolean;
  labels?: ActorLabels;
  reviewText?: string;
}) {
  const [copied, setCopied] = useState(false);
  const [manual, setManual] = useState(false);
  // The text is made from the card as it is now, so a refresh cannot leave stale evidence in the box.
  const body = evidence(rank, stage, window, minShare, minItems, labels);
  const clipboardBody = reviewText ? `${body}\n\n${reviewText}` : body;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(clipboardBody);
      setCopied(true);
      setManual(false);
    } catch {
      setCopied(false);
      setManual(true); // the clipboard is blocked: show the text to select
    }
  };
  const settings = stage.group === "waiting"
    ? { to: teamId === null ? "/teams" : `/teams/${teamId}`, label: "Open the team's settings" }
    : { to: "/repositories", label: "Open repository settings" };
  const [scopeNote, ...shareNotes] = queueNotes(stage); // the scope note fits the short group line, the share sits by coverage
  return (
    <article className="min-w-0 space-y-2 border-t pt-3 first:border-t-0 first:pt-0">
      <div className="flex min-w-0 items-start gap-2">
        <span aria-hidden="true" className="rounded-full border px-2 text-sm font-semibold">{rank}</span>
        <div className="min-w-0 space-y-1">
          <h4 className="text-base font-semibold wrap-anywhere">
            <span className="sr-only">{rank}. </span>
            <BottleneckStageLabel stage={stage} labels={labels} />
          </h4>
          <p className="text-xs text-muted-foreground">
            {groupLabel(stage)}
            {scopeNote && ` · ${scopeNote}`}
            {isNew && <> · <span className="rounded border px-1.5">New since your last visit</span></>}
          </p>
          <p className="text-sm wrap-anywhere">
            {formatDuration(stage.credited_seconds)} · {shareText(stage.share, minShare, true)} of waiting and process time · {items(stage.items)}
          </p>
          <p className="text-xs text-muted-foreground">
            median {formatDuration(stage.median_seconds)} per item
            {stage.small_sample && " · small sample"}
            {" · coverage "}<Coverage coverage={stage.coverage} />
            {shareNotes.map((note) => ` · ${note}`).join("")}
          </p>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" className="min-h-11" onClick={() => void copy()}>Copy evidence</Button>
        {copied && <span role="status" className="text-xs text-muted-foreground">Copied</span>}
        {!pinned && stage.stage === "required_check" && (
          <Link className={`${anchor} text-sm`} to={`/insights/retrospectives/${campaignId}/ci?check=${encodeURIComponent(stage.actor)}${repository ? `&repository=${encodeURIComponent(repository)}` : ""}`}>
            Open this check in CI
          </Link>
        )}
        {!pinned && <Link className={`${anchor} text-sm`} to={settings.to}>{settings.label}</Link>}
        {onAsk && (["leader", "supervisor"] as const).filter((role) => role === "leader" || supervisor).map((role) => (
          <Button key={role} variant="outline" size="sm" className={ASK_BUTTON} onClick={() => onAsk(role, body)}>
            Ask the {ASK_ROLE[role]} about this
          </Button>
        ))}
        {onAsk && verifiers.map((verifier) => (
          <Button key={verifier.memberId} variant="outline" size="sm" className={ASK_BUTTON}
            onClick={() => onAsk("verifier", body, verifier)}>
            Ask {verifier.label} about this
          </Button>
        ))}
      </div>
      {manual && (
        <textarea readOnly aria-label="Evidence to copy" value={clipboardBody} rows={9} onFocus={(event) => event.currentTarget.select()}
          className="w-full rounded border bg-background p-2 font-mono text-xs" />
      )}
    </article>
  );
}

export function Bottlenecks({ snapshot, campaignId, teamId, repository = null, onAsk, supervisor, verifiers = [], pinned = false }: {
  snapshot: CampaignSnapshot; campaignId: number; teamId: number | null; repository?: string | null; // the repository view that a CI link keeps
  onAsk?: BottleneckAsk; supervisor?: boolean; verifiers?: Verifier[]; pinned?: boolean;
}) {
  const section = snapshot.bottlenecks ?? null;
  const reviewText = snapshot.reviews ? reviewEvidence(snapshot.reviews) : undefined;
  const labels = snapshot.actor_labels;
  const window = section?.whole_campaign ?? null;
  // The stage that the Director saw last time, read once for this view. A change shows only on a complete read.
  const [previous] = useState(() => pinned ? null : lastSeen(campaignId));
  const top = window?.state === "ranked" ? window.stages[0] ?? null : null;
  const complete = window !== null && window.coverage === "full" && window.state !== "unknown";
  const topKey = top?.key ?? "";
  useEffect(() => {
    if (complete && !pinned) remember(campaignId, topKey);
  }, [complete, campaignId, pinned, topKey]);
  const changed = complete && previous !== null && top !== null && top.key !== previous;

  const largest = window?.largest_observed ?? null;
  return (
    <Section id="campaign-bottlenecks" title="Top bottlenecks">
      {section === null || window === null ? (
        <p className="text-sm"><Unknown reasons={["snapshot_without_bottlenecks"]} /></p>
      ) : (
        <>
          <p className="text-xs text-muted-foreground">
            {window.label}
            {window.coverage !== "full" && <> · <Coverage coverage={window.coverage} /></>}
            {window.unknown_reasons.length > 0 && ` · ${reasonsText(window.unknown_reasons)}`}
          </p>
          <p className="text-xs text-muted-foreground">
            Ranked by the time each one accounts for over the whole campaign so far. Counted only at {percent(section.minimum_share)} or
            more of waiting-and-process time ({denominator(window)}) and {section.minimum_items} or more items.
          </p>
          {window.state === "ranked" && top !== null ? (
            <>
              <div className="space-y-2">
                {window.stages.slice(0, SHOWN).map((stage, index) => (
                  <Card key={stage.key} rank={index + 1} stage={stage} window={window} minShare={section.minimum_share}
                    minItems={section.minimum_items} teamId={teamId} campaignId={campaignId} repository={repository} isNew={index === 0 && changed} onAsk={pinned ? undefined : onAsk}
                    supervisor={supervisor} verifiers={verifiers} pinned={pinned} labels={labels} reviewText={reviewText} />
                ))}
              </div>
              {window.stages.length > SHOWN && (
                <p className="text-xs text-muted-foreground wrap-anywhere">
                  Also above the thresholds:{" "}
                  {window.stages.slice(SHOWN).map((stage) => `${bottleneckStageLabel(stage, labels)} (${formatDuration(stage.credited_seconds)} · ${shareText(stage.share, section.minimum_share, true)} · ${items(stage.items)})`).join(" · ")}
                </p>
              )}
            </>
          ) : (
            <UnrankedBottleneck state={window.state} largest={largest} labels={labels} spaced>
              {largest && ` · ${formatDuration(largest.credited_seconds)} · ${shareText(largest.share, section.minimum_share, false)} of waiting and process time · ${items(largest.items)}${largest.small_sample ? " · small sample" : ""}`}
            </UnrankedBottleneck>
          )}
        </>
      )}
    </Section>
  );
}
