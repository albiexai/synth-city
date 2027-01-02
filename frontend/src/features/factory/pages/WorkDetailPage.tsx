import { Link, useParams, useSearchParams } from "react-router-dom";
import type { WorkDetailResponse } from "@/types/factory";
import { WorkItemPanel } from "@/features/agent-teams/WorkItemPanel";
import { ContextLinks } from "../components/ContextLinks";
import { DependencyReason } from "../components/DependencyReason";
import { GithubLink } from "../components/GithubLink";
import { ProtectedRemedies } from "../components/ProtectedRemedies";
import { RequiredCiNotice } from "../components/RequiredCiNotice";
import { ReadStatus } from "../components/ReadStatus";
import { EffortUsed, PlanEstimate, PlanRefusalNotice, ScopeEffortLimit } from "../components/ScopeEffortLimit";
import { anchor, panel } from "../components/styles";
import { Time } from "../components/Time";
import { SplitParts, StateText } from "../components/WorkTable";
import { factoryQuery, isCampaignId } from "../filterHelpers";
import { useObservation } from "../reads";
import { ownerSessionEvidence, useNow } from "../sessionEvidence";
import { saysDependency, securityReviewSentence, waitingSentence } from "../waitingActor";

export function WorkDetailPage() {
  const { workItemId } = useParams();
  const [params] = useSearchParams();
  const back = isCampaignId(params.get("campaign_id")) ? `/work?${factoryQuery(params, true)}` : "/work";
  const state = useObservation<WorkDetailResponse>(
    `factory/work-items/${encodeURIComponent(workItemId ?? "")}`,
  );
  const w = state.data?.work_item;
  const securityReview = securityReviewSentence(w?.review_facts);
  const comparison = state.data?.initial_path_comparison;
  const now = useNow();
  const title = w ? `#${w.item.issue_number} ${w.item.issue_title}` : null;
  return (
    <section className="space-y-5">
      <nav aria-label="Breadcrumb" className="flex flex-wrap gap-2 text-sm">
        <Link className={anchor} to={back}>
          Work
        </Link>
        {/* The heading below shows the title; the trail names it for screen readers only. */}
        {title && <span className="sr-only" aria-current="page">{title}</span>}
      </nav>
      <h2 className="text-2xl font-semibold">{title ?? "Work item"}</h2>
      <ReadStatus
        state={state}
        back={{ to: back, label: "Back to Work" }}
        missing="work item"
      />
      {w && (
        <>
          <article className={panel}>
            <p>
              <strong><StateText work={w} /></strong>
              {w.item.pr_number ? ` · PR #${w.item.pr_number}` : ""} ·{" "}
              {w.repository.display_name} · {w.team.name} ·{" "}
              {w.owner
                ? `${w.owner.name} (${w.owner.provider_label ?? "harness unknown"})`
                : "Unassigned"}
            </p>
            <ScopeEffortLimit minutes={w.item.scope_default_effort_limit_minutes} />
            <PlanEstimate estimate={w.item.plan_estimate_minutes} limit={w.item.plan_limit_minutes} />
            <EffortUsed used={w.item.approximate_effort_used_minutes} left={w.item.approximate_effort_left_minutes} />
            <PlanRefusalNotice refusal={w.item.plan_refusal} />
            <SplitParts work={w} />
            {w.waiting && !w.display_state && !saysDependency(w) && (
              <p>{waitingSentence(w.waiting)}</p>
            )}
            {w.dependencies && <DependencyReason info={w.dependencies} all />}
            {securityReview && <p>{securityReview}</p>}
            {w.item.dispatch_status === "completed" && (
              <p>
                Tracking finished; delivery and human review are unconfirmed
                without result evidence.
              </p>
            )}
            {w.waiting?.reason_code === "abandoned_by_operator" && (
              <p>
                The Director requested a stop. This remains Needs attention; the agent
                may still run and retry may remain possible. Process termination
                is not guaranteed.
              </p>
            )}
            {w.category === "unknown" && (
              <p>
                Unknown state retained as reported; execution is not inferred.
              </p>
            )}
            <div className="flex flex-wrap gap-4">
              <GithubLink
                identity={w.repository.github}
                kind="issues"
                id={w.item.issue_number}
              >
                Open issue
              </GithubLink>
              {w.item.pr_number && (
                <GithubLink
                  identity={w.repository.github}
                  kind="pull"
                  id={w.item.pr_number}
                >
                  Open PR #{w.item.pr_number}
                </GithubLink>
              )}
            </div>
            <Time value={w.item.updated_at} label="Synth City record updated" />
          </article>
          {w.item.required_ci_unreadable && (
            <RequiredCiNotice
              signal={w.item.required_ci_unreadable}
              pullRequest={w.item.pr_number}
            />
          )}
          {comparison && (
            <section aria-label="First-plan path comparison" className={panel}>
              <h3 className="font-semibold">First-plan path comparison</h3>
              <p className="text-sm text-muted-foreground">
                Compared head <code title={comparison.head_sha}>{comparison.head_sha.slice(0, 12)}</code>
              </p>
              <div className="grid gap-3 lg:grid-cols-3">
                {([
                  ["In scope", comparison.in_scope],
                  ["Approved companions", comparison.approved_companions],
                  ["Outside scope", comparison.outside_scope],
                ] as const).map(([label, paths]) => (
                  <div key={label} className="min-w-0 space-y-1">
                    <h4 className="text-sm font-medium">{label}</h4>
                    {paths.length ? (
                      <ul className="space-y-1 break-all font-mono text-sm">
                        {paths.map(path => <li key={path}>{path}</li>)}
                      </ul>
                    ) : <p className="text-sm text-muted-foreground">None</p>}
                  </div>
                ))}
              </div>
              {comparison.note && <p className="break-all font-mono text-sm">{comparison.note}</p>}
            </section>
          )}
          {w.item.difficulty_provenance && (
            <p>
              Difficulty {w.item.difficulty_provenance.difficulty} ·{" "}
              {w.item.difficulty_provenance.source === "github" ? (
                "GitHub · author not recorded"
              ) : (
                <span className="capitalize">
                  {w.item.difficulty_provenance.source}
                  {w.item.difficulty_provenance.actor_reference && (
                    <span className="normal-case">
                      {" "}({w.item.difficulty_provenance.actor_reference})
                    </span>
                  )}
                </span>
              )}
            </p>
          )}
          <ContextLinks work={w} />
          {w.item.dispatch_status === "merged" ? (
            <section className={panel}>
              <h3 className="font-semibold">Outcome</h3>
              <p>
                Merged{w.item.pr_number ? ` PR #${w.item.pr_number}` : ""}. Nothing
                is left to recover on this work.
              </p>
            </section>
          ) : (
            <>
              <ProtectedRemedies
                key={w.item.id}
                work={w}
                refresh={state.refresh}
              />
              <WorkItemPanel
                key={`panel-${w.item.id}`}
                presetId={w.team.id}
                workItemId={w.item.id}
              />
            </>
          )}
          <details className={panel}>
            <summary className="cursor-pointer font-semibold">
              Technical details
            </summary>
            <div className="mt-3 space-y-2">
              <p>
                Status {w.item.dispatch_status} · {w.item.issue_type} · phase{" "}
                {w.item.attempt_phase}
              </p>
              <p>
                Approver slot {w.approver?.slot_id ?? "unknown"} (
                {w.approver?.source ?? "unknown"}) · owner session{" "}
                {ownerSessionEvidence(w.session, now)} · runtime seen{" "}
                {w.session.observed_provider ?? "unknown"}
              </p>
              <p className="break-all">
                PR verification head: {w.item.last_verified_sha ?? "Unconfirmed"}
              </p>
              <p>
                Merge policy: {w.policy.merge_policy} · most verification
                retries {w.policy.max_verification_retries} · most approval
                rounds {w.policy.max_approval_rounds}
              </p>
              <p>
                Implementation retries {w.item.retry_count} · diagnostic failed
                heads {w.item.diagnostic_retry_count} · approval rounds{" "}
                {w.item.approval_round_count}
              </p>
              <p>
                Continuation {w.policy.continuation_enabled ? "on" : "off"}; this
                gives no right to revise by itself. Active revision{" "}
                {w.item.active_scope_revision}:{" "}
                {w.item.active_scope_status ?? "none"}.
              </p>
              <p>
                Workspace{" "}
                {w.workspace
                  ? `${w.workspace.id} (${w.workspace.state})`
                  : "association unknown"}
              </p>
              <Time value={state.data!.generated_at} label="Details updated" />
            </div>
          </details>
        </>
      )}
    </section>
  );
}
