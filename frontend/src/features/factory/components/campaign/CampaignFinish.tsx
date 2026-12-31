import { useRef, useState, type ReactNode } from "react";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { operatorHeaders } from "@/features/agent-teams/api";
import { useOperatorTokenFlow } from "@/features/agent-teams/useOperatorTokenFlow";
import { ReadOnlyNotice } from "@/features/agent-teams/ReadOnlyNotice";
import { useTeamAction } from "@/features/agent-teams/teamActionPermissions";
import { ApiHttpError, apiClient } from "@/lib/api";
import type { DirectorCredential } from "@/lib/authHeaders";
import { MODAL_SIZES } from "@/lib/constants";
import type { CampaignDesignBlocker, CampaignFinishState } from "@/types/factory";
import { CampaignDesignNotes, DesignIssueLink } from "./CampaignDesignReviews";

const DESIGN_BLOCKERS: Record<CampaignDesignBlocker["reason"], string> = {
  design_evidence_unavailable: "Design review evidence is unavailable.",
  design_delivery_pending: "The feature is waiting for its work to merge.",
  design_verdict_required: "This feature needs a verdict for its current delivery.",
  design_followup_unlinked: "The follow-up issue is still awaiting publication.",
  design_followup_open: "The follow-up issue is open.",
  design_followup_unavailable: "The follow-up issue state is unavailable.",
};

type AcceptanceTarget = { endpoint: string; label: string; featureDigest?: string };

function acceptanceTarget(campaignId: number, { repo, finding, delivery }: CampaignDesignBlocker): AcceptanceTarget | null {
  if (finding) return {
    endpoint: `agent-teams/campaign-design-findings/${finding.id}/accept`,
    label: `Review acceptance for ${finding.element}`,
  };
  if (delivery) return {
    endpoint: `agent-teams/campaigns/${campaignId}/design-delivery/${delivery.scope_id}/${delivery.source_issue_number}/accept`,
    label: `Review delivery acceptance for ${repo}#${delivery.source_issue_number}`,
    featureDigest: delivery.feature_digest,
  };
  return null;
}

// #1502 (design §7): Synth City prompts when every member issue is finished; the Director finishes, after confirming
// the open issues, which are frozen as open. The prompt is shown to everyone. #1571 part 3: the Finish control sits in
// the prompt (``children``), next to the words that ask for it.
export function FinishPrompt({ children }: { children?: ReactNode }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded border border-success/60 p-3 text-sm">
      <p role="status" aria-label="Ready to finish" className="min-w-0 wrap-anywhere">
        <strong>Every member issue is merged, closed, deferred or superseded.</strong> Other factories&apos; issues do not
        count.
      </p>
      {children}
    </div>
  );
}

// Only a 4xx answer is a definite refusal. A 5xx answer or a lost connection after confirming does not establish
// whether the server applied the action, so the page says the outcome is unknown and reads the campaign state again.
// Shared by Finish and Freeze now (#1541).
// eslint-disable-next-line react-refresh/only-export-components
export function directorFailure(error: unknown, { write, action, retry, clearStoredToken, onRefresh, credential }: {
  write: boolean; action: string; retry: string; clearStoredToken: () => void; onRefresh: () => void;
  credential?: DirectorCredential | null;
}) {
  const reason = error instanceof Error ? error.message : String(error);
  if (error instanceof ApiHttpError && error.status === 401) {
    // A refused session is not a refused key: the stored key stays (#2089, R1).
    if (credential?.kind === "session") return "Your sign-in session was refused. Sign in again.";
    clearStoredToken();
    return "The Director key was rejected.";
  }
  if (error instanceof ApiHttpError && error.status >= 400 && error.status < 500) return `${action} was refused: ${reason}`;
  if (!write) return `The ${action.toLowerCase()} preview could not be read: ${reason}`;
  onRefresh();
  return `The outcome of ${action} is unknown. The campaign state is refreshed; check it before ${retry} again.`;
}

// Finish is Director-only: without a held credential it is not shown, only the key entry.
export type CampaignAction = ReturnType<typeof useTeamAction>;

export function CampaignFinish({ campaignId, teamId, onRefresh, action }: {
  campaignId: number; teamId?: number; onRefresh: () => void; action?: CampaignAction;
}) {
  const localAccess = useTeamAction("team_director", teamId);
  const access = action ?? localAccess;
  const { directorCredential, requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to finish this campaign");
  const working = useRef(false);
  const [preview, setPreview] = useState<CampaignFinishState | null>(null);
  const [result, setResult] = useState<{ kind: "success" | "error"; message: string } | null>(null);
  const [acceptance, setAcceptance] = useState<(AcceptanceTarget & { reason: string }) | null>(null);
  const [acceptanceError, setAcceptanceError] = useState<string | null>(null);
  const endpoint = `agent-teams/campaigns/${campaignId}/finish`;

  // The credential of the action now running, so a refusal knows whether a key or the session was refused.
  const used = useRef<DirectorCredential | null>(null);
  const failure = (error: unknown, write: boolean) =>
    directorFailure(error, { write, action: "Finish", retry: "finishing", clearStoredToken, onRefresh, credential: used.current });

  async function run(action: (token: DirectorCredential) => Promise<void>, write: boolean, onError?: (error: unknown) => void) {
    if (working.current || !access.isAllowed()) return;
    working.current = true;
    setResult(null);
    used.current = null;
    try {
      const token = await requestToken();
      used.current = token;
      if (token && access.isAllowed()) await action(token);
    } catch (error) {
      if (onError) onError(error);
      else setResult({ kind: "error", message: failure(error, write) });
    } finally {
      working.current = false;
    }
  }

  const readPreview = (token: DirectorCredential) => apiClient<CampaignFinishState>(endpoint, { headers: operatorHeaders(token) });

  // The preview is a Director-only read: reads never carry the key, so it is sent here. Only an active campaign can be
  // confirmed; a later state (another Director finished meanwhile) is reported and the page reads it.
  const open = () => run(async (token) => {
    const state = await readPreview(token);
    if (state.status === "active") {
      setPreview(state);
      return;
    }
    setResult({ kind: "success", message: `The campaign is already ${state.status}.` });
    onRefresh();
  }, false);

  function acceptDesign() {
    const reason = acceptance?.reason.trim();
    if (!acceptance || !reason || !access.isAllowed()) return;
    setAcceptanceError(null);
    void run(async (token) => {
      await apiClient(acceptance.endpoint, {
        method: "POST",
        headers: operatorHeaders(token),
        body: JSON.stringify({ reason, feature_digest: acceptance.featureDigest }),
      });
      setAcceptance(null);
      try {
        access.assertAllowed();
        const state = await readPreview(token);
        setPreview((current) => current && state.status === "active" ? state : null);
        if (state.status !== "active") onRefresh();
      } catch (error) {
        setPreview(null);
        setResult({ kind: "error", message: `The design decision was recorded. ${failure(error, false)}` });
      }
    }, true, (error) => {
      setAcceptanceError(directorFailure(error, {
        write: true, action: "Acceptance", retry: "accepting", clearStoredToken,
        onRefresh: () => { setPreview(null); onRefresh(); }, credential: used.current,
      }));
      if (!(error instanceof ApiHttpError) || error.status >= 500) {
        setResult({ kind: "error", message: "The acceptance outcome is unknown. Reopen the finish preview to check it." });
      }
    });
  }

  // The result states only what the response establishes.
  const confirm = (issues: CampaignFinishState["open_issues"]) => run(async (token) => {
    const identities = (list: typeof issues) => list.map((issue) => [issue.repo, issue.issue_number]);
    // #2901: the server refuses when the split between the factories is not the one on screen.
    const elsewhere = identities(issues.filter((issue) => issue.other_factory));
    setPreview(null);
    // apiClient refreshes the campaign observation after a successful write.
    const state = await apiClient<CampaignFinishState>(endpoint, {
      method: "POST",
      headers: operatorHeaders(token),
      body: JSON.stringify({ confirm: "FINISH", expected_open_issues: identities(issues),
        ...(elsewhere.length > 0 && { expected_other_factory_issues: elsewhere }) }),
    });
    setResult({ kind: "success", message: state.status === "finished"
      ? "Finished: the snapshot is frozen."
      : "Finishing: the final snapshot is taken and the team is asked for its views." });
  }, true);

  const issues = preview?.open_issues ?? [];
  // #2901: another factory's open issues stay open. The dialog says how many; Finish still confirms every open issue.
  const own = issues.filter((issue) => !issue.other_factory);
  const theirs = issues.length - own.length;
  const blockers = preview?.design_blockers ?? [];
  return (
    <div className="space-y-2">
      {directorCredential
        ? <Button variant="outline" size="sm" className="min-h-11" onClick={() => void open()} {...access.aria}>Finish campaign…</Button>
        : <Button variant="ghost" size="sm" className="min-h-11" onClick={() => access.run(() => void requestToken())} {...access.aria}>Enter the Director key</Button>}
      {!action && <ReadOnlyNotice id={access.id} reason={access.reason} addSelfPresetId={access.addSelfPresetId} />}
      <AlertDialog open={preview !== null && access.allowed} onOpenChange={(next) => {
        if (!next) {
          setPreview(null);
          setAcceptance(null);
          setAcceptanceError(null);
        }
      }}>
        <AlertDialogContent className={`${MODAL_SIZES.SM} max-h-[85dvh] overflow-y-auto`}>
          <AlertDialogHeader>
            <AlertDialogTitle>Finish the campaign?</AlertDialogTitle>
            <AlertDialogDescription>
              This cannot be undone. Synth City takes the final snapshot and asks the team for its views; the page
              then becomes a read-only snapshot.
            </AlertDialogDescription>
          </AlertDialogHeader>
          {blockers.length > 0 && (
            <section aria-label="Design review blockers" className="space-y-2 rounded border border-amber-500/60 p-3 text-sm">
              <p className="font-medium">Resolve these design review blockers before finishing.</p>
              <ul className="space-y-3">
                {blockers.map((blocker) => {
                  const { repo, source_issue_number, reason, finding } = blocker;
                  const target = acceptanceTarget(campaignId, blocker);
                  return <li key={`${repo}:${source_issue_number}:${finding?.id ?? reason}`} className="space-y-1 wrap-anywhere">
                    <p><DesignIssueLink repo={repo} number={source_issue_number} /> · {DESIGN_BLOCKERS[reason]}</p>
                    {finding && (
                      <>
                        <p><strong>{finding.element}</strong> · {finding.kind} · {finding.severity}</p>
                        <p>{finding.detail}</p>
                        {finding.followup_issue_number !== null && (
                          <p>Follow-up <DesignIssueLink repo={repo} number={finding.followup_issue_number} /></p>
                        )}
                      </>
                    )}
                    {target && (acceptance?.endpoint === target.endpoint ? (
                      <div className="space-y-2">
                        <label className="block" htmlFor="design-acceptance-reason">Reason for acceptance</label>
                        <textarea id="design-acceptance-reason" className="w-full rounded border bg-background p-2"
                          maxLength={2000} value={acceptance.reason}
                          onChange={(event) => setAcceptance({ ...acceptance, reason: event.target.value })} />
                        <Button size="sm" disabled={!acceptance.reason.trim()} onClick={acceptDesign}>
                          {target.featureDigest ? "Accept undelivered feature" : "Accept finding"}
                        </Button>
                        {acceptanceError && <p role="alert">{acceptanceError}</p>}
                      </div>
                    ) : (
                      <Button variant="outline" size="sm" onClick={() => access.run(() => {
                        setAcceptance({ ...target, reason: "" });
                        setAcceptanceError(null);
                      })}>{target.label}</Button>
                    ))}
                  </li>;
                })}
              </ul>
            </section>
          )}
          <CampaignDesignNotes notes={preview?.design_review_notes} />
          {theirs > 0 && (
            <p className="text-sm">{theirs === 1 ? "1 open issue belongs to another factory and stays open."
              : `${theirs} open issues belong to another factory and stay open.`}</p>
          )}
          {own.length > 0 && (
            <div className="space-y-2 rounded border border-amber-500/60 p-3 text-sm">
              <p>{own.length} {own.length === 1 ? "issue is" : "issues are"} still open. They are frozen as open, not
                as deferred.</p>
              <ul aria-label="Open issues" className="list-disc space-y-1 pl-5">
                {own.map((issue) => (
                  <li key={`${issue.repo}#${issue.issue_number}`} className="wrap-anywhere">
                    {issue.repo}#{issue.issue_number} {issue.title}
                  </li>
                ))}
              </ul>
            </div>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction disabled={blockers.length > 0} onClick={() => void confirm(issues)}>Finish campaign</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {access.allowed && tokenDialog}
      {result && (
        <p role={result.kind === "error" ? "alert" : "status"} aria-label="Finish" className="text-sm wrap-anywhere">
          {result.message}
        </p>
      )}
    </div>
  );
}
