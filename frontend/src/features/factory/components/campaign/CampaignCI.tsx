import type { SnapshotCheckIdentity, SnapshotCheckMeasure, SnapshotCI } from "@/types/factory";
import { panel } from "../styles";
import { SnapshotSample } from "./SnapshotSample";

const columns = "grid grid-cols-1 gap-3 text-sm sm:grid-cols-2";
const checkKey = ({ repository, app_id, app_slug, check_name }: SnapshotCheckIdentity) =>
  JSON.stringify([repository, app_id ?? app_slug, check_name]);

function CheckName({ check }: { check: SnapshotCheckIdentity }) {
  const app = check.app_slug ?? (check.app_id === null ? "Unknown app" : "Check app");
  return (
    <div className="space-y-1 wrap-anywhere">
      <h6 className="text-sm font-semibold">{check.check_name}</h6>
      <p className="text-xs text-muted-foreground">
        {check.repository} · {app}{check.app_id !== null && ` · App ID ${check.app_id}`}
      </p>
    </div>
  );
}

function CheckTimings({ checks, required, coverage }: { checks: SnapshotCheckMeasure[]; required: boolean; coverage: string }) {
  const label = required ? "Required checks" : "Non-required checks";
  return (
    <div className="space-y-2">
      <h5 className="text-sm font-semibold">{label}</h5>
      {checks.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          {coverage === "full" ? "No checks recorded in this group." : "Unknown · check records are incomplete."}
        </p>
      ) : (
        <ul className="space-y-2" aria-label={label}>
          {checks.map((check) => (
            <li key={checkKey(check)} className="space-y-2 rounded border p-3">
              <CheckName check={check} />
              <dl className={columns}>
                {required ? (
                  <>
                    <SnapshotSample label="Median runtime" sample={check.median_seconds} />
                    <SnapshotSample label="p85 runtime" sample={check.p85_seconds} />
                  </>
                ) : <SnapshotSample label="Total runner time" sample={check.runner_seconds} />}
                <SnapshotSample label="Median queue time" sample={check.queue_seconds} />
              </dl>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function CampaignCI({ ci }: { ci?: SnapshotCI | null }) {
  return (
    <section aria-labelledby="campaign-ci" className={`${panel} min-w-0`}>
      <h4 id="campaign-ci" className="font-semibold">CI</h4>
      {ci == null ? <p className="text-sm text-muted-foreground">Unknown · CI was not recorded in this snapshot.</p> : (
        <>
          <dl className={columns}>
            <SnapshotSample label="Observed check runs" sample={ci.observed_checks} />
            <SnapshotSample label="CI share of item time" sample={ci.item_time_share} />
          </dl>
          <div className="space-y-2 rounded border p-3">
            <h5 className="text-sm font-semibold">Slowest required check</h5>
            {ci.slowest_required_check === null ? <p className="text-sm text-muted-foreground">Unknown · no timed required check.</p> : (
              <>
                <CheckName check={ci.slowest_required_check} />
                <dl className="text-sm"><SnapshotSample label="Median runtime" sample={ci.slowest_required_check.median_seconds} /></dl>
              </>
            )}
          </div>
          <div className="space-y-2 rounded border p-3">
            <h5 className="text-sm font-semibold">Queue under load</h5>
            <p className="text-xs text-muted-foreground">
              Inferred from overlapping GitHub Actions checks in the same repository.
            </p>
            <dl className={columns}>
              <SnapshotSample label="Median queue with one PR" sample={ci.queue_under_load.quiet_queue_seconds} />
              <SnapshotSample label="Median queue with three or more PRs" sample={ci.queue_under_load.loaded_queue_seconds} />
            </dl>
          </div>
          <CheckTimings checks={ci.required_checks} required coverage={ci.observed_checks.coverage} />
          <CheckTimings checks={ci.non_required_checks} required={false} coverage={ci.observed_checks.coverage} />
          <div className="space-y-2">
            <h5 className="text-sm font-semibold">Reruns and flaky heads</h5>
            {ci.check_outcomes.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                {ci.observed_checks.coverage === "full" ? "No check outcomes recorded." : "Unknown · outcome records are incomplete."}
              </p>
            ) : (
              <>
                <p className="text-xs text-muted-foreground">A flaky head had a failure followed by a pass for the same check.</p>
                <ul className="space-y-2" aria-label="Check outcomes">
                  {ci.check_outcomes.map((check) => (
                    <li key={checkKey(check)} className="space-y-2 rounded border p-3">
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
    </section>
  );
}
