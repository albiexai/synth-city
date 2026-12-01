import { Link } from "react-router-dom";
import type { CampaignHealthResponse, HealthCost } from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import type { ReadState } from "../../reads";
import { RelativeTime } from "../RelativeTime";
import { anchor } from "../styles";
import { bottleneckStageLabel } from "../campaign/campaignFormat";
import { CostDetails, ItemTimeBands, UnrankedBottleneck } from "../campaign/CampaignMeasures";
import { reasonsText, Unknown } from "../campaign/campaignReasons";

/** Where "Live retrospective" goes: the live page of the campaign that this block reads (#1494). */
function campaignLiveLink(campaignId: number) {
  return `/insights/retrospectives/${campaignId}`;
}

function ItemTime({ data }: { data: CampaignHealthResponse }) {
  const item = data.item_time;
  if (!item) return <Unknown reasons={data.item_time_reason ? [data.item_time_reason] : []} />;
  const bands = item.bands.filter((row) => row.timed > 0 || row.items > 0);
  if (item.timed === 0 || bands.length === 0) {
    return <Unknown reasons={item.unknown_reasons.length ? item.unknown_reasons : ["no_timed_items"]} />;
  }
  return <ItemTimeBands item={item} headline="text-base" surface="card" />;
}

function Cost({ cost }: { cost: HealthCost }) {
  return <CostDetails cost={cost} headline="text-base" surface="card" unknown={<Unknown reasons={cost.reasons} />} />;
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
        <strong className="text-base wrap-anywhere">{bottleneckStageLabel(top, data.actor_labels)}</strong>
      ) : (
        <UnrankedBottleneck state={window.state} largest={shown} labels={data.actor_labels} />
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
