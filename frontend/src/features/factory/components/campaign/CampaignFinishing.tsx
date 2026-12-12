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
import { useTeamAction } from "@/features/agent-teams/teamActionPermissions";
import { apiClient } from "@/lib/api";
import type { DirectorCredential } from "@/lib/authHeaders";
import { MODAL_SIZES } from "@/lib/constants";
import { formatServerTime } from "@/lib/serverTime";
import type { CampaignFinishingStatus, CampaignFinishingView } from "@/types/factory";
import { ASK_ROLE, joinWithAnd } from "./campaignFormat";
import { directorFailure } from "./CampaignFinish";

// #1541 (design §7): between Finish and the freeze. The page freezes when every asked agent has answered, or at the
// Director's time limit; the Director can Freeze now. The status is shown to everyone.
const TIME: Intl.DateTimeFormatOptions = { dateStyle: "medium", timeStyle: "short" };

const names = (views: CampaignFinishingStatus["views"]) => joinWithAnd(views.map((view) => view.name));
const requestStatus = (view: CampaignFinishingView) => view.status ?? (view.answered ? "answered" : "pending");

export function FinishingStatus({ finishing }: { finishing: CampaignFinishingStatus }) {
  const waiting = finishing.views.filter((view) => requestStatus(view) === "pending");
  const received = finishing.views.filter((view) => requestStatus(view) === "answered").length;
  const deadline = formatServerTime(finishing.deadline_at, TIME);
  return (
    <div role="status" aria-label="Finishing" className="space-y-2 rounded border border-success/60 p-3 text-sm wrap-anywhere">
      {/* V1 review 559: the issued deadline stays shown until the freeze; nothing promises an earlier one. */}
      <p>
        <strong>Final snapshot taken {formatServerTime(finishing.snapshot_taken_at, TIME)}.</strong>{" "}
        {finishing.views.length === 0
          ? `No views were requested (0 of 0). The page freezes at ${deadline} at the latest.`
          : `${received} of ${finishing.views.length} views received. ${waiting.length > 0 && received + waiting.length === finishing.views.length
            ? `The page freezes when ${names(waiting)} ${waiting.length === 1 ? "answers" : "answer"}, or at ${deadline}.`
            : `The page freezes at ${deadline} at the latest.`}`}
      </p>
      <ul aria-label="Views" className="list-disc space-y-1 pl-5">
        {finishing.views.map((view) => (
          <li key={`${view.role}:${view.name}`} className="wrap-anywhere">
            {view.name} ({ASK_ROLE[view.role]}): {requestStatus(view)}
          </li>
        ))}
      </ul>
    </div>
  );
}

function replies(views: CampaignFinishingView[] | null) {
  if (views === null) return "The reply status is not available. Any view not received yet is shown as not received.";
  if (views.length === 0) return "No views were requested.";
  const waiting = views.filter((view) => requestStatus(view) === "pending");
  if (waiting.length === 0) return "No requests are pending.";
  return `${waiting.length} ${waiting.length === 1 ? "request" : "requests"} unanswered: ${names(waiting)}.`;
}

// Freeze now is Director-only: without a held credential it is not shown, only the key entry.
// views is null when the reply status is not available (no finishing projection): the count stays unknown (review 559).
export function FreezeNow({ campaignId, views, onRefresh, action }: {
  campaignId: number; views: CampaignFinishingView[] | null; onRefresh: () => void;
  action?: ReturnType<typeof useTeamAction>;
}) {
  const localAccess = useTeamAction("team_director");
  const access = action ?? localAccess;
  const { directorCredential, requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to freeze this campaign");
  const working = useRef(false);
  const [confirming, setConfirming] = useState(false);
  const [result, setResult] = useState<{ kind: "success" | "error"; message: string } | null>(null);

  async function freeze() {
    if (working.current || !access.isAllowed()) return;
    working.current = true;
    setConfirming(false);
    setResult(null);
    let token: DirectorCredential | null = null;
    try {
      token = await requestToken();
      if (!token || !access.isAllowed()) return;
      // apiClient refreshes the campaign observation after a successful write.
      await apiClient(`agent-teams/campaigns/${campaignId}/finish/freeze-now`, { method: "POST", headers: operatorHeaders(token) });
      setResult({ kind: "success", message: "Frozen: the snapshot is final." });
    } catch (error) {
      setResult({ kind: "error", message: directorFailure(error, {
        write: true, action: "Freeze now", retry: "freezing", clearStoredToken, onRefresh, credential: token }) });
    } finally {
      working.current = false;
    }
  }

  return (
    <div className="space-y-2">
      {directorCredential
        ? <Button variant="outline" size="sm" className="min-h-11" onClick={() => access.run(() => setConfirming(true))} {...access.aria}>Freeze now…</Button>
        : <Button variant="ghost" size="sm" className="min-h-11" onClick={() => access.run(() => void requestToken())} {...access.aria}>Enter the Director key</Button>}
      <AlertDialog open={confirming && access.allowed} onOpenChange={setConfirming}>
        <AlertDialogContent className={MODAL_SIZES.SM}>
          <AlertDialogHeader>
            <AlertDialogTitle>Freeze now?</AlertDialogTitle>
            <AlertDialogDescription>
              The snapshot freezes at once. {replies(views)}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={() => void freeze()}>Freeze now</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {access.allowed && tokenDialog}
      {result && (
        <p role={result.kind === "error" ? "alert" : "status"} aria-label="Freeze now" className="text-sm wrap-anywhere">
          {result.message}
        </p>
      )}
    </div>
  );
}
