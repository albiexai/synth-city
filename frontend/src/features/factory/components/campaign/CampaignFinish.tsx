import { useRef, useState } from "react";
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
import { ApiHttpError, apiClient } from "@/lib/api";
import { MODAL_SIZES } from "@/lib/constants";
import type { CampaignFinishState } from "@/types/factory";

// #1502 (design §7): Synth City prompts when every member issue is finished; the Director finishes, after confirming
// the open issues, which are frozen as open. The prompt is shown to everyone.
export function FinishPrompt() {
  return (
    <p role="status" aria-label="Ready to finish" className="rounded border border-primary/60 p-3 text-sm wrap-anywhere">
      <strong>Every member issue is merged, closed, deferred or superseded.</strong> Finish the campaign to freeze its
      retrospective.
    </p>
  );
}

// Finish is Director-only: without a stored Director key it is not shown, only the key entry.
export function CampaignFinish({ campaignId }: { campaignId: number }) {
  const { operatorTokenStored, requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to finish this campaign");
  const working = useRef(false);
  const [preview, setPreview] = useState<CampaignFinishState | null>(null);
  const [result, setResult] = useState<{ kind: "success" | "error"; message: string } | null>(null);
  const endpoint = `agent-teams/campaigns/${campaignId}/finish`;

  function refusal(error: unknown) {
    if (error instanceof ApiHttpError && error.status === 401) {
      clearStoredToken();
      return "The Director key was rejected.";
    }
    return `Finish was refused: ${error instanceof Error ? error.message : String(error)}`;
  }

  async function run(action: (token: string) => Promise<void>) {
    if (working.current) return;
    working.current = true;
    setResult(null);
    try {
      const token = await requestToken();
      if (token) await action(token);
    } catch (error) {
      setResult({ kind: "error", message: refusal(error) });
    } finally {
      working.current = false;
    }
  }

  // The preview is a Director-only read: reads never carry the key, so it is sent here.
  const open = () => run(async (token) => setPreview(await apiClient<CampaignFinishState>(endpoint, { headers: operatorHeaders(token) })));

  const confirm = (issues: CampaignFinishState["open_issues"]) => run(async (token) => {
    setPreview(null);
    // apiClient refreshes the campaign observation after a successful write.
    const state = await apiClient<CampaignFinishState>(endpoint, {
      method: "POST",
      headers: operatorHeaders(token),
      body: JSON.stringify({ confirm: "FINISH", expected_open_issues: issues.map((issue) => [issue.repo, issue.issue_number]) }),
    });
    setResult({ kind: "success", message: state.status === "finished"
      ? "Finished: no member session was live, so the snapshot froze at once."
      : "Finishing: Synth City took the final snapshot and asked the team for its views." });
  });

  const issues = preview?.open_issues ?? [];
  return (
    <div className="space-y-2">
      {operatorTokenStored
        ? <Button variant="outline" size="sm" className="min-h-11" onClick={() => void open()}>Finish campaign…</Button>
        : <Button variant="outline" size="sm" className="min-h-11" onClick={() => void requestToken()}>Enter the Director key</Button>}
      <AlertDialog open={preview !== null} onOpenChange={(next) => { if (!next) setPreview(null); }}>
        <AlertDialogContent className={MODAL_SIZES.SM}>
          <AlertDialogHeader>
            <AlertDialogTitle>Finish the campaign?</AlertDialogTitle>
            <AlertDialogDescription>
              This cannot be undone. Synth City takes the final snapshot and asks the team for its views; the page
              then becomes a read-only snapshot.
            </AlertDialogDescription>
          </AlertDialogHeader>
          {issues.length > 0 && (
            <div className="space-y-2 rounded border border-amber-500/60 p-3 text-sm">
              <p>{issues.length} {issues.length === 1 ? "issue is" : "issues are"} still open. They are frozen as open, not
                as deferred.</p>
              <ul aria-label="Open issues" className="list-disc space-y-1 pl-5">
                {issues.map((issue) => (
                  <li key={`${issue.repo}#${issue.issue_number}`} className="wrap-anywhere">
                    {issue.repo}#{issue.issue_number} {issue.title}
                  </li>
                ))}
              </ul>
            </div>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={() => void confirm(issues)}>Finish campaign</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {tokenDialog}
      {result && (
        <p role={result.kind === "error" ? "alert" : "status"} aria-label="Finish" className="text-sm wrap-anywhere">
          {result.message}
        </p>
      )}
    </div>
  );
}
