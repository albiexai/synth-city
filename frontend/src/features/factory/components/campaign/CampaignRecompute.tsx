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
import { useOperatorTokenFlow } from "@/features/agent-teams/useOperatorTokenFlow";
import { ApiHttpError, apiClient } from "@/lib/api";

export function CampaignRecompute({ campaignId }: { campaignId: number }) {
  const { directorCredential, requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to recompute a frozen campaign snapshot");
  const submitting = useRef(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ kind: "success" | "error"; message: string } | null>(null);

  async function recompute() {
    if (submitting.current) return;
    submitting.current = true;
    setBusy(true);
    setResult(null);
    try {
      const token = await requestToken();
      if (!token) return;
      // apiClient refreshes the campaign observation after a successful write.
      await apiClient<void>(`agent-teams/campaigns/${campaignId}/snapshot/recompute`, {
        method: "POST",
        headers: operatorHeaders(token),
      });
      setResult({ kind: "success", message: "New snapshot version saved." });
    } catch (error) {
      const refused = error instanceof ApiHttpError && error.status === 401;
      if (refused) clearStoredToken();
      setResult({ kind: "error", message: refused
        ? "The Director key was rejected."
        : "Recompute could not be confirmed. Refresh to check the latest stored version." });
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  return (
    <div className="space-y-2">
      <AlertDialog>
        <AlertDialogTrigger asChild>
          <Button variant="outline" size="sm" className="min-h-11" disabled={busy}>Recompute…</Button>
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
      {tokenDialog}
      {busy && <p role="status" className="text-sm">Recomputing snapshot…</p>}
      {result && <p role={result.kind === "error" ? "alert" : "status"} className="text-sm wrap-anywhere">{result.message}</p>}
    </div>
  );
}
