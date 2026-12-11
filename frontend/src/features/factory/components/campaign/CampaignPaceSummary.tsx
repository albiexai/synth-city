import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import { MarkdownRenderer } from "@/components/shared/MarkdownRenderer";
import { Button } from "@/components/ui/button";
import { operatorHeaders } from "@/features/agent-teams/api";
import { ReadOnlyNotice } from "@/features/agent-teams/ReadOnlyNotice";
import { useTeamAction } from "@/features/agent-teams/teamActionPermissions";
import { useOperatorTokenFlow } from "@/features/agent-teams/useOperatorTokenFlow";
import { ApiHttpError, apiClient } from "@/lib/api";
import type { DirectorCredential } from "@/lib/authHeaders";
import type { CampaignPaceFigure, CampaignPaceRead } from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import { ASK_ROLE, formatPercent, STALE_NOTICE } from "./campaignFormat";
import type { CampaignTab } from "./CampaignTabs";
import { ROW, Section } from "./SectionShell";

const DETAILS = {
  "#campaign-size": ["Size", "overview"],
  "#campaign-flow": ["Flow", "analysis"],
  "#campaign-bottlenecks": ["Top bottlenecks", "analysis"],
  "#review-rounds": ["Review rounds", "analysis"],
  "#where-the-time-went": ["Where the time went", "analysis"],
  "#campaign-friction": ["Friction", "quality"],
  "#campaign-ci": ["CI", "quality"],
  "#agents-views": ["Agents’ views", "lessons"],
} as const satisfies Record<string, readonly [string, CampaignTab]>;

function figureValue(figure: CampaignPaceFigure) {
  const { unit, value } = figure;
  switch (unit) {
    case "seconds": return formatDuration(Number(value));
    case "fraction": return formatPercent(Number(value) * 100);
    case "percent": return formatPercent(Number(value));
    case "minutes": return `${value} min`;
    case "hours": return `${value} h`;
    default: return String(value);
  }
}

function figurePath(path: string) {
  try { return decodeURIComponent(path); } catch { return path; }
}

type Props = {
  campaignId: number;
  teamId?: number;
  data: CampaignPaceRead | null;
  failed: boolean;
  onRefresh: () => void;
  canAsk?: boolean;
  repositoryView?: boolean;
  pinnedVersion?: number;
};

export function CampaignPaceSummary({ campaignId, teamId, data, failed, onRefresh, canAsk, repositoryView, pinnedVersion }: Props) {
  const access = useTeamAction("team_director", teamId);
  const token = useOperatorTokenFlow("to request a pace summary");
  const requesting = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const summary = data?.pace_summary;
  const base = `/insights/retrospectives/${campaignId}`;
  if (pinnedVersion !== undefined && !summary) return null;

  async function ask() {
    if (requesting.current || !canAsk || !access.isAllowed()) return;
    requesting.current = true;
    setBusy(true);
    setError(null);
    let key: DirectorCredential | null = null;
    try {
      key = await token.requestToken();
      if (!key || !access.isAllowed()) return;
      await apiClient<CampaignPaceRead>(`agent-teams/campaigns/${campaignId}/pace-summary`, {
        method: "POST", headers: operatorHeaders(key),
      });
      onRefresh();
    } catch (error) {
      if (error instanceof ApiHttpError && error.status === 401 && key?.kind === "key") token.clearStoredToken();
      setError(error instanceof ApiHttpError && error.code === "campaign_ask_role_unavailable"
        ? "No author was available for a pace summary." : "The pace summary request could not be confirmed.");
    } finally {
      requesting.current = false;
      setBusy(false);
    }
  }

  const state = data?.status;
  return (
    <Section id="campaign-pace-summary" title="Pace at a glance" surface="overview" summary={summary ? "Judgement" : undefined}>
      {failed ? (
        <div className="space-y-2">
          <p role="alert" className="text-sm">The pace summary could not be read.</p>
          <Button size="sm" variant="outline" onClick={onRefresh}>Retry</Button>
        </div>
      ) : !data ? <p role="status" className="text-sm">Reading the pace summary…</p> : (
        <>
          {repositoryView && <p className="text-sm text-muted-foreground">The summary covers the whole campaign, not the chosen repository.</p>}
          {summary && (
            <>
              <p className="text-sm text-muted-foreground wrap-anywhere">
                {ASK_ROLE[summary.author_role]} {summary.author_label} ·{" "}
                {pinnedVersion === undefined
                  ? <Link className="underline" to={`${base}?version=${summary.snapshot_version_id}`}>Pinned to snapshot version {summary.snapshot_version}</Link>
                  : <>Pinned to snapshot version {summary.snapshot_version}</>}
              </p>
              {summary.stale && <p className="text-sm text-muted-foreground">{STALE_NOTICE}</p>}
              <div className="space-y-3">
                {summary.findings.map((finding, index) => (
                  <article key={index} className={ROW}>
                    <h4 className="font-medium wrap-anywhere">{finding.title}</h4>
                    <dl className="my-2 flex min-w-0 flex-wrap gap-2 text-sm">
                      {finding.figures.map((figure, position) => (
                        <div key={position} className="min-w-0 max-w-full rounded border px-2 py-1 wrap-anywhere">
                          <dt className="text-muted-foreground" title={figurePath(figure.path)}>{figure.label ?? figurePath(figure.path)}</dt>
                          <dd>{figureValue(figure)} · {figure.coverage}{figure.sample_count !== null && <> · n = {figure.sample_count}</>}</dd>
                        </div>
                      ))}
                    </dl>
                    <details className="mb-2 text-xs text-muted-foreground">
                      <summary className="w-fit cursor-pointer">Figure paths</summary>
                      <ul className="mt-1 space-y-0.5 wrap-anywhere">
                        {finding.figures.map((figure, position) => <li key={position}><code>{figurePath(figure.path)}</code></li>)}
                      </ul>
                    </details>
                    <MarkdownRenderer content={finding.reading} className="min-w-0 wrap-anywhere" />
                    {finding.links.length > 0 && (
                      <ul className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-sm">
                        {finding.links.map((link, position) => {
                          const detail = DETAILS[link as keyof typeof DETAILS];
                          if (!detail) return null;
                          const [label, tab] = detail;
                          const detailVersion = pinnedVersion ?? (summary.stale || link === "#campaign-bottlenecks"
                            ? summary.snapshot_version_id : undefined);
                          const params = new URLSearchParams();
                          if (link !== "#agents-views" && detailVersion !== undefined) params.set("version", String(detailVersion));
                          if (tab !== "overview") params.set("tab", tab);
                          return (
                            <li key={position}>
                              <Link className="underline" to={{ pathname: base, search: params.toString(), hash: link }}>
                                {label}
                              </Link>
                            </li>
                          );
                        })}
                      </ul>
                    )}
                  </article>
                ))}
              </div>
            </>
          )}
          {pinnedVersion === undefined && (
            <>
              {state === "not_requested" && <p className="text-sm">No pace summary was requested for this campaign.</p>}
              {state === "due" && <p role="status" className="text-sm">Sending the pace summary request…</p>}
              {state === "open" && data.author_role && <p role="status" className="text-sm">Waiting for the {ASK_ROLE[data.author_role]}’s summary.</p>}
              {state === "closed" && <p className="text-sm">Closed without a reply.</p>}
              {state === "no_author" && <p className="text-sm">No author was available for a pace summary.</p>}
              {canAsk && <Button size="sm" variant="outline" disabled={busy} onClick={() => void ask()} {...access.aria}>
                {state === "not_requested" || state === "no_author" ? "Ask" : "Ask again"}
              </Button>}
              {canAsk && <ReadOnlyNotice id={access.id} reason={access.reason} addSelfPresetId={access.addSelfPresetId} />}
              {error && <p role="alert" className="text-sm">{error}</p>}
              {access.allowed && token.tokenDialog}
            </>
          )}
        </>
      )}
    </Section>
  );
}
