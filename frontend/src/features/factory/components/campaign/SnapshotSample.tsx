import type { SnapshotMetric } from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import { isTinyPercent } from "./campaignFormat";

const percentage = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });
const checkReconciliationGap = "required_checks_not_reconciled_with_attempt_intervals";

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
  const isCIShare = sample?.name === "ci_item_time_share";
  const measuredSubset = isCIShare && sample.coverage === "partial" && sample.value !== null;
  const excluded = isCIShare ? sample.excluded_count ?? 0 : 0;
  const reasons = new Set(sample?.unknown_reasons);
  if (excluded > 0) reasons.delete(checkReconciliationGap);
  return (
    <>
      <Value className="block font-semibold">{sample == null ? "Unknown" : valueText(sample)}</Value>
      <Value className="block max-w-[60ch] text-xs text-muted-foreground">
        {sample == null ? "Not recorded" : (
          <>
            {measuredSubset ? `${sample.sample_count} of ${sample.sample_count + sample.unknown_count + excluded} items`
              : `n = ${sample.sample_count}`} · {sample.coverage} coverage
            {excluded > 0 && ` · ${excluded} left out: ${checkReconciliationGap.replaceAll("_", " ")}`}
            {sample.unknown_count > 0 && ` · ${sample.unknown_count} unknown`}
            {reasons.size > 0 && ` · ${[...reasons].join(", ").replaceAll("_", " ")}`}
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
