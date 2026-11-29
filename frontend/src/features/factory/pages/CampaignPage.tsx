import { Link, useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { formatServerTime } from "@/lib/serverTime";
import type { CampaignPageResponse } from "@/types/factory";
import { Bottlenecks } from "../components/campaign/Bottlenecks";
import { CampaignCI } from "../components/campaign/CampaignCI";
import { CampaignFlow } from "../components/campaign/CampaignFlow";
import { CampaignFriction } from "../components/campaign/CampaignFriction";
import { CampaignLessons } from "../components/campaign/CampaignLessons";
import { CampaignRecompute } from "../components/campaign/CampaignRecompute";
import { CampaignSize } from "../components/campaign/CampaignSize";
import { CampaignTiles } from "../components/campaign/CampaignTiles";
import { CampaignTimeWent } from "../components/campaign/CampaignTimeWent";
import { ReadStatus } from "../components/ReadStatus";
import { RelativeTime } from "../components/RelativeTime";
import { anchor } from "../components/styles";
import { useObservation, type ReadState } from "../reads";

// Campaign snapshots use the same sections for live and frozen campaigns.

const STATUS = { active: "Live", finishing: "Finishing", finished: "Finished" } as const;
const BAD = "This campaign does not exist.";
// Why a campaign has no snapshot. An unknown code reads as its own words, never as a blank.
const NO_SNAPSHOT: Record<string, string> = {
  no_snapshot: "no snapshot recorded",
  snapshot_invalid: "the stored snapshot cannot be read",
};

function Header({ data, onRefresh }: { data: CampaignPageResponse; onRefresh: () => void }) {
  const { campaign, snapshot } = data;
  return (
    <header className="space-y-2">
      <nav aria-label="Breadcrumb" className="min-w-0 text-sm text-muted-foreground wrap-anywhere">
        <Link className={anchor} to="/insights/retrospectives">Retrospectives</Link> › {campaign.selector}
      </nav>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h3 className="flex flex-wrap items-center gap-2 text-xl font-semibold wrap-anywhere">
            {campaign.selector}
            <span className="rounded border px-2 text-xs font-medium">{STATUS[campaign.status]}</span>
          </h3>
          <p className="text-sm text-muted-foreground">
            {campaign.team ? `Team ${campaign.team.name} · ` : ""}started {formatServerTime(campaign.started_at, { dateStyle: "medium" })}
            {campaign.finished_at && ` · finished ${formatServerTime(campaign.finished_at, { dateStyle: "medium" })}`}
          </p>
          {snapshot && (
            <p className="text-sm text-muted-foreground">
              {data.source === "frozen" && data.frozen_at
                ? <>Frozen {formatServerTime(data.frozen_at, { dateStyle: "medium" })} · counts as of {formatServerTime(snapshot.as_of)}</>
                : <>Snapshot <RelativeTime value={snapshot.as_of} /></>}
            </p>
          )}
          {data.source === "frozen" && snapshot && (
            <p className="text-sm text-muted-foreground wrap-anywhere">
              Snapshot version {data.snapshot_version ?? "unknown"} · Calculation version {snapshot.calculation_version ?? "unknown"}
            </p>
          )}
        </div>
        <div className="flex min-w-0 flex-wrap items-start gap-2">
          <Button variant="outline" size="sm" className="min-h-11" onClick={onRefresh}>Refresh</Button>
          {data.source === "frozen" && campaign.status === "finished" && snapshot && (
            <CampaignRecompute key={campaign.id} campaignId={campaign.id} />
          )}
        </div>
      </div>
    </header>
  );
}

const MEASURES: Record<string, string> = {
  check_runs: "check runs",
  merge_path: "merge path",
  rate_limit_windows: "rate limits",
  pull_request_facts: "pull request facts",
  decision_waits: "waits on decisions",
};
const WHY: Record<string, string> = {
  before_recording: "ran before recording began",
  recording_not_installed: "recording is not installed",
};

/** One note, naming only the measures that were not recorded for all of this campaign, with their reasons. */
function Recording({ data }: { data: CampaignPageResponse }) {
  const gaps = data.snapshot?.recorded_coverage.filter((entry) => !entry.covered) ?? [];
  if (gaps.length === 0) return null;
  // The pull request facts and the decision waits start with the upgrade to 4.4. When they began after the campaign,
  // it ran before 4.4. One recorder that began late (rate limits, say) does not date the whole campaign.
  const before = gaps.some((entry) => (entry.measure === "pull_request_facts" || entry.measure === "decision_waits")
    && entry.reason === "before_recording");
  const named = gaps.map((entry) => {
    const why = entry.reason ? WHY[entry.reason] ?? entry.reason.replaceAll("_", " ") : null;
    return `${MEASURES[entry.measure] ?? entry.measure.replaceAll("_", " ")}${why ? ` (${why})` : ""}`;
  });
  return (
    <p role="note" className="rounded border p-3 text-sm wrap-anywhere">
      <strong>{before ? "Recorded before 4.4." : "Recording is incomplete."}</strong>{" "}
      Not recorded for all of this campaign: {named.join(", ")}. The tiles that need them show unknown.
      Counts and item time are shown.
    </p>
  );
}

export function CampaignView({ state, onRefresh }: { state: ReadState<CampaignPageResponse>; onRefresh: () => void }) {
  const data = state.data;
  if (!data) {
    return state.refreshing && !state.error
      ? <p role="status" className="rounded border p-3 text-sm">Reading the campaign snapshot…</p>
      : <ReadStatus state={state} missing="campaign" back={{ to: "/insights/retrospectives", label: "Back to Retrospectives" }} />;
  }
  return (
    <div className="space-y-4">
      <Header data={data} onRefresh={onRefresh} />
      {state.error && (
        <p role="status" className="flex flex-wrap items-center justify-between gap-2 rounded border border-amber-500/60 p-3 text-sm">
          <span><strong>Showing the snapshot of {data.snapshot ? formatServerTime(data.snapshot.as_of, { timeStyle: "short" }) : "an earlier read"}.</strong> The latest read failed.</span>
          <Button variant="outline" size="sm" onClick={onRefresh}>Retry</Button>
        </p>
      )}
      {data.snapshot === null ? (
        <p className="rounded border p-3 text-sm">
          No snapshot is available for this campaign: {NO_SNAPSHOT[data.reason ?? "no_snapshot"] ?? (data.reason ?? "no snapshot recorded").replaceAll("_", " ")}.
        </p>
      ) : (
        <>
          <Recording data={data} />
          <CampaignTiles snapshot={data.snapshot} />
          <CampaignTimeWent time={data.snapshot.time_went} />
          {data.source === "frozen"
            ? <CampaignLessons lessons={data.snapshot.lessons} />
            : <Bottlenecks snapshot={data.snapshot} campaignId={data.campaign.id} teamId={data.campaign.team?.id ?? null} />}
          <CampaignFlow snapshot={data.snapshot} teamId={data.campaign.team?.id} />
          <CampaignCI ci={data.snapshot.ci} />
          <CampaignFriction friction={data.snapshot.friction} />
          <CampaignSize size={data.snapshot.size} />
        </>
      )}
    </div>
  );
}

export function CampaignPage() {
  const { campaignId } = useParams();
  // A campaign id is a positive whole number. Anything else cannot exist, so it sends no request.
  const valid = /^[1-9]\d{0,18}$/.test(campaignId ?? "");
  const { refresh, ...state } = useObservation<CampaignPageResponse>(valid ? `factory/campaigns/${campaignId}/snapshot` : null);
  if (!valid) return <p role="alert" className="rounded border border-destructive p-3 text-sm">{BAD}</p>;
  return <CampaignView state={state} onRefresh={() => void refresh()} />;
}
