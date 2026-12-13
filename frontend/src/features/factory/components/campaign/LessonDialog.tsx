import { useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { operatorHeaders } from "@/features/agent-teams/api";
import { useOperatorTokenFlow } from "@/features/agent-teams/useOperatorTokenFlow";
import { ApiHttpError, apiClient } from "@/lib/api";
import type { DirectorCredential } from "@/lib/authHeaders";
import { MODAL_SIZES } from "@/lib/constants";
import { formatCampaignTime } from "./campaignFormat";
import type { CampaignAsk } from "@/types/factory";
import { STALE_NOTICE } from "./campaignFormat";
import type { CampaignAction } from "./CampaignFinish";

// #1537 (#1475 part 4): the Director records an answered ask's diagnosis as a lesson, once (#1260). It stays with the
// ask, and the finish lists it in the frozen page's lessons. The text starts as the reply, for the Director to edit.
const LIMIT = 2000;

type Props = {
  campaignId: number;
  access: CampaignAction;
  ask: CampaignAsk;
  frozen: boolean; // a fresh read froze the campaign while the dialog was open: the frozen page is read-only
  onClose: () => void;
  onRecorded: () => void;
  onReread: () => void; // a refusal or an unknown outcome: the page reads the asks again
};

/** What the lesson is recorded against. Unknown is never "current". */
function pinNote(ask: CampaignAsk) {
  const pinned = `The lesson is recorded against snapshot version ${ask.referenced_version}.`;
  if (ask.state === "unknown" || ask.stale === null) {
    return `Unknown whether the pinned snapshot is current${ask.unknown_reason ? ` · ${ask.unknown_reason.replaceAll("_", " ")}` : ""}. ${pinned}`;
  }
  return ask.stale ? `${STALE_NOTICE} ${pinned}` : pinned;
}

export function LessonDialog({ campaignId, access, ask, frozen, onClose, onRecorded, onReread }: Props) {
  const { requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to record this lesson");
  const [text, setText] = useState(ask.reply?.body ?? "");
  const [sending, setSending] = useState(false);
  const [locked, setLocked] = useState(false); // after an unknown outcome: the lesson may be recorded already
  const [result, setResult] = useState<string | null>(null);
  const working = useRef(false);
  const lesson = text.trim();
  // What the page shows now. Record may wait for the Director key, and a fresh read can freeze the campaign or show a
  // lesson recorded elsewhere meanwhile: the check right before the write uses these, not the state at the click.
  const latest = useRef({ frozen, ask, lesson });
  useLayoutEffect(() => { latest.current = { frozen, ask, lesson }; });

  // Only a 4xx answer is a definite refusal. A 5xx answer or a lost connection does not establish whether the lesson
  // was recorded, so the dialog says so, the page reads the asks again, and Record stays off.
  async function record() {
    if (working.current || locked || frozen || ask.lesson || !access.isAllowed()) return;
    working.current = true;
    setSending(true);
    setResult(null);
    let token: DirectorCredential | null = null;
    try {
      token = await requestToken();
      const now = latest.current;
      if (!token || !access.isAllowed() || now.frozen || now.ask.lesson || now.lesson === "" || now.lesson.length > LIMIT) return;
      // apiClient refreshes the shared reads, the asks among them, after a successful write.
      await apiClient(`agent-teams/campaigns/${campaignId}/asks/${ask.id}/lesson`, {
        method: "POST",
        headers: operatorHeaders(token),
        body: JSON.stringify({ text: now.lesson }),
      });
      onRecorded();
    } catch (error) {
      if (error instanceof ApiHttpError && error.status === 401 && token?.kind === "key") {
        clearStoredToken();
        setResult("The Director key was rejected.");
      } else if (error instanceof ApiHttpError && error.status >= 400 && error.status < 500) {
        setResult(`The lesson was refused: ${error.message}`);
        onReread();
      } else {
        setLocked(true);
        setResult("The outcome of the lesson is unknown. The asks are read again. Check the card before you record it again.");
        onReread();
      }
    } finally {
      working.current = false;
      setSending(false);
    }
  }

  return (
    <Dialog open={access.allowed} onOpenChange={(open) => { if (!open && !sending) onClose(); }}>
      <DialogContent className={MODAL_SIZES.SM}>
        <DialogHeader>
          <DialogTitle>Record a lesson</DialogTitle>
          <DialogDescription>
            From {ask.agent_label}'s reply{ask.reply ? ` of ${formatCampaignTime(ask.reply.created_at)}` : ""}. A lesson is recorded
            once and cannot be changed. The finish lists it in the frozen page's lessons.
          </DialogDescription>
        </DialogHeader>
        <p className="rounded border p-3 text-sm wrap-anywhere">{pinNote(ask)}</p>
        <div className="space-y-1">
          <Label htmlFor="lesson-text">Lesson</Label>
          <Textarea id="lesson-text" rows={6} value={text} onChange={(event) => setText(event.target.value)} />
          <p className="text-xs text-muted-foreground">{text.length} / {LIMIT}</p>
        </div>
        {ask.lesson && (
          <p role="status" className="rounded border p-3 text-sm whitespace-pre-wrap wrap-anywhere">
            A lesson is already recorded for this ask: {ask.lesson.text}
          </p>
        )}
        {frozen && <p role="status" className="rounded border border-amber-500/60 p-3 text-sm">This campaign is frozen. A lesson can no longer be recorded.</p>}
        {result && <p role="alert" className="text-sm wrap-anywhere">{result}</p>}
        <DialogFooter>
          <Button variant="outline" disabled={sending} onClick={onClose}>Cancel</Button>
          <Button disabled={sending || locked || frozen || ask.lesson !== null || lesson === "" || text.length > LIMIT} onClick={() => void record()}>Record</Button>
        </DialogFooter>
        {access.allowed && tokenDialog}
      </DialogContent>
    </Dialog>
  );
}
