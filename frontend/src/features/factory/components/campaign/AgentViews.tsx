import { useId, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { ReadOnlyNotice } from "@/features/agent-teams/ReadOnlyNotice";
import { formatCampaignTime } from "./campaignFormat";
import type { CampaignAsk, CampaignLessons } from "@/types/factory";
import type { ReadState } from "../../reads";
import { anchor } from "../styles";
import { Section } from "./SectionShell";
import type { Verifier } from "../../useVerifiers";
import { BOTTLENECK_EVIDENCE_LABEL, readAskQuestion } from "../../campaignAskEvidence";
import type { AskRole } from "./AskDialog";
import { ASK_ROLE, STALE_NOTICE } from "./campaignFormat";
import { CampaignText } from "./CampaignText";
import type { CampaignAction } from "./CampaignFinish";

// #1475 (#1260 part 2, part 1 of the split): the agents' views of a campaign. One read-only card per asked agent. It lists
// every ask of that agent, newest first (#1575): the Director's questions and the finish lesson requests. Each ask shows its
// reply marked as judgement, whether a newer snapshot version exists (stale), and its lesson. Unknown is never "current".
// A request that the finish or the freeze closed without a reply stays in the list, as closed.
// #1992: this is the one list of the agents' views. A finish reply that the final snapshot froze carries a badge, and a
// frozen view whose ask the live read does not list still has a card, so the record is never lost. Each card shows its
// newest ask; the earlier ones are behind a toggle. Replies and lessons are Markdown.

const RANK = { leader: 0, supervisor: 1, verifier: 2 } as const;
const title = (ask: CampaignAsk) => `${ask.role === "verifier" ? ask.agent_label : ASK_ROLE[ask.role]}'s view`;
const words = (code: string) => code.replaceAll("_", " ");

const newestFirst = (a: CampaignAsk, b: CampaignAsk) => (a.created_at === b.created_at ? b.id - a.id : a.created_at < b.created_at ? 1 : -1);

/** The asks of each agent, newest first. The rows below order the agents: Leader, Supervisor, then verifiers by label. */
function groupAsks(asks: CampaignAsk[]): CampaignAsk[][] {
  const groups = new Map<string, CampaignAsk[]>();
  for (const ask of asks) groups.set(ask.agent_key, [...(groups.get(ask.agent_key) ?? []), ask]);
  return [...groups.values()].map((group) => group.sort(newestFirst));
}

/** A superseded finish request keeps its freeze-time status and any later reply. */
function statusText(ask: CampaignAsk) {
  if (ask.status === "answered") return "Answered";
  if (ask.status === "open") return "Open · waiting for a reply";
  if (ask.kind === "finish") {
    return ask.reply ? "Not answered before the freeze · replied later" : "Not answered before the freeze";
  }
  return ask.reply ? "Closed · replied later" : "Closed without a reply";
}

function Staleness({ ask, finished }: { ask: CampaignAsk; finished: boolean }) {
  if (ask.state === "unknown" || ask.stale === null) {
    return <p>Unknown whether stale{ask.unknown_reason && ` · ${words(ask.unknown_reason)}`}</p>;
  }
  if (!ask.stale) return <p>Current</p>;
  // #2114: the freeze writes a final version over a pin to the staged one. On a finished campaign, a final snapshot with
  // the same numbers is not a stale view. Changed or uncomparable numbers keep the banner.
  if (finished && ask.metrics_unchanged === true) return <p>Current · the final snapshot has the same numbers</p>;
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

const KIND = { director: "Your question", finish: "Finish lesson" } as const;
type FrozenView = CampaignLessons["views"][number];
const FROZEN = "Frozen in the final snapshot";
const Badge = ({ children }: { children: ReactNode }) => <span className="rounded border px-2 text-xs">{children}</span>;

function AskBlock({ ask, frozen = false, finished = false }: { ask: CampaignAsk; frozen?: boolean; finished?: boolean }) {
  const { evidence, question } = readAskQuestion(ask.director_question);
  return (
    <div className="min-w-0 space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <span className="rounded border px-2 text-xs font-medium">{KIND[ask.kind ?? "director"]}</span>
        <Badge>{statusText(ask)}</Badge>
        {ask.reply && <Badge>Judgement</Badge>}
        {frozen && <Badge>{FROZEN}</Badge>}
      </div>
      <p className="text-muted-foreground wrap-anywhere">
        Asked {formatCampaignTime(ask.created_at)} · pinned to{" "}
        <Link className={anchor} to={ask.page_link}>snapshot version {ask.referenced_version}</Link>
      </p>
      {evidence !== null && (
        <section aria-label={BOTTLENECK_EVIDENCE_LABEL} className="min-w-0 space-y-1 rounded border-l-2 pl-2">
          <p className="font-medium">{BOTTLENECK_EVIDENCE_LABEL}</p>
          <p className="whitespace-pre-wrap wrap-anywhere">{evidence}</p>
        </section>
      )}
      <div className="text-muted-foreground"><Staleness ask={ask} finished={finished} /></div>
      {ask.role_question && (
        <p className="whitespace-pre-wrap wrap-anywhere"><span className="font-medium">Question: </span>{ask.role_question}</p>
      )}
      {question && (
        <p className="whitespace-pre-wrap wrap-anywhere"><span className="font-medium">Director's question: </span>{question}</p>
      )}
      {ask.reply && (
        <div className="space-y-1">
          <CampaignText text={ask.reply.body} />
          <p className="text-xs text-muted-foreground">Replied {formatCampaignTime(ask.reply.created_at)}</p>
        </div>
      )}
      {ask.lesson && (
        <div className="space-y-1 rounded border-l-2 pl-2">
          <p><strong>Lesson recorded</strong> <span className="text-xs text-muted-foreground">{formatCampaignTime(ask.lesson.created_at)}</span></p>
          <CampaignText text={ask.lesson.text} />
        </div>
      )}
    </div>
  );
}

/** One agent: its newest ask, then the earlier ones behind a toggle. The buttons belong to the newest ask. */
function Card({ asks, frozen, finished, action }: { asks: CampaignAsk[]; frozen: Set<number>; finished: boolean; action?: ReactNode }) {
  const [newest, ...earlier] = asks;
  const [showEarlier, setShowEarlier] = useState(false);
  const id = useId();
  const count = `${earlier.length} earlier ${earlier.length === 1 ? "ask" : "asks"}`;
  return (
    <article aria-label={title(newest)} className="min-w-0 space-y-3 border-t pt-3 text-sm">
      <h4 className="font-medium wrap-anywhere">{title(newest)}</h4>
      <AskBlock ask={newest} frozen={frozen.has(newest.id)} finished={finished} />
      {earlier.length > 0 && (
        <>
          <Button variant="outline" size="sm" className="min-h-11" aria-expanded={showEarlier} aria-controls={id} onClick={() => setShowEarlier(!showEarlier)}>
            {showEarlier ? `Hide ${count}` : `Show ${count}`}
          </Button>
          <div id={id} hidden={!showEarlier} className="space-y-3">
            {earlier.map((ask) => <div key={ask.id} className="min-w-0 border-t pt-3"><AskBlock ask={ask} frozen={frozen.has(ask.id)} finished={finished} /></div>)}
          </div>
        </>
      )}
      {action}
    </article>
  );
}

/** A frozen view whose ask the live read does not list: read-only, from the final snapshot. Like a listed ask, it carries
 * the badge only for a reply that the freeze kept; a view that was not received stays visible without it. */
function FrozenCard({ view }: { view: FrozenView }) {
  const who = view.role === "verifier" ? view.agent_label : ASK_ROLE[view.role];
  return (
    <article aria-label={`${who}'s frozen view`} className="min-w-0 space-y-2 border-t pt-3 text-sm">
      <h4 className="font-medium wrap-anywhere">{who}'s view</h4>
      <div className="flex flex-wrap items-center gap-2">
        <span className="rounded border px-2 text-xs font-medium">{KIND.finish}</span>
        {view.status === "received" && <Badge>{FROZEN}</Badge>}
      </div>
      {view.status === "not_received" ? <p>Not received</p> : view.body ? <CampaignText text={view.body} /> : <p>View text unavailable.</p>}
    </article>
  );
}

// #1535, #1536: the Ask of one agent. One open request per agent, so an open ask waits for its reply.
function AskButton({ ask, name, onClick, access }: { ask?: CampaignAsk; name: string; onClick: () => void; access?: CampaignAction }) {
  // A long display name wraps inside the button, and the button stays inside its card.
  const fit = "h-auto min-h-11 max-w-full whitespace-normal wrap-anywhere text-left";
  if (ask?.status === "open") return <Button variant="outline" size="sm" className={fit} disabled>Waiting for the reply</Button>;
  return <Button variant="outline" size="sm" className={fit} onClick={onClick} {...access?.aria}>Ask {name}{ask ? " again" : ""}</Button>;
}

// #1537: a lesson is recorded once, from an answered ask of any role.
function LessonButton({ ask, onLesson, access }: { ask: CampaignAsk; onLesson: (ask: CampaignAsk) => void; access?: CampaignAction }) {
  if (ask.status !== "answered" || !ask.reply || ask.lesson) return null;
  return <Button variant="outline" size="sm" className="min-h-11" onClick={() => onLesson(ask)} {...access?.aria}>Record a lesson…</Button>;
}

type Row = { rank: number; label: string; ask?: CampaignAsk; asks?: CampaignAsk[]; role: AskRole; verifier?: Verifier; view?: FrozenView }; // ask: the newest

export function AgentViews({ state, onRetry, wholeCampaign, onAsk, onLesson, access, supervisor = false, verifiers = [], frozen = [], finished = false }: {
  state: ReadState<unknown>; onRetry: () => void; wholeCampaign: boolean; onAsk?: (role: AskRole, verifier?: Verifier) => void;
  onLesson?: (ask: CampaignAsk) => void; supervisor?: boolean; verifiers?: Verifier[];
  access?: CampaignAction;
  frozen?: FrozenView[]; // the final snapshot's finish views (#1992), on a frozen whole-campaign page
  finished?: boolean; // #2114: the page shows the final snapshot of a finished campaign
}) {
  const asks = Array.isArray(state.data) ? (state.data as CampaignAsk[]) : null;
  // The badge marks a reply that the freeze kept: a received view whose request is the ask.
  const frozenReplies = new Set(frozen.filter((view) => view.status === "received").map((view) => view.request_id));
  const unlisted = frozen.filter((view) => !(asks ?? []).some((ask) => ask.id === view.request_id));
  const frozenRows = unlisted.map((view): Row => ({ rank: RANK[view.role], label: view.agent_label, role: view.role, view }));
  // With Ask on, an agent that was not asked yet has a row too. Without it, an empty list says that nothing is available.
  // Design section 6: the Supervisor only for a team with a binding. A verifier only while the roster lists it. A card of an asked verifier stays readable either way.
  const rows: Row[] = asks === null ? [] : [
    ...groupAsks(asks).map(([ask, ...older]): Row => ({ rank: RANK[ask.role], label: ask.agent_label, ask, asks: [ask, ...older], role: ask.role,
      verifier: ask.role === "verifier" ? verifiers?.find((v) => `member:${v.memberId}` === ask.agent_key) : undefined })),
    ...(onAsk ? (["leader", "supervisor"] as const).filter((role) => (role === "leader" || supervisor) && !asks.some((ask) => ask.role === role))
      .map((role): Row => ({ rank: RANK[role], label: "", role })) : []),
    ...(onAsk ? verifiers.filter((v) => !asks.some((ask) => ask.agent_key === `member:${v.memberId}`))
      .map((v): Row => ({ rank: RANK.verifier, label: v.label, role: "verifier", verifier: v })) : []),
    ...frozenRows,
  ].sort((a, b) => a.rank - b.rank || a.label.localeCompare(b.label));
  const grid = (list: Row[]) => (
    <div className="grid min-w-0 gap-3 md:grid-cols-2">
      {list.map(({ ask, asks: agentAsks, role, verifier, view }) => {
        if (view) return <FrozenCard key={`frozen:${view.request_id}`} view={view} />;
        const who = role === "verifier" ? verifier?.label : ASK_ROLE[role];
        const name = role === "verifier" ? verifier?.label : `the ${ASK_ROLE[role]}`;
        const action = onAsk && name && (role !== "supervisor" || supervisor)
          ? <AskButton ask={ask} name={name} access={access} onClick={() => onAsk(role, verifier)} /> : undefined;
        const lesson = ask && onLesson ? <LessonButton ask={ask} access={access} onLesson={onLesson} /> : undefined;
        return ask ? <Card key={ask.agent_key} asks={agentAsks ?? [ask]} frozen={frozenReplies} finished={finished} action={action || lesson ? <div className="flex flex-wrap gap-2">{action}{lesson}</div> : undefined} /> : (
          <article key={`${role}:${verifier?.memberId ?? ""}`} aria-label={`${who}'s view`} className="min-w-0 space-y-2 border-t pt-3 text-sm">
            <h4 className="font-medium wrap-anywhere">{who}'s view</h4>
            <p className="text-muted-foreground">Not asked yet</p>
            {action}
          </article>
        );
      })}
    </div>
  );
  return (
    <Section id="agents-views" title="Agents' views" surface="detail" summary={asks === null ? undefined : `${asks.length} ${asks.length === 1 ? "ask" : "asks"}`}>
      {wholeCampaign && <p className="text-sm text-muted-foreground">Asks cover the whole campaign, not the chosen repository.</p>}
      {access && (onAsk || onLesson) && <ReadOnlyNotice id={access.id} reason={access.reason} addSelfPresetId={access.addSelfPresetId} />}
      {asks === null ? (
        state.data === null && !state.error ? (
          <p role="status" className="text-sm text-muted-foreground">Reading the asks…</p>
        ) : (
          <p className="flex flex-wrap items-center gap-2 text-sm">
            <span>Unknown · the asks could not be read.</span>
            <Button variant="outline" size="sm" aria-label="Retry reading the agents' views" onClick={onRetry}>Retry</Button>
          </p>
        )
      ) : null}
      {asks === null ? (frozenRows.length > 0 && grid(frozenRows)) : (
        <>
          {state.error && (
            <p className="flex flex-wrap items-center gap-2 text-sm">
              <span>The latest read of the asks failed. Showing the earlier read.</span>
              <Button variant="outline" size="sm" aria-label="Retry reading the agents' views" onClick={onRetry}>Retry</Button>
            </p>
          )}
          {rows.length === 0 ? (
            <p className="text-sm text-muted-foreground">No asks are available to display.</p>
          ) : grid(rows)}
        </>
      )}
    </Section>
  );
}
