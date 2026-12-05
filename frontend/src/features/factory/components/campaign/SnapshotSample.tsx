import type { SnapshotMetric } from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import { isTinyPercent } from "./campaignFormat";

const percentage = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });

function valueText(sample: SnapshotMetric): string {
  if (sample.value === null) return "Unknown";
  if (sample.counting_unit === "second") {
    if (sample.value === 0) return "0 min";
    if (sample.value > 0 && sample.value < 60) {
      return sample.value < 0.1 ? "<0.1 s" : `${Math.round(sample.value * 10) / 10} s`;
    }
    return formatDuration(sample.value);
  }
  if (sample.counting_unit === "fraction") return isTinyPercent(sample.value * 100)
    ? `<${percentage.format(0.001)}` : percentage.format(sample.value);
  return String(sample.value);
}

export function SnapshotSampleValues({ sample, as: Value = "dd" }: { sample?: SnapshotMetric | null; as?: "dd" | "span" }) {
  const measuredSubset = sample?.name === "ci_item_time_share" && sample.coverage === "partial" && sample.value !== null;
  return (
    <>
      <Value className="block font-semibold">{sample == null ? "Unknown" : valueText(sample)}</Value>
      <Value className="block max-w-[60ch] text-xs text-muted-foreground">
        {sample == null ? "Not recorded" : (
          <>
            {measuredSubset ? `${sample.sample_count} of ${sample.sample_count + sample.unknown_count} items`
              : `n = ${sample.sample_count}`} · {sample.coverage} coverage
            {sample.unknown_count > 0 && ` · ${sample.unknown_count} unknown`}
            {sample.unknown_reasons.length > 0 && ` · ${[...new Set(sample.unknown_reasons)].join(", ").replaceAll("_", " ")}`}
          </>
        )}
      </Value>
    </>
  );
}

export function SnapshotSample({ label, sample }: { label: string; sample?: SnapshotMetric | null }) {
  return (
    <div className="min-w-0 wrap-anywhere">
      <dt className="font-medium">{label}</dt>
      <SnapshotSampleValues sample={sample} />
    </div>
  );
}
