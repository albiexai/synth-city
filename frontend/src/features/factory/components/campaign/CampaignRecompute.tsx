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
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { operatorHeaders } from "@/features/agent-teams/api";
import { useTeamAction } from "@/features/agent-teams/teamActionPermissions";
import { useOperatorTokenFlow } from "@/features/agent-teams/useOperatorTokenFlow";
import { ApiHttpError, apiClient } from "@/lib/api";
import type { DirectorCredential } from "@/lib/authHeaders";
import type { CampaignAction } from "./CampaignFinish";

export function CampaignRecompute({ campaignId, action }: { campaignId: number; action?: CampaignAction }) {
  const localAccess = useTeamAction("team_director");
  const access = action ?? localAccess;
  const { directorCredential, requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to recompute a frozen campaign snapshot");
  const submitting = useRef(false);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ kind: "success" | "error"; message: string } | null>(null);

  async function recompute() {
    if (submitting.current || !access.isAllowed()) return;
    submitting.current = true;
    setBusy(true);
    setResult(null);
    let token: DirectorCredential | null = null;
    try {
      token = await requestToken();
      if (!token || !access.isAllowed()) return;
      // apiClient refreshes the campaign observation after a successful write.
      await apiClient<void>(`agent-teams/campaigns/${campaignId}/snapshot/recompute`, {
        method: "POST",
        headers: operatorHeaders(token),
      });
      setResult({ kind: "success", message: "New snapshot version saved." });
    } catch (error) {
      let message = "Recompute could not be confirmed. Refresh to check the latest stored version.";
      if (error instanceof ApiHttpError && error.status === 401) {
        if (token?.kind === "key") clearStoredToken();
        message = token?.kind === "session"
          ? "Your sign-in session was refused. Sign in again."
          : "The Director key was rejected.";
      }
      setResult({ kind: "error", message });
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  return (
    <div className="space-y-2">
      <AlertDialog open={confirming && access.allowed} onOpenChange={(open) => setConfirming(open && access.isAllowed())}>
        <AlertDialogTrigger asChild>
          <Button variant="outline" size="sm" className="min-h-11" disabled={busy} {...access.aria}>Recompute…</Button>
        </AlertDialogTrigger>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Recompute the frozen snapshot?</AlertDialogTitle>
            <AlertDialogDescription>
              {directorCredential?.kind === "session"
                ? "This saves a new version alongside earlier versions."
                : "This requires the Director key and saves a new version alongside earlier versions."}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={() => void recompute()}>Save new version</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {access.allowed && tokenDialog}
      {busy && <p role="status" className="text-sm">Recomputing snapshot…</p>}
      {result && <p role={result.kind === "error" ? "alert" : "status"} className="text-sm wrap-anywhere">{result.message}</p>}
    </div>
  );
}
