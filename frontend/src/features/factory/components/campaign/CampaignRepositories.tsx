import type { ReactNode } from "react";
import type { SnapshotRepositoryBottleneck, SnapshotRepositoryRow } from "@/types/factory";
import { panel } from "../styles";
import type { ActorLabels } from "../../actorNames";
import { BottleneckStageLabel } from "./Bottlenecks";
import { SnapshotSampleValues } from "./SnapshotSample";

const cell = "px-3 py-2 align-top wrap-anywhere max-md:block";
const measures = [
  ["Issues", "issue_count"],
  ["Merged", "merged"],
  ["Item time (median)", "item_time"],
  ["CI share of item time", "ci_share"],
] as const;
const topLabel = "Top bottleneck";

function MeasureCell({ label, children }: { label: string; children: ReactNode }) {
  return (
    <td role="cell" className={cell}>
      <span className="block text-xs text-muted-foreground md:hidden">{label}</span>
      {children}
    </td>
  );
}

function TopBottleneck({ ranking, labels }: { ranking?: SnapshotRepositoryBottleneck | null; labels?: ActorLabels }) {
  const stage = ranking?.state === "ranked" ? ranking.stage : null;
  const fallback = ranking?.state === "below_thresholds" ? "None above the thresholds" : "Unknown";
  return (
    <>
      <span className="block font-semibold">{stage ? <BottleneckStageLabel stage={stage} labels={labels} /> : fallback}</span>
      <span className="block text-xs text-muted-foreground">
        {ranking == null ? "Not recorded" : (
          <>
            n = {ranking.sample_count ?? "unknown"} · {ranking.coverage} coverage
            {ranking.unknown_reasons.length > 0 && ` · ${ranking.unknown_reasons.join(", ").replaceAll("_", " ")}`}
          </>
        )}
      </span>
    </>
  );
}

export function CampaignRepositories({ rows, labels }: { rows?: SnapshotRepositoryRow[]; labels?: ActorLabels }) {
  if (!rows || rows.length < 2) return null;
  return (
    <section className={`${panel} min-w-0`} aria-labelledby="campaign-repositories">
      <h4 id="campaign-repositories" className="font-semibold">By repository</h4>
      <table role="table" aria-labelledby="campaign-repositories" className="w-full text-left text-sm max-md:block md:table-fixed">
        <thead className="hidden bg-muted/50 md:table-header-group">
          <tr>
            <th scope="col" className={`${cell} w-1/5`}>Repository</th>
            {measures.map(([label]) => <th key={label} scope="col" className={cell}>{label}</th>)}
            <th scope="col" className={`${cell} w-1/5`}>{topLabel}</th>
          </tr>
        </thead>
        <tbody role="rowgroup" className="max-md:block">
          {rows.map((row) => (
            <tr key={row.repo} role="row" className="border-t max-md:block">
              <th role="rowheader" scope="row" className={`${cell} font-medium`}>{row.repo}</th>
              {measures.map(([label, key]) => (
                <MeasureCell key={key} label={label}>
                  <SnapshotSampleValues as="span" sample={row[key]} />
                </MeasureCell>
              ))}
              <MeasureCell label={topLabel}><TopBottleneck ranking={row.top_bottleneck} labels={labels} /></MeasureCell>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
