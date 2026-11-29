import { useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { operatorHeaders } from "@/features/agent-teams/api";
import { useOperatorTokenFlow } from "@/features/agent-teams/useOperatorTokenFlow";
import { ApiHttpError, apiClient } from "@/lib/api";
import { MODAL_SIZES } from "@/lib/constants";

// #1535 (#1475 part 2): the Director asks the Leader or the Supervisor about the whole campaign. The backend saves the
// current snapshot as a version (the campaign itself is not frozen) and sends it, with the role's question and this
// optional one, by Agent Mail (#1260).
export type AskRole = "leader" | "supervisor";
const NAME: Record<AskRole, string> = { leader: "Leader", supervisor: "Supervisor" };
const LIMIT = 2000;

type Props = {
  campaignId: number;
  role: AskRole;
  initialQuestion: string;
  repository: string | null; // the repository on screen: the ask still covers the whole campaign
  unavailable: string | null; // why this draft cannot be sent now (a frozen campaign, an unconfirmed Supervisor binding)
  onClose: () => void;
  onSent: () => void;
  onUnknown: () => void; // the outcome is not known: the page reads the asks again
};

export function AskDialog({ campaignId, role, initialQuestion, repository, unavailable, onClose, onSent, onUnknown }: Props) {
  const { requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to send this ask");
  const [question, setQuestion] = useState(initialQuestion);
  const [sending, setSending] = useState(false);
  const [locked, setLocked] = useState(false); // after an unknown outcome: a second send could duplicate the Mail
  const [result, setResult] = useState<string | null>(null);
  const working = useRef(false);

  // Only a 4xx answer is a definite refusal. A 5xx answer or a lost connection does not establish whether the ask was
  // sent, so the dialog says so, the page reads the asks again, and Send stays off.
  async function send() {
    if (working.current || locked) return;
    working.current = true;
    setSending(true);
    setResult(null);
    try {
      const token = await requestToken();
      if (!token) return;
      const text = question.trim();
      await apiClient(`agent-teams/campaigns/${campaignId}/asks`, {
        method: "POST",
        headers: operatorHeaders(token),
        body: JSON.stringify(text ? { role, director_question: text } : { role }),
      });
      onSent();
    } catch (error) {
      if (error instanceof ApiHttpError && error.status === 401) {
        clearStoredToken();
        setResult("The Director key was rejected.");
      } else if (error instanceof ApiHttpError && error.status >= 400 && error.status < 500) {
        setResult(`The ask was refused: ${error.message}`);
      } else {
        setLocked(true);
        setResult("The outcome of the ask is unknown. The asks are read again. Please check the cards before you ask again.");
        onUnknown();
      }
    } finally {
      working.current = false;
      setSending(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !sending) onClose(); }}>
      <DialogContent className={MODAL_SIZES.SM}>
        <DialogHeader>
          <DialogTitle>Ask the {NAME[role]}</DialogTitle>
          <DialogDescription>
            Synth City saves the current snapshot as a version and sends it, with your question, to the {NAME[role]} by Agent
            Mail. The campaign keeps running. The reply shows on this page as judgement, not as a measurement.
          </DialogDescription>
        </DialogHeader>
        {repository && (
          <p className="rounded border p-3 text-sm wrap-anywhere">
            You are viewing {repository}. This ask covers the whole campaign, not {repository}.
          </p>
        )}
        <div className="space-y-1">
          <Label htmlFor="ask-question">Your question (optional)</Label>
          <Textarea id="ask-question" rows={5} value={question} onChange={(event) => setQuestion(event.target.value)} />
          <p className="text-xs text-muted-foreground">{question.length} / {LIMIT}</p>
        </div>
        {unavailable && <p role="status" className="rounded border border-amber-500/60 p-3 text-sm">{unavailable}</p>}
        {result && <p role="alert" className="text-sm wrap-anywhere">{result}</p>}
        <DialogFooter>
          {/* While a send runs, the dialog stays: its result (a refusal, an unknown outcome) must show. */}
          <Button variant="outline" disabled={sending} onClick={onClose}>Cancel</Button>
          <Button disabled={sending || locked || unavailable !== null || question.length > LIMIT} onClick={() => void send()}>Send</Button>
        </DialogFooter>
        {tokenDialog}
      </DialogContent>
    </Dialog>
  );
}
