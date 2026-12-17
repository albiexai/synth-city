import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { ApiHttpError, apiClient } from "@/lib/api";
import { formatServerTime } from "@/lib/serverTime";
import type { AgentTeamSummary } from "@/types/agentTeams";
import type { CampaignAsk, CampaignPaceRead, CampaignPageResponse, CampaignSnapshot, RepositoryDetailResponse } from "@/types/factory";
import { AgentViews } from "../components/campaign/AgentViews";
import { AskDialog, FROZEN_ASK, type AskRole } from "../components/campaign/AskDialog";
import { LessonDialog } from "../components/campaign/LessonDialog";
import { Bottlenecks } from "../components/campaign/Bottlenecks";
import { CampaignCI, CampaignCIDetail } from "../components/campaign/CampaignCI";
import { CampaignFlow } from "../components/campaign/CampaignFlow";
import { CampaignFriction } from "../components/campaign/CampaignFriction";
import { CampaignLessons } from "../components/campaign/CampaignLessons";
import { CampaignPaceSummary } from "../components/campaign/CampaignPaceSummary";
import { CampaignDesignReviews } from "../components/campaign/CampaignDesignReviews";
import { CampaignFinish, FinishPrompt } from "../components/campaign/CampaignFinish";
import { FinishingStatus, FreezeNow } from "../components/campaign/CampaignFinishing";
import { CampaignAdjustSelector } from "../components/campaign/CampaignAdjustSelector";
import { CampaignAdjustStart } from "../components/campaign/CampaignAdjustStart";
import { CampaignRecompute } from "../components/campaign/CampaignRecompute";
import { CampaignRepositories } from "../components/campaign/CampaignRepositories";
import { CampaignReviews } from "../components/campaign/CampaignReviews";
import { CampaignSize } from "../components/campaign/CampaignSize";
import { CampaignTabs, CoverageLine, tabFromValue, type CampaignTab } from "../components/campaign/CampaignTabs";
import { CampaignTiles } from "../components/campaign/CampaignTiles";
import { RepositoryNote, RepositoryPicker } from "../components/campaign/RepositoryPicker";
import { CampaignTimeWent } from "../components/campaign/CampaignTimeWent";
import { ReadStatus } from "../components/ReadStatus";
import { RelativeTime } from "../components/RelativeTime";
import { anchor } from "../components/styles";
import { CAMPAIGN_STATUS, formatCampaignTime, joinWithAnd } from "../components/campaign/campaignFormat";
import { reasonText } from "../components/campaign/campaignReasons";
import { useObservation, type ReadState } from "../reads";
import { useDirectorCredential } from "@/features/auth/usePermissions";
import { ReadOnlyNotice } from "@/features/agent-teams/ReadOnlyNotice";
import { useTeamAction } from "@/features/agent-teams/teamActionPermissions";
import { readVerifiers, useVerifiers, type Verifier } from "../useVerifiers";

// Campaign snapshots use the same sections for live and frozen campaigns.

const BAD = "This campaign does not exist.";
// #1571 part 3: while the page asks to finish, the Finish control is in that prompt, not in the header.
const promptsFinish = (data: CampaignPageResponse) =>
  data.ready_to_finish && data.campaign.status === "active" && data.scope?.kind !== "repository";

function Header({ data, onRefresh, picker, finish }: { data: CampaignPageResponse; onRefresh: () => void; picker?: ReactNode; finish: boolean }) {
  const { campaign, snapshot } = data;
  const access = useTeamAction("team_director", campaign.team?.id);
  const frozenSnapshot = data.source === "frozen" && data.scope?.kind !== "repository" ? snapshot : null;
  // #1502: Finish addresses the whole campaign, so it follows the view on screen: never while a repository is chosen,
  // resolving or failing, even though the header then describes the campaign-wide read.
  const finishable = finish && campaign.status === "active" && data.scope?.kind !== "repository" && !promptsFinish(data);
  const freezable = finish && campaign.status === "finishing" && data.scope?.kind !== "repository";  // #1541
  return (
    <header className="space-y-2">
      <nav aria-label="Breadcrumb" className="min-w-0 text-sm text-muted-foreground wrap-anywhere">
        <Link className={anchor} to="/insights/retrospectives">Retrospectives</Link> › {campaign.selector}
      </nav>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h3 className="flex flex-wrap items-center gap-2 text-xl font-semibold wrap-anywhere">
            {campaign.selector}
            <span className="rounded border px-2 text-xs font-medium">{CAMPAIGN_STATUS[campaign.status]}</span>
          </h3>
          <p className="text-sm text-muted-foreground">
            {campaign.team ? `Team ${campaign.team.name} · ` : ""}started {formatServerTime(campaign.started_at, { dateStyle: "medium" })}
            {campaign.finished_at && ` · finished ${formatServerTime(campaign.finished_at, { dateStyle: "medium" })}`}
          </p>
          {snapshot && (
            <p className="text-sm text-muted-foreground">
              {data.source === "frozen" && data.frozen_at
                ? <>Frozen {formatServerTime(data.frozen_at, { dateStyle: "medium" })} · counts as of {formatCampaignTime(snapshot.as_of)}</>
                : <>Snapshot <RelativeTime value={snapshot.as_of} /></>}
            </p>
          )}
          {frozenSnapshot && (
            <p className="text-sm text-muted-foreground wrap-anywhere">
              Snapshot version {data.snapshot_version ?? "unknown"} · Calculation version {frozenSnapshot.calculation_version ?? "unknown"}
            </p>
          )}
        </div>
        <div className="flex w-full min-w-0 flex-wrap items-end gap-2 sm:w-auto">
          {picker}
          <Button variant="outline" size="sm" className="min-h-11" onClick={onRefresh}>Refresh</Button>
          {frozenSnapshot && campaign.status === "finished" && (
            <CampaignRecompute key={campaign.id} campaignId={campaign.id} action={access} />
          )}
          {campaign.status === "active" && campaign.team && (
            <>
              <CampaignAdjustStart key={`adjust-${campaign.id}`} teamId={campaign.team.id} startedAt={campaign.started_at} onChanged={onRefresh} action={access} />
              <CampaignAdjustSelector key={`selector-${campaign.id}`} campaignId={campaign.id} selector={campaign.selector} onChanged={onRefresh} action={access} />
            </>
          )}
          {finishable && <CampaignFinish key={campaign.id} campaignId={campaign.id} onRefresh={onRefresh} action={access} />}
          {freezable && <FreezeNow key={campaign.id} campaignId={campaign.id} onRefresh={onRefresh} views={data.finishing?.views ?? null} action={access} />}
        </div>
      </div>
      {(frozenSnapshot || finishable || freezable || (campaign.status === "active" && campaign.team)) && (
        <ReadOnlyNotice id={access.id} reason={access.reason} addSelfPresetId={access.addSelfPresetId} />
      )}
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
const measureName = (measure: string) => MEASURES[measure] ?? measure.replaceAll("_", " ");

/** "Merge path is not recorded (recording is not installed)"; with different reasons, each one after its measure. */
function notRecorded(missing: { name: string; why: string | null }[]) {
  const verb = missing.length === 1 ? "is" : "are";
  const whys = [...new Set(missing.map((entry) => entry.why))];
  if (whys.length === 1) return `${joinWithAnd(missing.map((entry) => entry.name))} ${verb} not recorded${whys[0] ? ` (${whys[0]})` : ""}`;
  return `${joinWithAnd(missing.map(({ name, why }) => (why ? `${name} (${why})` : name)))} ${verb} not recorded`;
}

/** #1565 item 15: one plain sentence that says, for the measures not recorded for all of this campaign, when their
 * recording began (grouped by that time) or why they are not recorded, and what that does to the figures. */
function recordingNote(snapshot: CampaignSnapshot): string | null {
  const gaps = snapshot.recorded_coverage.filter((entry) => !entry.covered);
  if (gaps.length === 0) return null;
  const began = new Map<string, string[]>();
  const missing: { name: string; why: string | null }[] = [];
  for (const entry of gaps) {
    // V2 review (PR #1566): a recorder that began after this snapshot's cutoff recorded nothing of it
    if (entry.started_at && new Date(entry.started_at) > new Date(snapshot.as_of)) {
      missing.push({ name: measureName(entry.measure), why: "its recording began after this snapshot" });
    } else if (entry.started_at) {
      const at = formatCampaignTime(entry.started_at);
      began.set(at, [...(began.get(at) ?? []), measureName(entry.measure)]);
    } else {
      const why = entry.reason ? reasonText(entry.reason) : null;
      missing.push({ name: measureName(entry.measure), why });
    }
  }
  const parts = [
    began.size > 0 && `Recording began during this campaign: ${[...began].map(([at, names]) => `${joinWithAnd(names)} on ${at}`).join(", and ")}`,
    missing.length > 0 && notRecorded(missing),
  ].filter(Boolean).join("; ");
  const effect = began.size === 0 ? "show unknown" : missing.length === 0 ? "cover only the time since"
    : "cover only the time since or show unknown";
  const sentence = `${parts}, so the figures that use them ${effect}.`;
  return `${sentence.charAt(0).toUpperCase()}${sentence.slice(1)}`;
}

/** One tab's sections. The other tabs stay mounted and hidden, so a disclosure, a selection or an open dialog keeps its
 * state when you change tab. A pinned snapshot has the same tabs (#1992). */
const Panel = ({ name, show, children }: { name: CampaignTab; show: CampaignTab; children: ReactNode }) => (
  <div className={show === name ? "flex min-w-0 flex-col gap-6" : "hidden"} data-tab={name}>{children}</div>
);

function SnapshotSections({ snapshot, diagnosis, lessons, repositoryView = false, teamId, version, ciPage, tab, asks, atTop, pace }: {
  snapshot: CampaignSnapshot; diagnosis: ReactNode; lessons?: ReactNode; repositoryView?: boolean; teamId?: number;
  version?: number | null; // the snapshot version: 1 is the freeze, a later one a Director's recomputation (#1889)
  ciPage?: string; // where the per-check CI detail is (#1571 part 4); none for a pinned snapshot
  tab: CampaignTab; asks?: ReactNode;
  atTop?: ReactNode; // the Finish prompt and the finishing status: the first section of Overview (#1571 section table)
  pace?: ReactNode;
}) {
  const { hash } = useLocation();
  useEffect(() => {
    if (!hash) return;
    const frame = requestAnimationFrame(() => document.getElementById(hash.slice(1))?.scrollIntoView());
    return () => cancelAnimationFrame(frame);
  }, [hash, tab]);
  return (
    // A flex column with a gap: a hidden panel leaves no space behind it.
    <div className="flex min-w-0 flex-col gap-7">
      <Panel name="overview" show={tab}>
        {atTop}
        <CoverageLine snapshot={snapshot} note={recordingNote(snapshot)} />
        {pace}
        <CampaignTiles snapshot={snapshot} teamWide={repositoryView} hideTitle />
        <CampaignSize size={snapshot.size} atLimitSeconds={snapshot.flow?.queued?.split?.at_limit_seconds} />
      </Panel>
      <Panel name="analysis" show={tab}>
        {diagnosis}
        {snapshot.reviews && <div id="review-rounds" className="min-w-0"><CampaignReviews reviews={snapshot.reviews} /></div>}
        <div id="where-the-time-went" className="min-w-0">
          <CampaignTimeWent time={snapshot.time_went} labels={snapshot.actor_labels} />
        </div>
        <CampaignFlow snapshot={snapshot} teamId={teamId} />
        {!repositoryView && <CampaignRepositories rows={snapshot.repositories} labels={snapshot.actor_labels} />}
      </Panel>
      {/* #1992: what the checks and reviews recorded. */}
      <Panel name="quality" show={tab}>
        <CampaignCI ci={snapshot.ci} detail={ciPage} />
        {/* A pinned snapshot has no page of its own: its recorded detail follows the summary, from the pinned snapshot. */}
        {!ciPage && snapshot.ci && <CampaignCIDetail ci={snapshot.ci} inline team={teamId ?? null} version={version ?? null} reviews={snapshot.reviews ?? null} />}
        <CampaignFriction friction={snapshot.friction} />
        {!repositoryView && <CampaignDesignReviews reviews={snapshot.design_reviews} notes={snapshot.design_review_notes} />}
      </Panel>
      {/* #1992: what the team and the Director concluded (the one list of the agents' views), then what changed. */}
      <Panel name="lessons" show={tab}>
        {asks}
        {lessons}
      </Panel>
    </div>
  );
}

/** What the page adds around one read: the picker, the notes, the repository that it is recalculating for, and the
 * header's own read (the campaign-wide one, which the picker's options also come from). */
type Around = {
  picker?: ReactNode; notes?: string[]; repository?: string | null; header?: CampaignPageResponse | null;
  waiting?: string | null; // a read is pending: no figure of another view is shown meanwhile
  failed?: string | null; // the read of this repository failed: a retryable state within the chosen scope
  asks?: { state: ReadState<unknown>; onRetry: () => void }; // #1475: the agents' views
  pace?: ReactNode;
  // #1535: Ask, only with a Director key, on a live or finishing campaign. ``supervisor``: the team has a binding.
  ask?: { open: (role: AskRole, evidence?: string, verifier?: Verifier) => void; supervisor: boolean; verifiers: Verifier[] };
  lesson?: (ask: CampaignAsk) => void; // #1537: Record a lesson, under the same gate as Ask
};

export function CampaignView({ state, onRefresh, around = {} }: { state: ReadState<CampaignPageResponse>; onRefresh: () => void; around?: Around }) {
  const data = state.data;
  const askAccess = useTeamAction("team_director", data?.campaign.team?.id);
  const [tabParams] = useSearchParams();
  const tab = tabFromValue(tabParams.get("tab"));
  // The header describes the response that supplied the figures on screen, so its snapshot time is theirs. Only while no
  // such response exists does it use the campaign-wide read, and then without a snapshot time.
  const head = data ?? around.header;
  if (!head) {
    return state.refreshing && !state.error
      ? <p role="status" className="rounded border p-3 text-sm">Reading the campaign snapshot…</p>
      : <ReadStatus state={state} missing="campaign" back={{ to: "/insights/retrospectives", label: "Back to Retrospectives" }} />;
  }
  const notes = (around.notes ?? []).map((note) => <p key={note} role="note" className="rounded border p-3 text-sm wrap-anywhere">{note}</p>);
  if (around.waiting || around.failed) {
    return (
      <div className="space-y-4">
        <Header data={{ ...head, snapshot: null }} onRefresh={onRefresh} picker={around.picker} finish={false} />
        {notes}
        {around.failed ? (
          <p role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded border border-amber-500/60 p-3 text-sm">
            <span className="min-w-0 wrap-anywhere">
              The snapshot of {around.failed} could not be read{state.error ? `: ${state.error.message}` : ""}.{state.retrying ? " The page tries again." : ""}
            </span>
            <Button variant="outline" size="sm" onClick={onRefresh}>Retry</Button>
          </p>
        ) : <p role="status" className="rounded border p-3 text-sm wrap-anywhere">{around.waiting}</p>}
      </div>
    );
  }
  if (!data) return <p role="status" className="rounded border p-3 text-sm">Reading the campaign snapshot…</p>;
  // The frozen lessons are campaign-wide: a frozen whole-campaign page shows them, a repository view does not.
  const frozenLessons = data.source === "frozen" && data.scope?.kind !== "repository";
  // The Finish prompt and the finishing status, under the same campaign, repository and Director guards as before.
  const finishing = (
    <>
      {promptsFinish(data) && (
        <FinishPrompt><CampaignFinish key={data.campaign.id} campaignId={data.campaign.id} teamId={data.campaign.team?.id} onRefresh={onRefresh} /></FinishPrompt>
      )}
      {data.finishing && data.campaign.status === "finishing" && data.scope?.kind !== "repository" && <FinishingStatus finishing={data.finishing} />}
    </>
  );
  return (
    <div className="space-y-7">
      <Header data={head} onRefresh={onRefresh} picker={around.picker} finish />
      {around.repository && <RepositoryNote repository={around.repository} />}
      {/* With tabs, the prompt and the status are the first section of Overview (#1571); without a snapshot they stay here. */}
      {data.snapshot === null && finishing}
      {notes}
      {state.error && (
        <p role="status" className="flex flex-wrap items-center justify-between gap-2 rounded border border-amber-500/60 p-3 text-sm">
          <span><strong>Showing the snapshot of {data.snapshot ? formatCampaignTime(data.snapshot.as_of) : "an earlier read"}.</strong> The latest read failed.</span>
          <Button variant="outline" size="sm" onClick={onRefresh}>Retry</Button>
        </p>
      )}
      {data.source === "building" ? (
        <p role="status" className="rounded border p-3 text-sm">Building the campaign snapshot…</p>
      ) : data.snapshot === null ? (
        <p className="rounded border p-3 text-sm">
          {data.reason === "repository_view_not_stored"
            ? "The repository view is not stored for a finished campaign. Choose All repositories to read the campaign's frozen snapshot."
            : <>No snapshot is available for this campaign: {reasonText(data.reason ?? "no_snapshot")}.</>}
        </p>
      ) : (
        <>
          <CampaignTabs tab={tab} snapshot={data.snapshot} showsDiagnosis={data.source !== "frozen"}
            asks={Array.isArray(around.asks?.state.data) ? (around.asks.state.data as CampaignAsk[]) : undefined} />
          <SnapshotSections tab={tab} atTop={finishing} pace={around.pace} snapshot={data.snapshot} repositoryView={data.scope?.kind === "repository"} teamId={data.campaign.team?.id} version={data.snapshot_version}
            asks={around.asks && <AgentViews {...around.asks} access={askAccess} wholeCampaign={data.scope?.kind === "repository"} onAsk={around.ask && ((role, verifier) => around.ask?.open(role, undefined, verifier))} onLesson={around.lesson} supervisor={around.ask?.supervisor}
            verifiers={around.ask?.verifiers} frozen={frozenLessons ? data.snapshot.lessons?.views ?? [] : []} finished={data.source === "frozen"} />}
            ciPage={`/insights/retrospectives/${data.campaign.id}/ci${data.scope?.kind === "repository" && data.scope.repository ? `?repository=${encodeURIComponent(data.scope.repository)}` : ""}`}
            lessons={frozenLessons && <CampaignLessons lessons={data.snapshot.lessons} listed={Boolean(around.asks)} />}
            diagnosis={data.source === "frozen" ? null
              : <Bottlenecks snapshot={data.snapshot} campaignId={data.campaign.id} teamId={data.campaign.team?.id ?? null}
                  repository={data.scope?.kind === "repository" ? data.scope.repository : null}
                  onAsk={askAccess.allowed ? around.ask?.open : undefined} supervisor={around.ask?.supervisor} verifiers={around.ask?.verifiers} />} />
        </>
      )}
    </div>
  );
}

type PinnedSnapshot = {
  snapshot_version_id: number;
  snapshot_version: number;
  calculation_version: string;
  cutoff: string;
  snapshot: CampaignSnapshot;
};
const PIN_ERRORS = {
  unknown: "This snapshot pin is unknown.",
  unavailable: "This pinned snapshot can no longer be reproduced.",
  failed: "The pinned snapshot could not be read.",
};
const positiveId = /^[1-9]\d{0,18}$/;

function PinnedCampaignPage({ campaignId, version }: { campaignId: string; version: string | null }) {
  // #1992: a pinned snapshot has the same tabs. A tab link keeps ?version, so the pin stays while you switch.
  const [tabParams] = useSearchParams();
  const tab = tabFromValue(tabParams.get("tab"));
  const [read, setRead] = useState<PinnedSnapshot | keyof typeof PIN_ERRORS | null>(null);
  const [attempt, setAttempt] = useState(0);
  const valid = positiveId.test(campaignId) && version !== null;
  useEffect(() => {
    if (!valid) return;
    const controller = new AbortController();
    void apiClient<PinnedSnapshot>(`factory/campaigns/${campaignId}/snapshot/versions/${version}`, { signal: controller.signal })
      .then((data) => {
        if (controller.signal.aborted) return;
        const matches = data?.snapshot?.campaign_id === Number(campaignId) && data.snapshot_version_id === Number(version);
        setRead(matches ? data : "unavailable");
      }).catch((error: unknown) => {
        if (controller.signal.aborted) return;
        if (error instanceof ApiHttpError) {
          if (error.status === 404 || error.status === 422) return setRead("unknown");
          if (error.code === "campaign_ask_snapshot_unavailable") return setRead("unavailable");
        }
        setRead("failed");
      });
    return () => controller.abort();
  }, [attempt, campaignId, valid, version]);

  const current = valid ? read : "unknown";
  const pace = useObservation<CampaignPaceRead>(current && typeof current !== "string"
    ? `agent-teams/campaigns/${campaignId}/pace-summary?version_id=${current.snapshot_version_id}` : null);
  return (
    <section aria-labelledby="pinned-snapshot" className="min-w-0 space-y-4">
      <header className="space-y-2">
        <Link className={`${anchor} text-sm`} to={`/insights/retrospectives/${campaignId}`}>Back to campaign</Link>
        <h3 id="pinned-snapshot" className="text-xl font-semibold">Pinned campaign snapshot</h3>
        {current && typeof current !== "string" && (
          <p className="text-sm text-muted-foreground wrap-anywhere">
            Snapshot version {current.snapshot_version} · Calculation version {current.calculation_version} · Counts as of{" "}
            <time dateTime={current.cutoff}>{formatCampaignTime(current.cutoff)}</time>
          </p>
        )}
      </header>
      {current === null ? <p role="status" className="text-sm">Reading the pinned snapshot…</p>
        : typeof current === "string" ? (
          <div className="space-y-2">
            <p role="alert" className="rounded border border-destructive p-3 text-sm">{PIN_ERRORS[current]}</p>
            {current === "failed" && <Button variant="outline" size="sm" onClick={() => {
              setRead(null);
              setAttempt((value) => value + 1);
            }}>Retry</Button>}
          </div>
        ) : (
          <>
            <CampaignTabs tab={tab} snapshot={current.snapshot} />
            <SnapshotSections tab={tab} snapshot={current.snapshot} version={current.snapshot_version}
              pace={<CampaignPaceSummary campaignId={current.snapshot.campaign_id} data={pace.data} failed={Boolean(pace.error)}
                pinnedVersion={current.snapshot_version_id} onRefresh={() => void pace.refresh()} />}
              diagnosis={<Bottlenecks snapshot={current.snapshot} campaignId={current.snapshot.campaign_id} teamId={null} pinned />}
              lessons={current.snapshot.lessons && <CampaignLessons lessons={current.snapshot.lessons} />} />
          </>
        )}
    </section>
  );
}

// The route's own owner/name rule (backend campaign_page_service.REPOSITORY_PATTERN): only a value that fits it is sent.
const usableRepository = (name: string) => name.length <= 200 && /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(name);

const UNKNOWN_SUPERVISOR = "The Supervisor binding is not confirmed now. Ask is not available.";
const UNKNOWN_VERIFIER = "This verifier is not confirmed now. Ask is not available.";
const teamSummaryPath = (teamId: number) => `agent-teams/presets/${teamId}/summary`;
type AskDraft = { id: number; campaignId: number; role: AskRole; evidence?: string; verifier?: Verifier };

function hasSupervisor(summary: AgentTeamSummary | null, teamId: number) {
  return summary?.preset_id === teamId && (summary.supervisor_observation?.actor_id ?? null) !== null;
}

async function confirmAskAfterKey({ campaignId, role, verifier }: AskDraft, teamId: number | null) {
  const read = await apiClient<CampaignPageResponse>(`factory/campaigns/${campaignId}/snapshot`, { cache: "no-store" }).catch(() => null);
  if (read?.campaign?.id !== campaignId) return "The campaign could not be confirmed. Ask is not available.";
  if (read.campaign.status === "finished") return FROZEN_ASK;
  if (!read.snapshot || (read.campaign.status !== "active" && read.campaign.status !== "finishing")) {
    return "The campaign could not be confirmed. Ask is not available.";
  }
  if (role === "leader") return null;
  const reason = role === "supervisor" ? UNKNOWN_SUPERVISOR : UNKNOWN_VERIFIER;
  if (teamId === null || read.campaign.team?.id !== teamId) return reason;
  const eligible = role === "supervisor"
    ? await apiClient<AgentTeamSummary>(teamSummaryPath(teamId), { cache: "no-store" })
      .then((summary) => hasSupervisor(summary, teamId)).catch(() => false)
    : await readVerifiers(teamId).then((list) => list.some((v) => v.memberId === verifier?.memberId)).catch(() => false);
  return eligible ? null : reason;
}

export function CampaignPage() {
  const { campaignId = "" } = useParams();
  const [params] = useSearchParams();
  const versions = params.getAll("version");
  if (versions.length === 0) return <LiveCampaignPage />;
  const version = versions.length === 1 && positiveId.test(versions[0]) ? versions[0] : null;
  return <PinnedCampaignPage key={`${campaignId}/${version}`} campaignId={campaignId} version={version} />;
}

function LiveCampaignPage() {
  const { campaignId } = useParams();
  // A campaign id is a positive whole number. Anything else cannot exist, so it sends no request.
  const valid = positiveId.test(campaignId ?? "");
  const [params, setParams] = useSearchParams();
  const raw = params.get("repository");
  const scopeId = params.get("scope_id");
  const chosen = raw !== null && usableRepository(raw) ? raw : null;
  const base = valid ? `factory/campaigns/${campaignId}/snapshot` : null;
  const whole = useObservation<CampaignPageResponse>(base);
  const repo = useObservation<CampaignPageResponse>(base && chosen ? `${base}?repository=${encodeURIComponent(chosen)}` : null);
  // Arriving from a repository filter (?scope_id=N): one read resolves the scope to its repository, which is then chosen.
  const arriving = raw === null && scopeId !== null && /^[1-9]\d{0,9}$/.test(scopeId);
  const detail = useObservation<RepositoryDetailResponse>(valid && arriving ? `factory/repositories/${scopeId}` : null);
  // The asks are read only for a page that shows the section: a campaign without a snapshot has none.
  const hasSnapshot = Boolean((whole.data ?? repo.data)?.snapshot);
  const asks = useObservation<unknown>(valid && hasSnapshot ? `agent-teams/campaigns/${campaignId}/asks` : null);
  // #1535: Ask is a Director action on a live or finishing campaign; a frozen page shows its asks read only.
  const hasDirectorCredential = useDirectorCredential() !== null;
  const campaignNumber = valid ? Number(campaignId) : null;
  // Each draft has an identity, so the end of a send clears only the draft that started it (a late answer of an earlier
  // campaign must not close the dialog that is open now).
  const drafts = useRef(0);
  const [asking, setAsking] = useState<AskDraft | null>(null);
  // A draft belongs to the campaign where it opened: going to another campaign (Back, a link) drops it. React renders
  // again at once, so the other campaign's page never shows the dialog.
  if (asking && asking.campaignId !== campaignNumber) setAsking(null);
  // #1537: the lesson draft has an identity and belongs to its campaign too (review 142).
  const [recording, setRecording] = useState<{ id: number; campaignId: number; ask: CampaignAsk } | null>(null);
  if (recording && recording.campaignId !== campaignNumber) setRecording(null);
  const read = whole.data ?? repo.data;
  const status = read?.campaign.status;
  const pace = useObservation<CampaignPaceRead>(valid && hasSnapshot && status === "finished"
    ? `agent-teams/campaigns/${campaignId}/pace-summary` : null);
  const teamId = read?.campaign.team?.id ?? null; // null when the team's lifetime is over: the page service omits it
  const askAccess = useTeamAction("team_director", teamId ?? undefined);
  const canAsk = hasDirectorCredential && hasSnapshot && status !== undefined && status !== "finished";
  // Design section 6: Ask the Supervisor only for a team with a binding. The binding is the current team's own summary
  // saying so. No team, no summary, a failed read or another team's summary is unknown, and unknown is not a binding.
  const summary = useObservation<AgentTeamSummary>(canAsk && teamId !== null ? teamSummaryPath(teamId) : null);
  const supervisorBound = teamId !== null && hasSupervisor(summary.data, teamId)
    && summary.error === null; // the shared read keeps old data after a failed refresh: only a read that succeeded now counts
  // #1536: the verifiers that can be asked (none while the roster is unknown). The header Refresh reads the roster again.
  const [rosterTick, setRosterTick] = useState(0);
  const verifiers = useVerifiers(teamId, canAsk, rosterTick);
  const resolved = detail.data ? `${detail.data.repository.github.owner}/${detail.data.repository.github.name}` : null;
  useEffect(() => {
    if (!resolved) return;
    setParams((current) => {
      const next = new URLSearchParams(current);
      next.delete("scope_id");
      next.set("repository", resolved);
      return next;
    }, { replace: true });
  }, [resolved, setParams]);

  if (!valid) return <p role="alert" className="rounded border border-destructive p-3 text-sm">{BAD}</p>;
  const listed = whole.data?.snapshot?.repositories ?? null;
  const names = [...new Set((listed ?? []).map((row) => row.repo))];
  const option = chosen ? names.find((name) => name.toLowerCase() === chosen.toLowerCase()) ?? null : null;
  // Only the route's own membership answer (404 repository_not_in_campaign) means that the campaign lacks the repository,
  // also when an earlier read succeeded. Any other failure is an outage, not a refusal.
  const notIncluded = chosen !== null && repo.error instanceof ApiHttpError && repo.error.status === 404 && repo.error.message === "repository_not_in_campaign";
  const lookupFailed = arriving && detail.error !== null && detail.stopped; // a stopped error: the scope is unknown
  const notes: string[] = [];
  if (raw !== null && chosen === null) notes.push("The repository in the address is not valid. Showing the whole campaign.");
  if (notIncluded) notes.push(`This campaign does not include ${chosen}. Showing the whole campaign.`);
  if (lookupFailed) notes.push("The repository of this filter could not be found. Showing the whole campaign.");
  const select = (value: string) => setParams((current) => {
    const next = new URLSearchParams(current);
    next.delete("scope_id");
    if (value) next.set("repository", value);
    else next.delete("repository");
    return next;
  });
  const picker = names.length >= 2 || chosen !== null
    ? <RepositoryPicker names={names} total={listed === null ? null : names.length} value={chosen !== null && !notIncluded ? option ?? chosen : ""} onChange={select} />
    : undefined;
  const showRepository = chosen !== null && !notIncluded;
  const resolving = arriving && !lookupFailed; // the repository of the filter is not known yet
  const { refresh: refreshWhole, ...wholeState } = whole;
  const { refresh: refreshRepo, ...repoState } = repo;
  const { refresh: refreshAsks, ...asksState } = asks;
  const onRefresh = () => {
    setRosterTick((tick) => tick + 1);
    void Promise.all([refreshWhole(), chosen ? refreshRepo() : undefined, resolving ? detail.refresh() : undefined, refreshAsks(), pace.refresh()]);
  };
  const state = showRepository ? repoState : wholeState;
  const shown = option ?? chosen;
  const scoped = showRepository && !repoState.data;
  return (
    <>
      <CampaignView state={state} onRefresh={onRefresh} around={{
        picker, notes, header: wholeState.data, asks: { state: asksState, onRetry: () => void refreshAsks() }, repository: showRepository && repoState.data ? shown : null,
        pace: status === "finished" && campaignNumber !== null && <CampaignPaceSummary key={campaignNumber} campaignId={campaignNumber} teamId={teamId ?? undefined}
          data={pace.data} failed={Boolean(pace.error)} onRefresh={() => void pace.refresh()}
          canAsk={hasDirectorCredential} repositoryView={showRepository} />,
        waiting: resolving ? "Resolving the repository of this filter…" : scoped && !repoState.error ? `Recalculating for ${shown}…` : null,
        failed: !resolving && scoped && repoState.error ? shown : null,
        ask: canAsk && campaignNumber !== null
          ? { open: (role, evidence, verifier) => askAccess.run(() => setAsking({ id: ++drafts.current, campaignId: campaignNumber, role, evidence, verifier })),
              supervisor: supervisorBound, verifiers } : undefined,
        // A frozen page stays read-only: a lesson recorded after the freeze would not reach its lessons.
        lesson: canAsk && campaignNumber !== null ? (ask) => askAccess.run(() => setRecording({ id: ++drafts.current, campaignId: campaignNumber, ask })) : undefined,
      }} />
      {recording && (
        // The dialog shows the ask as the latest read has it (stale, or a lesson recorded elsewhere). The ask captured at
        // open stands in only while no list has been read. The end of a save clears only the draft that started it.
        <LessonDialog key={recording.id} campaignId={recording.campaignId} access={askAccess} frozen={status === "finished"}
          ask={(Array.isArray(asksState.data) ? (asksState.data as CampaignAsk[]).find((ask) => ask.id === recording.ask.id) : undefined) ?? recording.ask}
          onClose={() => setRecording((now) => (now?.id === recording.id ? null : now))}
          onRecorded={() => setRecording((now) => (now?.id === recording.id ? null : now))} /* a successful write already refreshes the shared reads */
          onReread={() => void refreshAsks()} />
      )}
      {asking && (
        <AskDialog key={asking.id} campaignId={asking.campaignId} access={askAccess} role={asking.role} verifier={asking.verifier} selectedEvidence={asking.evidence}
          repository={showRepository ? shown : null} frozen={status === "finished"}
          unavailable={asking.role === "supervisor" && canAsk && !supervisorBound ? UNKNOWN_SUPERVISOR
            : asking.role === "verifier" && canAsk && !verifiers.some((v) => v.memberId === asking.verifier?.memberId) ? UNKNOWN_VERIFIER : null}
          confirmAfterKey={() => confirmAskAfterKey(asking, teamId)}
          onClose={() => setAsking((now) => (now?.id === asking.id ? null : now))}
          onSent={() => setAsking((now) => (now?.id === asking.id ? null : now))} /* a successful write already refreshes the shared reads */
          onUnknown={() => void refreshAsks()} />
      )}
    </>
  );
}
