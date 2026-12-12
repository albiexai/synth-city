import { useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { operatorHeaders } from "@/features/agent-teams/api";
import { storedCredential, type DirectorCredential } from "@/lib/authHeaders";
import { useOperatorTokenFlow } from "@/features/agent-teams/useOperatorTokenFlow";
import { ApiHttpError, apiClient } from "@/lib/api";
import { MODAL_SIZES } from "@/lib/constants";
import { BOTTLENECK_EVIDENCE_LABEL, formatAskQuestion } from "../../campaignAskEvidence";
import type { Verifier } from "../../useVerifiers";
import { ASK_ROLE } from "./campaignFormat";
import type { CampaignAction } from "./CampaignFinish";

// #1535 (#1475 part 2), #1536: the Director asks the Leader, the Supervisor or a verifier about the whole campaign. The backend saves the
// current snapshot as a version (the campaign itself is not frozen) and sends it, with the role's question and this
// optional one, by Agent Mail (#1260).
export type AskRole = "leader" | "supervisor" | "verifier";
const WARNING_CODE = "campaign_ask_verifier_warning"; // the server raises it for a live verifier ask
const LIMIT = 2000;
export const FROZEN_ASK = "This campaign is frozen. Ask is not available.";

type Props = {
  campaignId: number;
  access: CampaignAction;
  role: AskRole;
  verifier?: Verifier; // the verifier who is asked, for the role "verifier"
  selectedEvidence?: string;
  repository: string | null; // the repository on screen: the ask still covers the whole campaign
  frozen: boolean;
  unavailable: string | null; // why the recipient cannot be confirmed now
  confirmAfterKey: () => Promise<string | null>;
  onClose: () => void;
  onSent: () => void;
  onUnknown: () => void; // the outcome is not known: the page reads the asks again
};

export function AskDialog({ campaignId, access, role, verifier, selectedEvidence, repository, frozen, unavailable, confirmAfterKey, onClose, onSent, onUnknown }: Props) {
  const { requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to send this ask");
  const [question, setQuestion] = useState("");
  const [sending, setSending] = useState(false);
  const [locked, setLocked] = useState(false); // after an unknown outcome: a second send could duplicate the Mail
  const [result, setResult] = useState<string | null>(null);
  const [warning, setWarning] = useState<string | null>(null); // the server's text, once it has raised the warning
  const [understood, setUnderstood] = useState(false);
  const working = useRef(false);
  const blocked = frozen ? FROZEN_ASK : unavailable;
  const current = useRef<{ frozen: boolean; blocked: string | null } | null>({ frozen, blocked });
  useLayoutEffect(() => {
    current.current = { frozen, blocked };
    return () => { current.current = null; };
  }, [frozen, blocked]);
  const target = role === "verifier" ? verifier?.label ?? "the verifier" : `the ${ASK_ROLE[role]}`;
  const text = formatAskQuestion(question, selectedEvidence);
  const characters = Math.max(text.length, question.length);

  // Only a 4xx answer is a definite refusal. A 5xx answer or a lost connection does not establish whether the ask was
  // sent, so the dialog says so, the page reads the asks again, and Send stays off.
  async function send() {
    if (working.current || locked || blocked || characters > LIMIT || !access.isAllowed()) return;
    working.current = true;
    setSending(true);
    setResult(null);
    let token: DirectorCredential | null = null;
    try {
      const prompted = storedCredential() === null;
      token = await requestToken();
      if (!token || current.current === null || !access.isAllowed()) return;
      // Role reads can be absent or stale while the key prompt is open. Confirm with fresh reads before the write.
      const reason = prompted && !current.current.frozen ? await confirmAfterKey() : current.current.blocked;
      if (current.current === null || !access.isAllowed()) return;
      if (current.current.frozen || reason) {
        setResult(current.current.frozen ? FROZEN_ASK : reason);
        return;
      }
      await apiClient(`agent-teams/campaigns/${campaignId}/asks`, {
        method: "POST",
        headers: operatorHeaders(token),
        body: JSON.stringify({
          role, ...(role === "verifier" ? { member_id: verifier?.memberId } : {}), ...(text ? { director_question: text } : {}),
          ...(warning !== null && understood ? { acknowledge_verifier_warning: true } : {}),
        }),
      });
      onSent();
    } catch (error) {
      if (error instanceof ApiHttpError && error.status === 401 && token?.kind === "key") {
        clearStoredToken();
        setResult("The Director key was rejected.");
      } else if (error instanceof ApiHttpError && error.status === 409 && error.code === WARNING_CODE) {
        setWarning(error.message); // not a refusal: the Director decides, and sends again with the box checked
        setUnderstood(false);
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
    <Dialog open={access.allowed} onOpenChange={(open) => { if (!open && !sending) onClose(); }}>
      <DialogContent className={MODAL_SIZES.SM}>
        <DialogHeader>
          <DialogTitle>Ask {target}</DialogTitle>
          <DialogDescription>
            Synth City saves the current snapshot as a version and sends it, with your question, to {target} by Agent
            Mail. The campaign keeps running. The reply shows on this page as judgement, not as a measurement.
          </DialogDescription>
        </DialogHeader>
        {repository && (
          <p className="rounded border p-3 text-sm wrap-anywhere">
            You are viewing {repository}. This ask covers the whole campaign, not {repository}.
          </p>
        )}
        {selectedEvidence !== undefined && (
          <section aria-label={BOTTLENECK_EVIDENCE_LABEL} className="min-w-0 space-y-1 rounded border p-3 text-sm">
            <p className="font-medium">{BOTTLENECK_EVIDENCE_LABEL}</p>
            <p tabIndex={0} className="max-h-32 overflow-y-auto whitespace-pre-wrap wrap-anywhere">{selectedEvidence}</p>
          </section>
        )}
        <div className="space-y-1">
          <Label htmlFor="ask-question">Your question (optional)</Label>
          <Textarea id="ask-question" rows={5} value={question} onChange={(event) => setQuestion(event.target.value)} />
          <p className="text-xs text-muted-foreground">{characters} / {LIMIT}</p>
        </div>
        {warning !== null && (
          <div className="space-y-2 rounded border border-amber-500/60 p-3 text-sm">
            <p className="wrap-anywhere">{warning}</p>
            <label className="flex items-start gap-2">
              <input type="checkbox" className="mt-1" checked={understood} onChange={(event) => setUnderstood(event.target.checked)} />
              <span>I understand that this takes the verifier from review</span>
            </label>
          </div>
        )}
        {blocked && <p role="status" className="rounded border border-amber-500/60 p-3 text-sm">{blocked}</p>}
        {result && result !== blocked && <p role="alert" className="text-sm wrap-anywhere">{result}</p>}
        <DialogFooter>
          {/* While a send runs, the dialog stays: its result (a refusal, an unknown outcome) must show. */}
          <Button variant="outline" disabled={sending} onClick={onClose}>Cancel</Button>
          <Button disabled={sending || locked || blocked !== null || (warning !== null && !understood) || characters > LIMIT} onClick={() => void send()}>Send</Button>
        </DialogFooter>
        {access.allowed && tokenDialog}
      </DialogContent>
    </Dialog>
  );
}
