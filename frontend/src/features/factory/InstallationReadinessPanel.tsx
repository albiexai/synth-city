import { useId, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { Badge } from "@/components/ui/badge";
import { Button, buttonVariants } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import type { CacheState } from "@/features/installation/types";
import { formatServerTime } from "@/lib/serverTime";

type ReadinessEntry = {
  code: string;
  state: "fail" | "warn" | "unknown";
  summary: string;
  checked_at: string | null;
};

export type WarningAcknowledgement = {
  code: string;
  acknowledged: boolean;
  acknowledged_by: string | null;
  acknowledged_at: string | null;
  reason: string | null;
};

type ReadinessWarning = ReadinessEntry & WarningAcknowledgement;

export type InstallationAdvisories = {
  cache_state: CacheState;
  would_block: ReadinessEntry[];
  warnings: ReadinessWarning[];
};

const cacheNotice: Partial<Record<CacheState, string>> = {
  stale: "Installation check results are stale.",
  warming_up: "Installation checks are warming up.",
  never_stored: "Installation checks have no saved results yet.",
};
const rowClass = "flex flex-wrap items-start justify-between gap-2 p-3";

function CheckDetails({ entry, label }: { entry: ReadinessEntry; label: "Would block" | "Unknown" | "Warning" }) {
  // #2249: a 20rem basis makes the row wrap when the details and the link do not fit together, so on a phone the
  // details take the full row and the link sits below them.
  return <div className="min-w-0 flex-1 basis-80 space-y-1">
    <div className="flex flex-wrap items-baseline gap-2">
      <Badge variant="outline" className={label === "Would block" ? "border-destructive/40 text-destructive"
        : label === "Warning" ? "border-warning bg-warning/20 text-foreground" : "text-muted-foreground"}>{label}</Badge>
      <p className="min-w-0 break-words text-sm font-medium">{entry.summary}</p>
    </div>
    <p className="break-words text-xs text-muted-foreground">
      <code>{entry.code}</code>
      {entry.checked_at ? <> · Checked <time dateTime={entry.checked_at}>{formatServerTime(entry.checked_at)}</time></> : null}
    </p>
  </div>;
}

function AcknowledgedWarning({ warning }: { warning: ReadinessWarning }) {
  return <div className="min-w-0 max-w-xs space-y-1 break-words text-sm text-muted-foreground">
    <p>Acknowledged{warning.acknowledged_by && ` by ${warning.acknowledged_by}`}
      {warning.acknowledged_at && <> · <time dateTime={warning.acknowledged_at}>
        {formatServerTime(warning.acknowledged_at, { timeStyle: "short", timeZone: "UTC" })} UTC
      </time></>}
    </p>
    {warning.reason && <blockquote className="whitespace-pre-wrap">{warning.reason}</blockquote>}
    <p className="text-xs">{warning.code === "services.backup_age"
      ? "Lapses when a new backup is taken." : "Lapses when the check changes."}</p>
  </div>;
}

export function InstallationReadinessPanel({ advisories, canAcknowledge, busy, onAcknowledge }: {
  advisories: InstallationAdvisories;
  canAcknowledge: boolean;
  busy: boolean;
  onAcknowledge: (code: string, reason: string) => Promise<void>;
}) {
  const headingId = useId();
  const [form, setForm] = useState<{ code: string; reason: string } | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submitting = useRef(false);
  const wouldBlock = advisories.would_block.filter((entry) => entry.state === "fail");
  const unknown = [...advisories.would_block, ...advisories.warnings].filter((entry) => entry.state === "unknown");
  const warnings = advisories.warnings.filter((entry) => entry.state !== "unknown");
  const hasUnacknowledged = warnings.some((warning) => !warning.acknowledged);
  const actionsDisabled = busy || pending || !canAcknowledge;
  const reason = form?.reason.trim() ?? "";
  const validReason = reason.length > 0 && Array.from(reason).length <= 500;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!form || actionsDisabled || submitting.current || !validReason) return;
    submitting.current = true;
    setPending(true);
    setError(null);
    try {
      await onAcknowledge(form.code, reason);
      setForm(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "The warning could not be acknowledged.");
    } finally {
      submitting.current = false;
      setPending(false);
    }
  }

  return <div className="space-y-3">
    {cacheNotice[advisories.cache_state] && <p role="status" className="text-sm text-muted-foreground">
      {cacheNotice[advisories.cache_state]}
    </p>}
    {wouldBlock.length > 0 && <section className="rounded border" aria-labelledby={`${headingId}-advisory`}>
      <div className="flex flex-wrap items-baseline justify-between gap-2 border-b p-3">
        <h5 id={`${headingId}-advisory`} className="font-medium">Installation checks that would block</h5>
        <p className="text-xs text-muted-foreground">Shown only. These checks are advisory in 4.5.</p>
      </div>
      <ul className="divide-y">
        {wouldBlock.map((entry) => <li key={entry.code} className={rowClass}>
          <CheckDetails entry={entry} label="Would block" />
          <Link className={buttonVariants({ variant: "outline", size: "sm" })} to="/installation">
            Open fix on Installation
          </Link>
        </li>)}
      </ul>
    </section>}
    {unknown.length > 0 && <section className="rounded border" aria-labelledby={`${headingId}-unknown`}>
      <h5 id={`${headingId}-unknown`} className="border-b p-3 font-medium">Unknown checks</h5>
      <ul className="divide-y">
        {unknown.map((entry) => <li key={entry.code} className={rowClass}>
          <CheckDetails entry={entry} label="Unknown" />
          {entry.checked_at === null && <Link className="text-sm underline" to="/installation">
            Open Installation and select Check now
          </Link>}
        </li>)}
      </ul>
    </section>}
    {warnings.length > 0 && <section className="rounded border" aria-labelledby={`${headingId}-warnings`}>
      <div className="space-y-1 border-b p-3">
        <h5 id={`${headingId}-warnings`} className="font-medium">Warnings</h5>
        {!canAcknowledge && hasUnacknowledged && <p className="text-sm text-muted-foreground">
          Only a Director of this team can acknowledge warnings.
        </p>}
      </div>
      <ul className="divide-y">
        {warnings.map((warning) => <li key={warning.code}>
          <div className={rowClass}>
            <CheckDetails entry={warning} label="Warning" />
            {warning.acknowledged ? <AcknowledgedWarning warning={warning} />
              : form?.code !== warning.code && <Button
                type="button" size="sm" variant="outline" disabled={actionsDisabled}
                aria-label={`Acknowledge ${warning.summary}`}
                onClick={() => { setError(null); setForm({ code: warning.code, reason: "" }); }}
              >Acknowledge…</Button>}
          </div>
          {form?.code === warning.code && !warning.acknowledged && <form
            aria-label={`Acknowledge ${warning.summary}`} className="space-y-2 bg-muted/50 p-3" onSubmit={(event) => void submit(event)}
          >
            <label className="block space-y-1 text-sm font-medium">
              Why is this acceptable? The reason is kept in the audit log.
              <Textarea rows={2} value={form.reason} required disabled={actionsDisabled}
                onChange={(event) => setForm({ code: warning.code, reason: event.target.value })} />
            </label>
            <p className="text-xs text-muted-foreground">Enter 1 to 500 characters.</p>
            {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
            <div className="flex flex-wrap justify-end gap-2">
              <Button type="button" size="sm" variant="outline" disabled={pending}
                onClick={() => { setError(null); setForm(null); }}>Cancel</Button>
              <Button type="submit" size="sm" disabled={actionsDisabled || !validReason}>
                {pending ? "Acknowledging…" : "Acknowledge"}
              </Button>
            </div>
          </form>}
        </li>)}
      </ul>
    </section>}
  </div>;
}
