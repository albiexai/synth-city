import type { SnapshotFriction } from "@/types/factory";
import { anchor, panel } from "../styles";
import { SnapshotSample } from "./SnapshotSample";

const pullArtifact = /^([a-z\d][a-z\d-]*\/(?!\.{1,2}\/)[a-z\d_.-]+)\/pull\/([1-9]\d*)$/i;

export function CampaignFriction({ friction }: { friction?: SnapshotFriction | null }) {
  return (
    <section aria-labelledby="campaign-friction" className={`${panel} min-w-0`}>
      <h4 id="campaign-friction" className="font-semibold">Friction</h4>
      {friction == null ? <p className="text-sm text-muted-foreground">Unknown · friction was not recorded in this snapshot.</p> : (
        <>
          <dl className="grid gap-3 text-sm sm:grid-cols-2">
            <SnapshotSample label="Hand merges" sample={friction.hand_merges} />
            <SnapshotSample label="Waits on decisions" sample={friction.decision_waits} />
            <SnapshotSample label="Total decision wait time" sample={friction.decision_wait_seconds} />
            {friction.decision_wait_median_seconds && <SnapshotSample label="Median decision wait" sample={friction.decision_wait_median_seconds} />}
            {friction.decision_wait_longest_seconds && <SnapshotSample label="Longest decision wait" sample={friction.decision_wait_longest_seconds} />}
            <SnapshotSample label="GitHub rate limit time" sample={friction.rate_limited_time} />
            <SnapshotSample label="Synth City errors that blocked an agent" sample={friction.agent_errors} />
          </dl>
          {!!friction.outside_merges?.length && (
            <div className="space-y-2">
              <h5 className="text-sm font-semibold">Pull requests merged outside the policy</h5>
              <ul aria-label="Outside merges" className="space-y-1 text-sm">
                {friction.outside_merges.map(({ artifact, merged_by, merged_by_type }) => {
                  const pull = pullArtifact.exec(artifact);
                  return (
                    <li key={artifact} className="wrap-anywhere">
                      {pull
                        ? <a className={anchor} href={`https://github.com/${artifact}`}>{pull[1]}#{pull[2]}</a>
                        : <span>Pull request link unavailable</span>}
                      {" · "}{merged_by ?? "Merger unknown"}{merged_by_type && ` (${merged_by_type})`}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
        </>
      )}
    </section>
  );
}
