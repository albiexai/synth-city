import { Link } from "react-router-dom";
import type {
  CampaignHealthResponse,
  HealthBottleneckStage,
  HealthCost,
  HealthItemTimeBand,
} from "@/types/factory";
import { actorText, type ActorLabels } from "../../actorNames";
import { formatDuration } from "../../auditSummary";
import type { ReadState } from "../../reads";
import { RelativeTime } from "../RelativeTime";
import { anchor } from "../styles";

/** Where "Live retrospective" goes: the live page of the campaign that this block reads (#1494). */
function campaignLiveLink(campaignId: number) {
  return `/insights/retrospectives/${campaignId}`;
}

// What a reason code means to a person. Unknown is never shown as zero.
const REASONS: Record<string, string> = {
  cost_not_recorded: "the cost is not recorded yet",
  cost_section_invalid: "the recorded cost could not be read",
  no_snapshot: "no snapshot recorded",
  snapshot_without_item_time: "the snapshot has no item time",
  snapshot_without_bottlenecks: "the snapshot has no ranking",
  no_attempts_in_window: "no work in the window",
  actor_unavailable: "the actor is not known",
  harness_not_read: "its harness is not read yet",
  current_session_only: "current sessions only",
  agent_user_unavailable: "the agents' OS account is unavailable",
  unattributed_workspace_shared: "another team shares the workspace",
  before_recording: "ran before recording began",
};
const reasonText = (reason: string) => REASONS[reason] ?? reason.replaceAll("_", " ");
const reasonsText = (reasons: string[]) => (reasons.length ? reasons.map(reasonText).join(", ") : "not recorded");

function Unknown({ reasons }: { reasons: string[] }) {
  return (
    <span className="text-muted-foreground">
      <em>unknown</em> · {reasonsText(reasons)}
    </span>
  );
}

function band(row: HealthItemTimeBand) {
  const n = `n = ${row.timed}`;
  if (row.median_seconds === null || row.timed === 0) {
    return (
      <li key={row.band} className="wrap-anywhere">
        <span className="text-muted-foreground">
          {row.band} lines: <em>unknown</em> · {reasonsText(row.unknown_reasons)}
        </span>
      </li>
    );
  }
  return (
    <li key={row.band} className="wrap-anywhere">
      <strong className="text-base">{formatDuration(row.median_seconds)}</strong>{" "}
      <span className="text-xs text-muted-foreground">median</span>
      <span className="block text-xs text-muted-foreground">
        {row.band} lines · p85 {row.p85_seconds === null ? "unknown" : formatDuration(row.p85_seconds)} · {n}
        {row.small_sample && " · small sample"}
        {row.coverage !== "full" && ` · ${row.coverage}`}
      </span>
    </li>
  );
}

function ItemTime({ data }: { data: CampaignHealthResponse }) {
  const item = data.item_time;
  if (!item) return <Unknown reasons={data.item_time_reason ? [data.item_time_reason] : []} />;
  const bands = item.bands.filter((row) => row.timed > 0 || row.items > 0);
  if (item.timed === 0 || bands.length === 0) {
    return <Unknown reasons={item.unknown_reasons.length ? item.unknown_reasons : ["no_timed_items"]} />;
  }
  return (
    <>
      <ul className="space-y-1">{bands.map(band)}</ul>
      {item.coverage !== "full" && (
        <span className="block text-xs text-muted-foreground">
          {item.coverage}
          {item.unknown_reasons.length > 0 && ` · ${reasonsText(item.unknown_reasons)}`}
        </span>
      )}
    </>
  );
}

const money = (value: number) =>
  new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: value >= 100 ? 0 : 2,
  }).format(value);

/** What the cost covers, shown with the amount or without it: coverage is recorded even when the total is unknown. */
function CostCoverage({ cost }: { cost: HealthCost }) {
  const covers =
    cost.members_total !== null && cost.members_known !== null
      ? `covers ${cost.members_known} of ${cost.members_total} members`
      : null;
  const line = [covers, cost.prices_as_of && `prices as of ${cost.prices_as_of}`].filter(Boolean).join(" · ");
  const unattributed = cost.unattributed;
  return (
    <>
      {line && <span className="block text-xs text-muted-foreground">{line}</span>}
      {cost.value_usd !== null && cost.reasons.length > 0 && (
        <span className="block text-xs text-muted-foreground">{reasonsText(cost.reasons)}</span>
      )}
      {cost.unknown_members.map((member, index) => (
        <span key={`${member.member}-${index}`} className="block text-xs text-muted-foreground wrap-anywhere">
          {member.member} unknown: {reasonText(member.reason)}
        </span>
      ))}
      {unattributed && (
        <span className="block text-xs text-muted-foreground wrap-anywhere">
          Unattributed: {unattributed.value_usd === null ? "unknown cost" : `≈ ${money(unattributed.value_usd)}`}
          {unattributed.events !== null && ` · ${unattributed.events} usage records`}
          {unattributed.reasons.length > 0 && ` · ${reasonsText(unattributed.reasons)}`}
        </span>
      )}
    </>
  );
}

function Cost({ cost }: { cost: HealthCost }) {
  if (cost.value_usd === null) {
    return (
      <>
        <Unknown reasons={cost.reasons} />
        <CostCoverage cost={cost} />
      </>
    );
  }
  return (
    <>
      <strong className="text-base">≈ {money(cost.value_usd)}</strong>{" "}
      {cost.coverage !== "full" && (
        <span className="rounded border px-1.5 text-xs font-medium">{cost.coverage}</span>
      )}
      <CostCoverage cost={cost} />
    </>
  );
}

/** "Waiting for the leader" or "Required check: e2e": the stage with the actor that had to act. */
function stageLabel(stage: HealthBottleneckStage, labels?: ActorLabels) {
  const actor = actorText(stage.actor, labels);
  if (stage.group === "waiting") return `Waiting for ${actor}`;
  const name = stage.stage.replaceAll("_", " ");
  return `${name.charAt(0).toUpperCase()}${name.slice(1)}: ${actor}`;
}

function Bottleneck({ data }: { data: CampaignHealthResponse }) {
  const window = data.bottleneck;
  if (!window) return <Unknown reasons={data.bottleneck_reason ? [data.bottleneck_reason] : []} />;
  const top = window.state === "ranked" ? window.stages[0] : null;
  const shown = top ?? window.largest_observed;
  if (window.state === "unknown" && !shown) return <Unknown reasons={window.unknown_reasons} />;
  return (
    <>
      {top ? (
        <strong className="text-base wrap-anywhere">{stageLabel(top, data.actor_labels)}</strong>
      ) : window.state === "unknown" ? (
        // An unknown ranking is not a negative result: it never says that no stage qualified (V1 review 489).
        <span className="wrap-anywhere">
          <strong className="text-base">Ranking unknown</strong>
          {shown && <span className="block text-xs text-muted-foreground">Largest observed so far: {stageLabel(shown, data.actor_labels)}</span>}
        </span>
      ) : (
        <span className="wrap-anywhere">
          <strong className="text-base">None above the thresholds</strong>
          {shown && <span className="block text-xs text-muted-foreground">Largest: {stageLabel(shown, data.actor_labels)}</span>}
        </span>
      )}
      {shown && (
        <span className="block text-xs text-muted-foreground">
          {formatDuration(shown.credited_seconds)} · {Math.round(shown.share * 100)}% of waiting and process time ·{" "}
          {shown.items} {shown.items === 1 ? "item" : "items"}
          {shown.small_sample && " · small sample"}
        </span>
      )}
      <span className="block text-xs text-muted-foreground">
        {window.label}
        {window.coverage !== "full" && ` · ${window.coverage}`}
        {window.unknown_reasons.length > 0 && ` · ${reasonsText(window.unknown_reasons)}`}
      </span>
    </>
  );
}

/** #1256: the campaign health block of the Overview Progress card. It only reads and links. It never applies anything. */
export function CampaignHealth({
  campaignId,
  state,
}: {
  teamId: number; // the card passes it; the link follows the campaign, not the team
  campaignId: number;
  state: ReadState<CampaignHealthResponse>;
}) {
  const data = state.data;
  return (
    <div className="space-y-2 border-t border-dashed pt-3 text-sm" role="group" aria-label="Campaign health" data-campaign-id={campaignId}>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h5 className="font-semibold">Campaign health</h5>
        <Link className={anchor} to={campaignLiveLink(campaignId)}>
          Live retrospective ›
        </Link>
      </div>
      {!data && !state.error && <p className="text-muted-foreground">Reading the campaign&apos;s health…</p>}
      {!data && state.error && (
        <p role="note" className="text-muted-foreground">
          The campaign&apos;s health could not be read. <em>unknown</em>, not zero.
        </p>
      )}
      {data && (
        <dl className="grid gap-3 sm:grid-cols-3">
          <div className="space-y-1">
            <dt className="text-muted-foreground">Item time, dispatch to merge</dt>
            <dd>
              <ItemTime data={data} />
            </dd>
          </div>
          <div className="space-y-1">
            <dt className="text-muted-foreground">Cost so far (API-equivalent)</dt>
            <dd>
              <Cost cost={data.cost} />
            </dd>
          </div>
          <div className="space-y-1">
            <dt className="text-muted-foreground">Top bottleneck, last 4 hours</dt>
            <dd>
              <Bottleneck data={data} />
            </dd>
          </div>
        </dl>
      )}
      {data?.as_of && (
        <p className="text-xs text-muted-foreground">
          {data.source === "frozen" ? "Frozen version" : "Calculated"} up to <RelativeTime value={data.as_of} />
          {state.error && " · the last read failed, so this may be old"}
        </p>
      )}
    </div>
  );
}
