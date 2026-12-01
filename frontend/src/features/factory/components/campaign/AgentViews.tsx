import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { formatServerTime } from "@/lib/serverTime";
import type { CampaignAsk } from "@/types/factory";
import type { ReadState } from "../../reads";
import { anchor, panel } from "../styles";
import type { Verifier } from "../../useVerifiers";
import { BOTTLENECK_EVIDENCE_LABEL, readAskQuestion } from "../../campaignAskEvidence";
import type { AskRole } from "./AskDialog";
import { STALE_NOTICE } from "./campaignFormat";

// #1475 (#1260 part 2, part 1 of the split): the agents' views of a campaign. One read-only card per asked agent shows
// its latest ask, its reply marked as judgement, whether a newer snapshot version exists (stale), and its lesson. Unknown is never
// "current". The list holds only the
// asks that the read returned: a request that a finished campaign sealed unanswered is not in it (its outcome is in Lessons).

const RANK = { leader: 0, supervisor: 1, verifier: 2 } as const;
const title = (ask: CampaignAsk) =>
  ask.role === "leader" ? "Leader's view" : ask.role === "supervisor" ? "Supervisor's view" : `${ask.agent_label}'s view`;
const NAME = { leader: "Leader", supervisor: "Supervisor" } as const;
const words = (code: string) => code.replaceAll("_", " ");

/** The latest ask of each agent, ordered Leader, Supervisor, then verifiers by label. */
function latestAsks(asks: CampaignAsk[]): CampaignAsk[] {
  const latest = new Map<string, CampaignAsk>();
  for (const ask of asks) {
    const kept = latest.get(ask.agent_key);
    if (!kept || ask.created_at > kept.created_at || (ask.created_at === kept.created_at && ask.id > kept.id)) latest.set(ask.agent_key, ask);
  }
  return [...latest.values()].sort((a, b) => RANK[a.role] - RANK[b.role] || a.agent_label.localeCompare(b.agent_label));
}

function Staleness({ ask }: { ask: CampaignAsk }) {
  if (ask.state === "unknown" || ask.stale === null) {
    return <p>Unknown whether stale{ask.unknown_reason && ` · ${words(ask.unknown_reason)}`}</p>;
  }
  if (!ask.stale) return <p>Current</p>;
  // Stale means that a newer snapshot version exists. Whether its numbers differ is a separate, recorded result:
  // true (unchanged), false (changed) or null (the versions could not be compared).
  const compared = ask.metrics_unchanged === true ? "The recorded numbers are unchanged."
    : ask.metrics_unchanged === false ? "The recorded numbers have changed." : "The recorded numbers could not be compared.";
  return (
    <p>
      <strong>{STALE_NOTICE}</strong> {compared}
    </p>
  );
}

function Card({ ask, action }: { ask: CampaignAsk; action?: ReactNode }) {
  const { evidence, question } = readAskQuestion(ask.director_question);
  return (
    <article aria-label={title(ask)} className="min-w-0 space-y-2 rounded border p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <h5 className="font-medium wrap-anywhere">{title(ask)}</h5>
        <span className="rounded border px-2 text-xs">{ask.status === "answered" ? "Answered" : "Open · waiting for a reply"}</span>
        {ask.reply && <span className="rounded border px-2 text-xs">Judgement</span>}
      </div>
      <p className="text-muted-foreground wrap-anywhere">
        Asked {formatServerTime(ask.created_at)} · pinned to{" "}
        <Link className={anchor} to={ask.page_link}>snapshot version {ask.referenced_version}</Link>
      </p>
      {evidence !== null && (
        <section aria-label={BOTTLENECK_EVIDENCE_LABEL} className="min-w-0 space-y-1 rounded border-l-2 pl-2">
          <p className="font-medium">{BOTTLENECK_EVIDENCE_LABEL}</p>
          <p className="whitespace-pre-wrap wrap-anywhere">{evidence}</p>
        </section>
      )}
      <div className="text-muted-foreground"><Staleness ask={ask} /></div>
      {question && (
        <p className="whitespace-pre-wrap wrap-anywhere"><span className="font-medium">Director's question: </span>{question}</p>
      )}
      {ask.reply && (
        <div className="space-y-1">
          <p className="whitespace-pre-wrap wrap-anywhere">{ask.reply.body}</p>
          <p className="text-xs text-muted-foreground">Replied {formatServerTime(ask.reply.created_at)}</p>
        </div>
      )}
      {ask.lesson && (
        <div className="space-y-1 rounded border-l-2 pl-2">
          <p><strong>Lesson recorded</strong> <span className="text-xs text-muted-foreground">{formatServerTime(ask.lesson.created_at)}</span></p>
          <p className="whitespace-pre-wrap wrap-anywhere">{ask.lesson.text}</p>
        </div>
      )}
      {action}
    </article>
  );
}

// #1535, #1536: the Ask of one agent. One open request per agent, so an open ask waits for its reply.
function AskButton({ ask, name, onClick }: { ask?: CampaignAsk; name: string; onClick: () => void }) {
  // A long display name wraps inside the button, and the button stays inside its card.
  const fit = "h-auto min-h-11 max-w-full whitespace-normal wrap-anywhere text-left";
  if (ask?.status === "open") return <Button variant="outline" size="sm" className={fit} disabled>Waiting for the reply</Button>;
  return <Button variant="outline" size="sm" className={fit} onClick={onClick}>Ask {name}{ask ? " again" : ""}</Button>;
}

// #1537: a lesson is recorded once, from an answered ask of any role.
function LessonButton({ ask, onLesson }: { ask: CampaignAsk; onLesson: (ask: CampaignAsk) => void }) {
  if (ask.status !== "answered" || !ask.reply || ask.lesson) return null;
  return <Button variant="outline" size="sm" className="min-h-11" onClick={() => onLesson(ask)}>Record a lesson…</Button>;
}

type Row = { rank: number; label: string; ask?: CampaignAsk; role: AskRole; verifier?: Verifier };

export function AgentViews({ state, onRetry, wholeCampaign, onAsk, onLesson, supervisor = false, verifiers = [] }: {
  state: ReadState<unknown>; onRetry: () => void; wholeCampaign: boolean; onAsk?: (role: AskRole, verifier?: Verifier) => void;
  onLesson?: (ask: CampaignAsk) => void; supervisor?: boolean; verifiers?: Verifier[];
}) {
  const asks = Array.isArray(state.data) ? (state.data as CampaignAsk[]) : null;
  // With Ask on, an agent that was not asked yet has a row too. Without it, an empty list says that nothing is available.
  // Design section 6: the Supervisor only for a team with a binding. A verifier only while the roster lists it. A card of an asked verifier stays readable either way.
  const rows: Row[] = asks === null ? [] : [
    ...latestAsks(asks).map((ask): Row => ({ rank: RANK[ask.role], label: ask.agent_label, ask, role: ask.role,
      verifier: ask.role === "verifier" ? verifiers?.find((v) => `member:${v.memberId}` === ask.agent_key) : undefined })),
    ...(onAsk ? (["leader", "supervisor"] as const).filter((role) => (role === "leader" || supervisor) && !asks.some((ask) => ask.role === role))
      .map((role): Row => ({ rank: RANK[role], label: "", role })) : []),
    ...(onAsk ? verifiers.filter((v) => !asks.some((ask) => ask.agent_key === `member:${v.memberId}`))
      .map((v): Row => ({ rank: RANK.verifier, label: v.label, role: "verifier", verifier: v })) : []),
  ].sort((a, b) => a.rank - b.rank || a.label.localeCompare(b.label));
  return (
    <section aria-labelledby="agents-views" className={`${panel} min-w-0 space-y-3`}>
      <h4 id="agents-views" className="font-semibold">Agents' views</h4>
      {wholeCampaign && <p className="text-sm text-muted-foreground">Asks cover the whole campaign, not the chosen repository.</p>}
      {asks === null ? (
        state.data === null && !state.error ? (
          <p role="status" className="text-sm text-muted-foreground">Reading the asks…</p>
        ) : (
          <p className="flex flex-wrap items-center gap-2 text-sm">
            <span>Unknown · the asks could not be read.</span>
            <Button variant="outline" size="sm" aria-label="Retry reading the agents' views" onClick={onRetry}>Retry</Button>
          </p>
        )
      ) : (
        <>
          {state.error && (
            <p className="flex flex-wrap items-center gap-2 text-sm">
              <span>The latest read of the asks failed. Showing the earlier read.</span>
              <Button variant="outline" size="sm" aria-label="Retry reading the agents' views" onClick={onRetry}>Retry</Button>
            </p>
          )}
          {rows.length === 0 ? (
            <p className="text-sm text-muted-foreground">No asks are available to display.</p>
          ) : (
            <div className="grid min-w-0 gap-3 md:grid-cols-2">
              {rows.map(({ ask, role, verifier }) => {
                const who = role === "verifier" ? verifier?.label : NAME[role];
                const name = role === "verifier" ? verifier?.label : `the ${NAME[role]}`;
                const action = onAsk && name && (role !== "supervisor" || supervisor)
                  ? <AskButton ask={ask} name={name} onClick={() => onAsk(role, verifier)} /> : undefined;
                const lesson = ask && onLesson ? <LessonButton ask={ask} onLesson={onLesson} /> : undefined;
                return ask ? <Card key={ask.agent_key} ask={ask} action={action || lesson ? <div className="flex flex-wrap gap-2">{action}{lesson}</div> : undefined} /> : (
                  <article key={`${role}:${verifier?.memberId ?? ""}`} aria-label={`${who}'s view`} className="min-w-0 space-y-2 rounded border p-3 text-sm">
                    <h5 className="font-medium wrap-anywhere">{who}'s view</h5>
                    <p className="text-muted-foreground">Not asked yet</p>
                    {action}
                  </article>
                );
              })}
            </div>
          )}
        </>
      )}
    </section>
  );
}
