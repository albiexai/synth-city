import { Link } from "react-router-dom";
import type { HealthCoverage, SnapshotCheckMeasure, SnapshotCheckOutcome, SnapshotCI, SnapshotMetric, SnapshotReviews } from "@/types/factory";
import { withoutExpressions } from "../../actorNames";
import { anchor } from "../styles";
import { Unknown } from "./campaignReasons";
import { Section } from "./SectionShell";
import { CampaignSuites } from "./CampaignSuites";
import { SnapshotSample, SnapshotSampleValues } from "./SnapshotSample";

const columns = "grid grid-cols-1 gap-3 text-sm sm:grid-cols-2";
const ACTIONS_APP_ID = 15368;
type Check = SnapshotCheckMeasure | SnapshotCheckOutcome;

function completionTiming(check: SnapshotCheckMeasure) {
  return check.median_seconds.name === "median_completion_seconds" ? "time to completion" : "runtime";
}

function isCommitStatus(check: Check) {
  const sample = "reruns" in check ? check.reruns : (check.median_seconds ?? check.runner_seconds);
  return sample?.source === "github_commit_status_history";
}

/**
 * A check's identity as recorded in a bottleneck stage. Commit statuses use the collector's
 * "commit status" source label. Check names may contain punctuation.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function checkIdentity(check: Check) {
  const app = isCommitStatus(check) ? "commit status" : check.app_slug;
  return `${check.repository}${app ? `[${app}]` : ""}:${check.check_name}`;
}
const QUALIFIED = /^[^\s/]+\/[^\s[:]+(\[[^\]]+\])?:/;
/** A link names a check by its identity. An older, bare name marks every check of that name. */
const isLinked = (check: Check, linked?: string | null) =>
  Boolean(linked) && (QUALIFIED.test(linked!) ? checkIdentity(check) === linked : check.check_name === linked);
/** The identity has no App ID, so two checks that differ only by App ID share it. The link then names several checks. */
const isAmbiguous = (checks: Check[], linked?: string | null) =>
  Boolean(linked) && QUALIFIED.test(linked!) && checks.filter((check) => isLinked(check, linked)).length > 1;

function checkKey(check: Check) {
  return JSON.stringify([check.repository, isCommitStatus(check), check.app_id ?? check.app_slug, check.check_name]);
}

function appText(check: Check) {
  if (isCommitStatus(check)) return `${check.repository} · Commit status`;
  const app = check.app_slug ?? (check.app_id === null ? "Unknown app" : "Check app");
  const appId = check.app_id !== null ? ` · App ID ${check.app_id}` : "";
  const source = check.app_id === ACTIONS_APP_ID && check.app_slug === "github-actions"
    ? "GitHub Actions check run"
    : "GitHub check run";
  return `${check.repository} · ${app}${appId} · ${source}`;
}

function CheckName({ check }: { check: Check }) {
  return (
    <div className="space-y-1 wrap-anywhere">
      <h5 className="text-sm font-semibold">{withoutExpressions(check.check_name)}</h5>
      <p className="text-xs text-muted-foreground">{appText(check)}</p>
    </div>
  );
}

// #1565 item 15 (audit C4): the non-required checks of one workflow file (its jobs, shards included) are one row. A
// check whose workflow file is not recorded stays a row of its own.
type Workflow = { key: string; path: string | null; checks: SnapshotCheckMeasure[] };
function workflows(checks: SnapshotCheckMeasure[]): Workflow[] {
  const groups = new Map<string, Workflow>();
  for (const check of checks) {
    const path = check.workflow_path ?? null;
    const key = path === null ? checkKey(check) : JSON.stringify([check.repository, check.app_id ?? check.app_slug, path]);
    const group = groups.get(key) ?? { key, path, checks: [] };
    group.checks.push(check);
    groups.set(key, group);
  }
  return [...groups.values()];
}

const RANK: Record<string, number> = { full: 0, partial: 1, unavailable: 2 };
/** The jobs' runner time added up. One unknown job makes the total unknown, never a smaller sum. */
function totalRunner(checks: SnapshotCheckMeasure[]): SnapshotMetric {
  const samples = checks.map((check) => check.runner_seconds);
  const coverage = samples.reduce<string>((worst, sample) => ((RANK[sample.coverage] ?? 2) > (RANK[worst] ?? 2) ? sample.coverage : worst), "full");
  return {
    name: "runner_seconds", counting_unit: "second", source: samples[0]?.source ?? "github_check_run_history",
    value: samples.some((sample) => sample.value === null) ? null : samples.reduce((sum, sample) => sum + (sample.value ?? 0), 0),
    sample_count: samples.reduce((sum, sample) => sum + sample.sample_count, 0),
    unknown_count: samples.reduce((sum, sample) => sum + sample.unknown_count, 0),
    unknown_reasons: [...new Set(samples.flatMap((sample) => sample.unknown_reasons))].sort(),
    coverage: coverage as HealthCoverage,
  };
}

function WorkflowRow({ workflow }: { workflow: Workflow }) {
  const [first] = workflow.checks;
  if (workflow.path === null) {
    return (
      <li className="space-y-2 border-t pt-3">
        <CheckName check={first} />
        <dl className={columns}>
          <SnapshotSample label={isCommitStatus(first) ? "Total status duration" : "Total runner time"} sample={first.runner_seconds} />
          <SnapshotSample label="Median queue time" sample={first.queue_seconds} />
        </dl>
      </li>
    );
  }
  const jobs = workflow.checks.length;
  return (
    <li className="border-t pt-3">
      <details>
        <summary className="cursor-pointer space-y-1 wrap-anywhere">
          <span className="text-sm font-semibold">{workflow.path}</span>
          <span className="block text-xs text-muted-foreground">{appText(first)} · {jobs} {jobs === 1 ? "job" : "jobs"}</span>
          <span className="block text-sm">Total runner time</span>
          <SnapshotSampleValues as="span" sample={totalRunner(workflow.checks)} />
        </summary>
        <ul aria-label={`Jobs of ${workflow.path}`} className="mt-2 space-y-2">
          {workflow.checks.map((check) => (
            <li key={checkKey(check)} className="space-y-1 border-t pt-2">
              <h5 className="text-sm font-semibold wrap-anywhere">{withoutExpressions(check.check_name)}</h5>
              <dl className={columns}>
                <SnapshotSample label="Total runner time" sample={check.runner_seconds} />
                <SnapshotSample label="Median queue time" sample={check.queue_seconds} />
              </dl>
            </li>
          ))}
        </ul>
      </details>
    </li>
  );
}

function CheckTimings({ checks, required, coverage, linked }: { checks: SnapshotCheckMeasure[]; required: boolean; coverage: string; linked?: string | null }) {
  const label = required ? "Required checks" : "Non-required checks";
  // A qualified link that several checks share marks none of them: the page says so and leaves the choice to the reader.
  const ambiguous = required && isAmbiguous(checks, linked);
  const marked = (check: Check) => required && !ambiguous && isLinked(check, linked);
  return (
    <div className="space-y-2">
      <h4 className="text-sm font-semibold">{label}</h4>
      {ambiguous && (
        <p role="note" className="rounded border border-amber-500/60 p-3 text-sm wrap-anywhere">
          The link names a check that {checks.filter((check) => isLinked(check, linked)).length} recorded checks share. Their App IDs differ,
          and the link does not say which one. None is marked.
        </p>
      )}
      {checks.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          {coverage === "full" ? "No checks recorded in this group." : "Unknown · check records are incomplete."}
        </p>
      ) : (
        <ul className="space-y-2" aria-label={label}>
          {!required && workflows(checks).map((workflow) => <WorkflowRow key={workflow.key} workflow={workflow} />)}
          {required && checks.map((check) => (
            <li key={checkKey(check)} aria-current={marked(check) ? "true" : undefined}
              className={`space-y-2 border-t pt-3 ${marked(check) ? "rounded border-2 border-primary/60 p-3" : ""}`}>
              <CheckName check={check} />
              <dl className={columns}>
                <SnapshotSample label={`Median ${completionTiming(check)}`} sample={check.median_seconds} />
                <SnapshotSample label={`p85 ${completionTiming(check)}`} sample={check.p85_seconds} />
                <SnapshotSample label="Median queue time" sample={check.queue_seconds} />
              </dl>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** The header's counts follow the snapshot's own coverage: a count that is not fully recorded is never shown as exact. */
function checkCounts(ci: SnapshotCI): string | undefined {
  const required = ci.required_checks.length;
  const text = `${required} required ${required === 1 ? "check" : "checks"} · ${ci.non_required_checks.length} other`;
  const coverage = ci.observed_checks.coverage;
  return coverage === "full" ? text : coverage === "partial" ? `${text}, as observed` : undefined;
}

type Flakiest =
  | { kind: "none" | "unknown" }
  | { kind: "found"; check: SnapshotCheckOutcome; heads: SnapshotMetric; complete: boolean; missing: number };

/**
 * The check with the most flaky heads (the first one on a tie). The ranking is complete only when every check's count is
 * recorded in full and the check records are complete. Otherwise the winner is only the most observed so far. A count
 * that is not recorded is never read as zero (#1571 part 4).
 */
function flakiest(ci: SnapshotCI): Flakiest {
  const all = ci.check_outcomes;
  const counted = all.filter((outcome) => outcome.flaky_heads.value !== null);
  const complete = counted.length === all.length && counted.every((outcome) => outcome.flaky_heads.coverage === "full")
    && ci.observed_checks.coverage === "full";
  if (counted.length === 0) return { kind: all.length === 0 && complete ? "none" : "unknown" };
  const best = counted.reduce((top, outcome) => (outcome.flaky_heads.value! > top.flaky_heads.value! ? outcome : top));
  if (best.flaky_heads.value! > 0) {
    return { kind: "found", check: best, heads: best.flaky_heads, complete, missing: all.length - counted.length };
  }
  return { kind: complete ? "none" : "unknown" };
}

/** The CI summary of the retrospective. The per-check detail is on its own page (``detail``). */
export function CampaignCI({ ci, detail }: { ci?: SnapshotCI | null; detail?: string | null }) {
  const worst = ci ? flakiest(ci) : null;
  const found = worst?.kind === "found" ? worst : null;
  return (
    <Section id="campaign-ci" title="CI" surface="detail" summary={ci ? checkCounts(ci) : undefined}>
      {ci == null ? <p className="text-sm"><Unknown reasons={["snapshot_without_ci"]} /></p> : (
        <>
          <dl className={columns}>
            <SnapshotSample label={ci.observed_checks.source === "github_check_and_status_history"
              ? "Observed check runs and commit statuses" : "Observed check runs"} sample={ci.observed_checks} />
            <SnapshotSample label="CI share of item time" sample={ci.item_time_share} />
          </dl>
          <div className="space-y-2 border-t pt-3">
            <h4 className="text-sm font-semibold">Slowest required check</h4>
            {ci.slowest_required_check === null ? <p className="text-sm text-muted-foreground">Unknown · no timed required check.</p> : (
              <>
                <CheckName check={ci.slowest_required_check} />
                <dl className="text-sm">
                  <SnapshotSample label={`Median ${completionTiming(ci.slowest_required_check)}`}
                    sample={ci.slowest_required_check.median_seconds} />
                </dl>
              </>
            )}
          </div>
          <div className="space-y-2 border-t pt-3">
            <h4 className="text-sm font-semibold">Flakiest check</h4>
            {worst?.kind === "none" && <p className="text-sm text-muted-foreground">None recorded.</p>}
            {worst?.kind === "unknown" && <p className="text-sm text-muted-foreground">Unknown · outcome records are incomplete.</p>}
            {found && (
              <>
                {!found.complete && <p className="text-xs text-muted-foreground">Most observed so far · the ranking is incomplete.</p>}
                <CheckName check={found.check} />
                <p className="text-sm font-semibold">
                  {found.heads.value} flaky {found.heads.value === 1 ? "head" : "heads"}
                </p>
                <p className="text-xs text-muted-foreground">
                  n = {found.heads.sample_count} · {found.heads.coverage} coverage
                  {found.missing > 0 && ` · ${found.missing} ${found.missing === 1 ? "check has" : "checks have"} no recorded count`}
                </p>
              </>
            )}
          </div>
          {detail && <Link className={`${anchor} text-sm`} to={detail}>All CI checks ›</Link>}
        </>
      )}
    </Section>
  );
}

/** The per-check CI detail, on its own page. ``linked`` is the required check that a bottleneck card pointed to. */
export function CampaignCIDetail({ ci, linked, inline = false, team = null, version = null, reviews = null }: {
  ci?: SnapshotCI | null; linked?: string | null; inline?: boolean; team?: number | null; version?: number | null; reviews?: SnapshotReviews | null
}) {
  // ``inline``: a pinned snapshot has no page of its own, so its detail follows the summary on the same page.
  return (
    <Section id={inline ? "campaign-ci-detail" : "campaign-ci"} title={inline ? "CI checks" : "CI"} surface="detail"
      summary={ci ? checkCounts(ci) : undefined}>
      {ci == null ? <p className="text-sm"><Unknown reasons={["snapshot_without_ci"]} /></p> : (
        <>
          <div className="space-y-2">
            <h4 className="text-sm font-semibold">Queue under load</h4>
            <p className="text-xs text-muted-foreground">
              Inferred from overlapping GitHub Actions checks in the same repository.
            </p>
            <dl className={columns}>
              <SnapshotSample label="Median queue with one PR" sample={ci.queue_under_load.quiet_queue_seconds} />
              <SnapshotSample label="Median queue with three or more PRs" sample={ci.queue_under_load.loaded_queue_seconds} />
            </dl>
          </div>
          <CampaignSuites growth={ci.suite_growth} team={team} version={version} reviews={reviews} />
          <CheckTimings checks={ci.required_checks} required coverage={ci.observed_checks.coverage} linked={linked} />
          <CheckTimings checks={ci.non_required_checks} required={false} coverage={ci.observed_checks.coverage} />
          <div className="space-y-2">
            <h4 className="text-sm font-semibold">Reruns and flaky heads</h4>
            {ci.check_outcomes.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                {ci.observed_checks.coverage === "full" ? "No check outcomes recorded." : "Unknown · outcome records are incomplete."}
              </p>
            ) : (
              <>
                <p className="text-xs text-muted-foreground">A flaky head had a failure followed by a pass for the same check.</p>
                <ul className="space-y-2" aria-label="Check outcomes">
                  {ci.check_outcomes.map((check) => (
                    <li key={checkKey(check)} className="space-y-2 border-t pt-3">
                      <CheckName check={check} />
                      <dl className={columns}>
                        <SnapshotSample label="Reruns" sample={check.reruns} />
                        <SnapshotSample label="Flaky heads" sample={check.flaky_heads} />
                      </dl>
                    </li>
                  ))}
                </ul>
              </>
            )}
          </div>
        </>
      )}
    </Section>
  );
}
