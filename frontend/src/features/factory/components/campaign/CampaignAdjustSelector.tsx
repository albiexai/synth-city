import { useId, useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { operatorHeaders } from "@/features/agent-teams/api";
import { useOperatorTokenFlow } from "@/features/agent-teams/useOperatorTokenFlow";
import { ApiHttpError, apiClient } from "@/lib/api";
import type { DirectorCredential } from "@/lib/authHeaders";
import { MODAL_SIZES } from "@/lib/constants";
import { supersedeCampaignReads } from "../../reads";
import { directorFailure, type CampaignAction } from "./CampaignFinish";

export function CampaignAdjustSelector({ campaignId, selector, onChanged, action }: {
  campaignId: number;
  selector: string;
  onChanged: () => void;
  action: CampaignAction;
}) {
  const { requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow("to correct a campaign selector");
  const [expected, setExpected] = useState<string | null>(null);
  const [value, setValue] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [stale, setStale] = useState(false);
  const [busy, setBusy] = useState(false);
  const working = useRef(false);
  const hint = useId();
  const proposed = value.trim();
  const canSubmit = proposed.length > 0 && proposed !== expected && confirmation === "CORRECT";

  function show() {
    if (!action.isAllowed()) return;
    setExpected(selector);
    setValue(selector);
    setConfirmation("");
    setError(null);
    setStale(false);
  }

  function reload() {
    setExpected(null);
    supersedeCampaignReads();
    onChanged();
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (expected === null || stale || !canSubmit || working.current || !action.isAllowed()) return;
    working.current = true;
    setBusy(true);
    setError(null);
    let token: DirectorCredential | null = null;
    try {
      token = await requestToken();
      if (!token || !action.isAllowed()) return;
      await apiClient(`agent-teams/campaigns/${campaignId}/selector`, {
        method: "PATCH",
        headers: operatorHeaders(token),
        body: JSON.stringify({ selector: proposed, expected_selector: expected, confirm: confirmation }),
      });
      reload();
    } catch (cause) {
      if (cause instanceof ApiHttpError && cause.message === "campaign_selector_invalid") {
        setError("Enter a valid milestone or label selector with up to one label exclusion.");
      } else if (cause instanceof ApiHttpError && ["campaign_selector_changed", "campaign_not_active"].includes(cause.message)) {
        setStale(true);
        setError("The campaign changed since this dialog opened. Reload to see its current selector and status.");
      } else {
        setError(directorFailure(cause, { write: true, action: "Correct selector", retry: "correcting",
          clearStoredToken, onRefresh: onChanged, credential: token }));
      }
    } finally {
      working.current = false;
      setBusy(false);
    }
  }

  return (
    <>
      <Button variant="outline" size="sm" className="min-h-11" type="button" onClick={show} {...action.aria}>
        Correct selector
      </Button>
      <Dialog open={expected !== null && action.allowed} onOpenChange={(open) => { if (!open && !busy) setExpected(null); }}>
        <DialogContent className={MODAL_SIZES.SM}>
          <DialogHeader>
            <DialogTitle>Correct the campaign selector</DialogTitle>
            <DialogDescription>Current selector is <code>{expected}</code>. This changes which issues the active campaign counts.</DialogDescription>
          </DialogHeader>
          <form className="space-y-3" onSubmit={(event) => void submit(event)}>
            <div className="grid gap-1 text-sm">
              <label className="grid gap-1">
                New selector
                <Input value={value} onChange={(event) => setValue(event.target.value)} aria-describedby={hint} />
              </label>
              <p id={hint} className="text-muted-foreground">For example, <code>milestone:v4.6 -label:clients</code>.</p>
            </div>
            <label className="grid gap-1 text-sm">
              Type CORRECT to confirm
              <Input value={confirmation} onChange={(event) => setConfirmation(event.target.value)} autoComplete="off" />
            </label>
            {error && <p role="alert" className="text-sm wrap-anywhere">{error}</p>}
            <DialogFooter>
              <Button type="button" variant="outline" disabled={busy} onClick={() => setExpected(null)}>Cancel</Button>
              {stale
                ? <Button type="button" onClick={reload}>Reload</Button>
                : <Button type="submit" disabled={!canSubmit || busy}>Save selector</Button>}
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      {action.allowed && tokenDialog}
    </>
  );
}
