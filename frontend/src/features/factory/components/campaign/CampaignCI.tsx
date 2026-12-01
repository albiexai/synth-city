import { Link } from "react-router-dom";
import type { HealthCoverage, SnapshotCheckIdentity, SnapshotCheckMeasure, SnapshotCheckOutcome, SnapshotCI, SnapshotMetric } from "@/types/factory";
import { withoutExpressions } from "../../actorNames";
import { anchor } from "../styles";
import { Unknown } from "./campaignReasons";
import { Section } from "./SectionShell";
import { SnapshotSample, SnapshotSampleValues } from "./SnapshotSample";

const columns = "grid grid-cols-1 gap-3 text-sm sm:grid-cols-2";
const checkKey = ({ repository, app_id, app_slug, check_name }: SnapshotCheckIdentity) =>
  JSON.stringify([repository, app_id ?? app_slug, check_name]);

// The anchor of a required check on the CI page: the page marks and scrolls to the one that a bottleneck card names.
// eslint-disable-next-line react-refresh/only-export-components
export const checkAnchor = (name: string) => `check-${name.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`;

const appText = (check: SnapshotCheckIdentity) =>
  `${check.repository} · ${check.app_slug ?? (check.app_id === null ? "Unknown app" : "Check app")}${check.app_id !== null ? ` · App ID ${check.app_id}` : ""}`;

function CheckName({ check }: { check: SnapshotCheckIdentity }) {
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
          <SnapshotSample label="Total runner time" sample={first.runner_seconds} />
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
  return (
    <div className="space-y-2">
      <h4 className="text-sm font-semibold">{label}</h4>
      {checks.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          {coverage === "full" ? "No checks recorded in this group." : "Unknown · check records are incomplete."}
        </p>
      ) : (
        <ul className="space-y-2" aria-label={label}>
          {!required && workflows(checks).map((workflow) => <WorkflowRow key={workflow.key} workflow={workflow} />)}
          {required && checks.map((check) => (
            <li key={checkKey(check)} id={checkAnchor(check.check_name)} aria-current={check.check_name === linked ? "true" : undefined}
              className={`space-y-2 border-t pt-3 ${check.check_name === linked ? "rounded border-2 border-primary/60 p-3" : ""}`}>
              <CheckName check={check} />
              <dl className={columns}>
                <SnapshotSample label="Median runtime" sample={check.median_seconds} />
                <SnapshotSample label="p85 runtime" sample={check.p85_seconds} />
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

/**
 * The check with the most flaky heads (the first one on a tie). A count of zero for every check is "none recorded" only
 * when the records are complete. A check whose count is not recorded is never read as zero (#1571 part 4).
 */
function flakiest(ci: SnapshotCI): { check: SnapshotCheckOutcome; heads: number; coverage: string } | "none" | "unknown" {
  const counted = ci.check_outcomes.filter((outcome) => outcome.flaky_heads.value !== null);
  if (counted.length === 0) return ci.check_outcomes.length === 0 && ci.observed_checks.coverage === "full" ? "none" : "unknown";
  const best = counted.reduce((top, outcome) => (outcome.flaky_heads.value! > top.flaky_heads.value! ? outcome : top));
  if (best.flaky_heads.value! > 0) return { check: best, heads: best.flaky_heads.value!, coverage: best.flaky_heads.coverage };
  const complete = counted.length === ci.check_outcomes.length && counted.every((outcome) => outcome.flaky_heads.coverage === "full");
  return complete && ci.observed_checks.coverage === "full" ? "none" : "unknown";
}

/** The CI summary of the retrospective. The per-check detail is on its own page (``detail``). */
export function CampaignCI({ ci, detail }: { ci?: SnapshotCI | null; detail?: string | null }) {
  const worst = ci ? flakiest(ci) : null;
  return (
    <Section id="campaign-ci" title="CI" surface="detail" summary={ci ? checkCounts(ci) : undefined}>
      {ci == null ? <p className="text-sm"><Unknown reasons={["snapshot_without_ci"]} /></p> : (
        <>
          <dl className={columns}>
            <SnapshotSample label="Observed check runs" sample={ci.observed_checks} />
            <SnapshotSample label="CI share of item time" sample={ci.item_time_share} />
          </dl>
          <div className="space-y-2 border-t pt-3">
            <h4 className="text-sm font-semibold">Slowest required check</h4>
            {ci.slowest_required_check === null ? <p className="text-sm text-muted-foreground">Unknown · no timed required check.</p> : (
              <>
                <CheckName check={ci.slowest_required_check} />
                <dl className="text-sm"><SnapshotSample label="Median runtime" sample={ci.slowest_required_check.median_seconds} /></dl>
              </>
            )}
          </div>
          <div className="space-y-2 border-t pt-3">
            <h4 className="text-sm font-semibold">Flakiest check</h4>
            {worst === "none" && <p className="text-sm text-muted-foreground">None recorded.</p>}
            {worst === "unknown" && <p className="text-sm text-muted-foreground">Unknown · outcome records are incomplete.</p>}
            {worst !== null && typeof worst === "object" && (
              <>
                <CheckName check={worst.check} />
                <p className="text-sm font-semibold">
                  {worst.heads} flaky {worst.heads === 1 ? "head" : "heads"}
                  {worst.coverage !== "full" && <span className="font-normal text-muted-foreground"> · {worst.coverage} coverage</span>}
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
export function CampaignCIDetail({ ci, linked }: { ci?: SnapshotCI | null; linked?: string | null }) {
  return (
    <Section id="campaign-ci" title="CI" surface="detail" summary={ci ? checkCounts(ci) : undefined}>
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
