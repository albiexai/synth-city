import { Link } from "react-router-dom";
import type { WorkProjection } from "@/types/factory";
import { stateLabel } from "../filterHelpers";
import { DependencyReason } from "./DependencyReason";
import { GithubLink } from "./GithubLink";
import { RelativeTime } from "./RelativeTime";
import { EffortUsed, PlanEstimate, PlanRefusalNotice, ScopeEffortLimit } from "./ScopeEffortLimit";
import { anchor } from "./styles";
import { saysDependency, securityReviewSentence, waitingSentence } from "../waitingActor";

const STATE_STYLE: Record<WorkProjection["category"], string> = {
  attention: "border-destructive/60 text-destructive",
  review: "border-amber-500/60 text-amber-800 dark:text-amber-300",
  active: "border-success/60 text-success",
  queued: "border-border text-muted-foreground",
  split: "border-border text-muted-foreground",
  waiting: "border-border text-muted-foreground",
  deferred: "border-border text-muted-foreground",
  finished: "border-border text-muted-foreground",
  unknown: "border-border text-muted-foreground",
};

// "Waiting for" is shown only while the work is not finished and someone is awaited.
function waitingText(work: WorkProjection) {
  if (!work.waiting || work.category === "finished" || work.display_state || saysDependency(work)) return null;
  return waitingSentence(work.waiting);
}

/** The state word of one item (#1905). A held item names the issue that it waits for, as a link. */
export function StateText({ work }: { work: WorkProjection }) {
  const state = work.display_state;
  // The move links to the issue that its own recorded URL names, never to the current scope repository (#1937).
  if (state?.kind === "deferred") {
    if (!state.repository) return <>{stateLabel(work)}</>;
    return (
      <GithubLink identity={state.repository} kind="issues" id={work.item.issue_number}>
        {stateLabel(work)}
      </GithubLink>
    );
  }
  if (state?.kind !== "waiting") return <>{stateLabel(work)}</>;
  return (
    <>
      Waiting for{" "}
      <GithubLink identity={work.repository.github} kind="issues" id={state.dependency_issue_number}>
        #{state.dependency_issue_number}
      </GithubLink>
    </>
  );
}

/** The parts of a split parent, as links, and Ready to end when every part has merged (#1905). */
export function SplitParts({ work }: { work: WorkProjection }) {
  const state = work.display_state;
  if (state?.kind !== "split") return null;
  return (
    <p className="mt-1 flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
      <span>Parts:</span>
      {state.part_issue_numbers.map((number) => (
        <GithubLink key={number} identity={work.repository.github} kind="issues" id={number}>
          #{number}
        </GithubLink>
      ))}
      {state.ready_to_end && <strong className="text-foreground">Ready to end</strong>}
    </p>
  );
}

const ordinals = new Intl.PluralRules("en", { type: "ordinal" });
const suffix: Record<string, string> = { one: "st", two: "nd", few: "rd" };

export function WorkTable({ rows, showOwnerQueue = false }: { rows: WorkProjection[]; showOwnerQueue?: boolean }) {
  return (
    <div data-work-table className="relative overflow-x-auto rounded-lg border">
      <table className="w-full min-w-[720px] table-fixed text-left text-sm">
        <caption className="sr-only">
          Work of the selected teams and watched repositories
        </caption>
        <thead className="bg-muted">
          <tr>
            {[
              ["Issue", "w-[32%]"],
              ["Team", "w-[12%]"],
              ["State", "w-[28%]"],
              ["Owner", "w-[12%]"],
              ["PR", "w-[7%]"],
              ["Updated", "w-[9%]"],
            ].map(([title, width]) => (
              <th key={title} scope="col" className={`px-3 py-2 ${width}`}>
                {title}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((work) => {
            const waiting = waitingText(work);
            const securityReview = securityReviewSentence(work.review_facts);
            const position = showOwnerQueue ? work.owner_queue_position : undefined;
            return (
              <tr key={work.item.id} className="border-t align-top">
                <td className="px-3 py-2">
                  <p
                    className="truncate"
                    title={`#${work.item.issue_number} ${work.item.issue_title} · ${work.repository.display_name}`}
                  >
                    <Link className={anchor} to={`/work/${work.item.id}`}>
                      #{work.item.issue_number} {work.item.issue_title}
                    </Link>{" "}
                    <span className="text-muted-foreground">
                      {work.repository.display_name}
                    </span>
                  </p>
                </td>
                <td className="truncate px-3 py-2" title={work.team.name}>
                  {work.team.name}
                </td>
                <td className="px-3 py-2">
                  <div className="flex min-w-0 items-center gap-2">
                    <span
                      className={`shrink-0 rounded border px-2 text-xs font-medium ${STATE_STYLE[work.category]}`}
                    >
                      <StateText work={work} />
                    </span>
                    {position && (
                      <span className="shrink-0 text-xs font-medium">
                        {position === 1 ? "next" : position + (suffix[ordinals.select(position)] ?? "th")}
                      </span>
                    )}
                    {work.item.required_ci_unreadable && (
                      <span
                        className="shrink-0 rounded border border-amber-500/60 px-2 text-xs font-medium text-amber-800 dark:text-amber-300"
                        title={work.item.required_ci_unreadable.label}
                      >
                        CI unreadable
                      </span>
                    )}
                    {waiting && (
                      <span
                        className="truncate text-xs text-muted-foreground"
                        title={waiting}
                      >
                        {waiting}
                      </span>
                    )}
                  </div>
                  {work.dependencies && <div className="mt-1"><DependencyReason info={work.dependencies} /></div>}
                  {securityReview && <p className="mt-1 text-xs text-muted-foreground">{securityReview}</p>}
                  <SplitParts work={work} />
                  <ScopeEffortLimit minutes={work.item.scope_default_effort_limit_minutes} />
                  <PlanEstimate estimate={work.item.plan_estimate_minutes} limit={work.item.plan_limit_minutes} />
                  <EffortUsed used={work.item.approximate_effort_used_minutes} left={work.item.approximate_effort_left_minutes} />
                  <PlanRefusalNotice refusal={work.item.plan_refusal} />
                </td>
                <td
                  className="truncate px-3 py-2"
                  title={
                    work.owner
                      ? `${work.owner.name} · ${work.owner.provider_label ?? "harness unknown"}`
                      : undefined
                  }
                >
                  {work.owner?.name ?? "Unassigned"}
                </td>
                <td className="px-3 py-2">
                  {work.item.pr_number ? (
                    <GithubLink
                      identity={work.repository.github}
                      kind="pull"
                      id={work.item.pr_number}
                    >
                      #{work.item.pr_number}
                    </GithubLink>
                  ) : (
                    <span className="text-muted-foreground">—</span>
                  )}
                </td>
                <td className="px-3 py-2">
                  <RelativeTime value={work.item.updated_at} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
