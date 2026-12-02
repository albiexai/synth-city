import type { SnapshotSize, SnapshotSizeMeasure } from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import { Section } from "./SectionShell";
import { Coverage } from "./CampaignMeasures";
import { reasonsText, Unknown } from "./campaignReasons";

function Measure({ name, measure }: { name: string; measure: SnapshotSizeMeasure }) {
  return (
    <div className="min-w-0">
      <dt className="font-medium">{name}</dt>
      <dd>Median {measure.median ?? "unknown"} · largest {measure.largest ?? "unknown"}</dd>
      <dd className="text-muted-foreground wrap-anywhere">
        n = {measure.items} · <Coverage coverage={measure.coverage} /> coverage
        {measure.unknown > 0 && ` · ${measure.unknown} unknown`}
        {measure.unknown_reasons.length > 0 && ` · ${reasonsText(measure.unknown_reasons)}`}
      </dd>
    </div>
  );
}

export function CampaignSize({ size, atLimitSeconds }: { size?: SnapshotSize | null; atLimitSeconds?: number }) {
  return (
    <Section id="campaign-size" title="Size" surface="overview">
      {size == null ? <p className="text-sm"><Unknown reasons={["snapshot_without_size"]} /></p> : (
        <>
          <p className="text-sm text-muted-foreground wrap-anywhere">
            <Coverage coverage={size.coverage} /> coverage{size.unknown_reasons.length > 0 && ` · ${reasonsText(size.unknown_reasons)}`}
          </p>
          <dl className="grid gap-3 text-sm sm:grid-cols-2">
            <div>
              <dt className="font-medium">Pull requests merged</dt>
              <dd>
                {size.prs_merged ?? "Unknown"} · {size.prs_coverage === "partial" && size.prs_merged !== null
                  ? "lower bound" : size.prs_coverage}
                {size.unknown_prs > 0 && ` · ${size.unknown_prs} unresolved`}
              </dd>
            </div>
            <div>
              <dt className="font-medium">Configured slots</dt>
              <dd>{size.team_size === null ? "Unknown" : `${size.team_size} · includes disabled slots`}</dd>
              {atLimitSeconds != null && (
                <dd className="text-xs text-muted-foreground wrap-anywhere">
                  Recorded queue time at the dispatch limit · {atLimitSeconds === 0 ? "0 min" : formatDuration(atLimitSeconds)}
                </dd>
              )}
            </div>
            <Measure name="Lines changed per PR" measure={size.lines} />
            <Measure name="Files changed per PR" measure={size.files} />
            <div>
              <dt className="font-medium">Slot changes</dt>
              <dd>
                {size.model_changes ?? "Unknown"} model
                {size.harness_changes != null && <> · {size.harness_changes} harness</>}
                {" · "}{size.member_changes ?? "unknown"} member · team-wide
              </dd>
              {size.changes_reason && (
                <dd className="text-muted-foreground wrap-anywhere">{reasonsText([size.changes_reason])}</dd>
              )}
            </div>
            <div>
              <dt className="font-medium">Agent Mail messages</dt>
              <dd>{size.mail_messages ?? "Unknown"} · team-wide · excludes campaign asks and replies</dd>
              {size.mail_messages !== null && size.mail_by_role.length > 0 && (
                <dd>
                  <ul className="mt-1 flex flex-wrap gap-x-3 gap-y-1" aria-label="Agent Mail by sender role">
                    {size.mail_by_role.map(({ role, messages }) => (
                      <li key={role} className="wrap-anywhere">{role.replaceAll("_", " ")} {messages}</li>
                    ))}
                  </ul>
                </dd>
              )}
            </div>
          </dl>
          {!!size.pull_line_sizes?.length && (
            <details className="text-sm">
              <summary className="cursor-pointer font-medium">Pull request line counts</summary>
              <ul className="mt-2 space-y-2">
                {size.pull_line_sizes.map((pull) => (
                  <li key={pull.artifact} className="wrap-anywhere">
                    <a className="underline" href={`https://github.com/${pull.artifact}`}>{pull.artifact.replace("/pull/", "#")}</a>
                    {" · "}{pull.counted_lines ?? "Unknown"} counted lines · {pull.all_lines ?? "unknown"} total
                    {" · "}{pull.filtered
                      ? `${pull.excluded_lines} lines excluded (generated, vendored or lock files)`
                      : "Not filtered"}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </>
      )}
    </Section>
  );
}
