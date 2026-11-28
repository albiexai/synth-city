import type { SnapshotSize, SnapshotSizeMeasure } from "@/types/factory";
import { panel } from "../styles";

const reasons = (values: string[]) => values.join(", ").replaceAll("_", " ");

function Measure({ name, measure }: { name: string; measure: SnapshotSizeMeasure }) {
  return (
    <div className="min-w-0">
      <dt className="font-medium">{name}</dt>
      <dd>Median {measure.median ?? "unknown"} · largest {measure.largest ?? "unknown"}</dd>
      <dd className="text-muted-foreground wrap-anywhere">
        n = {measure.items} · {measure.coverage} coverage
        {measure.unknown > 0 && ` · ${measure.unknown} unknown`}
        {measure.unknown_reasons.length > 0 && ` · ${reasons(measure.unknown_reasons)}`}
      </dd>
    </div>
  );
}

export function CampaignSize({ size }: { size?: SnapshotSize | null }) {
  return (
    <section aria-labelledby="campaign-size" className={`${panel} min-w-0`}>
      <h4 id="campaign-size" className="font-semibold">Size</h4>
      {size == null ? <p className="text-sm text-muted-foreground">Unknown · size was not recorded in this snapshot.</p> : (
        <>
          <p className="text-sm text-muted-foreground wrap-anywhere">
            {size.coverage} coverage{size.unknown_reasons.length > 0 && ` · ${reasons(size.unknown_reasons)}`}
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
            </div>
            <Measure name="Lines changed per PR" measure={size.lines} />
            <Measure name="Files changed per PR" measure={size.files} />
            <div>
              <dt className="font-medium">Model and member changes</dt>
              <dd>{size.model_changes ?? "Unknown"} model · {size.member_changes ?? "unknown"} member</dd>
              {(size.model_changes === null || size.member_changes === null) && (
                <dd className="text-muted-foreground wrap-anywhere">{reasons([size.changes_reason])}</dd>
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
        </>
      )}
    </section>
  );
}
