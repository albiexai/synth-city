import { useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogCancel,
  AlertDialogAction,
} from "@/components/ui/alert-dialog";
import { ApiHttpError } from "@/lib/api";
import { retryGithubWorkItem } from "@/features/agent-teams/api";
import { ReadOnlyNotice } from "@/features/agent-teams/ReadOnlyNotice";
import { useTeamAction } from "@/features/agent-teams/teamActionPermissions";
import {
  clearOperatorToken,
  setOperatorToken,
} from "@/features/agent-teams/operatorAuth";
import type { WorkProjection } from "@/types/factory";
import { markWorkListsDirty } from "../reads";
import { panel } from "./styles";
import { credentialFor, type DirectorCredential, storedCredential } from "@/lib/authHeaders";

export function ProtectedRemedies({
  work,
  refresh,
}: {
  work: WorkProjection;
  refresh: () => Promise<void>;
}) {
  const access = useTeamAction("team_director", work.team?.id);
  const [operation, setOperation] = useState<"retry" | null>(null);
  const [confirmRetry, setConfirmRetry] = useState(false);
  const [token, setToken] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const retry = work.actions.find((action) => action.name === "retry");
  const context = useRef({ generation: 0, active: false, work, refresh });
  const retryConfirmed = useRef(false);
  // A key typed into this page's prompt, kept in memory until a retry sent with it succeeds (#2089, V1 review 1023).
  const typedKey = useRef<string | null>(null);
  const running = useRef(false);
  useLayoutEffect(() => {
    context.current.work = work;
    context.current.refresh = refresh;
  }, [work, refresh]);
  useLayoutEffect(() => {
    const target = context.current;
    target.active = true;
    return () => {
      target.active = false;
      target.generation += 1;
      retryConfirmed.current = false;
      typedKey.current = null;
    };
  }, []);

  async function run(action: "retry", credential: DirectorCredential, typed: boolean) {
    // A typed key is used by one attempt only: dropped on any return or failure, stored only after it succeeded.
    typedKey.current = null;
    const target = context.current;
    if (!target.active || running.current || !access.isAllowed()) return;
    if (action === "retry") {
      if (!retryConfirmed.current) return;
      // Each confirmation permits exactly one mutation, including a denied one.
      retryConfirmed.current = false;
      if (
        target.work.actions.find((a) => a.name === "retry")?.state !== "eligible"
      ) {
        setError("Retry eligibility changed. Refresh and review this work item.");
        setOperation(null);
        return;
      }
    }
    const generation = target.generation;
    const workItemId = target.work.item.id;
    const current = () =>
      context.current.active &&
      context.current.generation === generation &&
      context.current.work.item.id === workItemId;
    running.current = true;
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      if (action === "retry") {
        const response = await retryGithubWorkItem(workItemId, credential);
        // A sent mutation may affect a paused list even after detail navigation.
        markWorkListsDirty();
        // The server accepted the typed key itself, so this tab keeps it (never when the session was sent instead).
        if (typed && credential.kind === "key" && response.id === workItemId) setOperatorToken(credential.token);
        if (!current()) return;
        if (response.id !== workItemId) {
          throw new Error(
            "Retry returned a different work item. Refresh to inspect current state.",
          );
        }
        setResult(
          response.retry_requested_at
          ? `Retry requested; re-dispatch is deferred until the current owner releases the workspace. Dispatch status: ${response.dispatch_status}. ${response.status_note ?? ""}`
          : response.dispatch_status === "pending"
            ? "Retry reset this work item to pending. Synth City has not yet seen a new dispatch."
            : `Retry response status: ${response.dispatch_status}. Synth City has not yet seen a new dispatch. ${response.status_note ?? ""}`,
        );
        await context.current.refresh();
      }
      if (!current()) return;
      setOperation(null);
      setToken("");
    } catch (failure) {
      if (action === "retry") markWorkListsDirty();
      if (!current()) return;
      const message =
        failure instanceof Error ? failure.message : "Action failed";
      // A refused session is not a refused key: the stored key stays, and no key prompt opens (R1).
      if (failure instanceof ApiHttpError && failure.status === 401 && credential.kind === "key") {
        clearOperatorToken();
        setToken("");
        setOperation(action);
      }
      setError(message);
      if (action === "retry") await context.current.refresh();
    } finally {
      running.current = false;
      if (current()) setBusy(false);
    }
  }
  const begin = (action: "retry") => {
    if (!context.current.active || running.current || !access.isAllowed()) return;
    const stored = storedCredential();
    const typed = typedKey.current;
    const credential = stored ?? (typed ? credentialFor(typed) : null);
    if (credential) void run(action, credential, !stored);
    else setOperation(action);
  };
  return (
    <section className={panel}>
      <h3 className="font-semibold">Protected recovery</h3>
      <p>
        Synth City checks again on the server that you may do this. Agent decisions
        and human PR review stay separate.
      </p>
      <div className="flex flex-wrap gap-3">
        <Button
          variant="outline"
          disabled={busy || retry?.state !== "eligible"}
          {...access.aria}
          onClick={() => {
            if (!access.isAllowed()) return;
            retryConfirmed.current = false;
            setError(null);
            setConfirmRetry(true);
          }}
        >
          Retry issue
        </Button>
      </div>
      <ReadOnlyNotice id={access.id} reason={access.reason} addSelfPresetId={access.addSelfPresetId} />
      <p>
        Retry: {retry?.state ?? "unknown"} · required actor{" "}
        {retry?.required_actor ?? "unknown"} ·{" "}
        {(retry?.reason ?? "Eligibility unavailable").replace(/[.\s]+$/, "")}.
        Retrying may reset attempt markers.
      </p>
      {error && <p role="alert">{error}</p>}
      {result && <p role="status">{result}</p>}
      <AlertDialog
        open={confirmRetry && access.allowed}
        onOpenChange={(open) => {
          setConfirmRetry(open);
          // A cancelled confirmation keeps a typed key in memory for this flow, never stored (#2089, revision 6).
          if (!open) retryConfirmed.current = false;
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              Retry issue #{work.item.issue_number}?
            </AlertDialogTitle>
            <AlertDialogDescription>
              Retry can discard prior PR, handoff, and attempt markers. If the
              workspace is still leased, Synth City defers re-dispatch until the current
              owner releases it. Review this work item before continuing. The
              server rechecks current eligibility and authorization.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={busy || retry?.state !== "eligible"}
              onClick={(event) => {
                event.preventDefault();
                if (!context.current.active || running.current || !access.isAllowed()) return;
                retryConfirmed.current = true;
                setConfirmRetry(false);
                begin("retry");
              }}
            >
              Confirm retry
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <Dialog
        open={operation !== null && access.allowed}
        onOpenChange={(open) => {
          if (!open) {
            setOperation(null);
            setToken("");
            retryConfirmed.current = false;
          }
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Director authorization</DialogTitle>
            <DialogDescription>
              Retry this issue using current server eligibility. Attempt markers may
              reset. Uses the Director key that this tab already holds.
            </DialogDescription>
          </DialogHeader>
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              if (
                operation && token.trim() && context.current.active && access.isAllowed() &&
                !running.current
              ) {
                // #2089 (V1 review 1023): the typed key is not stored here. It is kept in memory through the
                // confirmation, and stored only after a retry sent with it succeeds.
                if (operation === "retry" && !retryConfirmed.current) {
                  // A 401 consumed the prior confirmation. Review again before retrying.
                  typedKey.current = token.trim();
                  setOperation(null);
                  setToken("");
                  setConfirmRetry(true);
                } else {
                  void run(operation, credentialFor(token.trim()), true);
                }
              }
            }}
          >
            <label className="grid gap-2">
              Director key
              <input
                autoFocus
                type="password"
                autoComplete="off"
                className="rounded border bg-background p-2"
                value={token}
                onChange={(event) => setToken(event.target.value)}
              />
            </label>
            <Button disabled={busy || !token.trim()}>
              Authorize {operation}
            </Button>
            {error && <p role="alert">{error}</p>}
          </form>
        </DialogContent>
      </Dialog>
    </section>
  );
}
