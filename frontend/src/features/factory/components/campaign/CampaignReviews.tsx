import type { SnapshotReviews } from "@/types/factory";
import { REVIEW_ROUNDS, reviewBand, reviewCause, reviewFirstPass } from "./campaignFormat";
import { Coverage } from "./CampaignMeasures";
import { reasonsText } from "./campaignReasons";

export function CampaignReviews({ reviews }: { reviews?: SnapshotReviews | null }) {
  if (!reviews) return null;

  const rows = [{ ...reviews.overall, label: "Overall" },
    ...reviews.by_size.map((row) => ({ ...row, label: reviewBand[row.band] }))];

  return (
    <details className="min-w-0 rounded-md border px-3 py-1 text-sm">
      <summary className="cursor-pointer rounded-sm font-medium">Review rounds and first-pass acceptance</summary>
      <div className="space-y-2 py-2">
        <p className="text-xs text-muted-foreground">
          One round per reviewed pull request head. First pass counts items whose first reviewed head was accepted
          without a blocking verdict. Items with unknown review evidence are excluded from n.
          {" "}<Coverage coverage={reviews.coverage} />
          {reviews.unknown_reasons.length > 0 && ` · ${reasonsText(reviews.unknown_reasons)}`}
        </p>
        <div className="max-w-full overflow-x-auto rounded-sm" role="region" aria-label="Review table scroll area" tabIndex={0}>
          <table className="w-full text-left text-xs" aria-label="Review rounds by size band">
            <thead>
              <tr className="border-b align-bottom">
                <th scope="col" className="p-2 whitespace-nowrap">Changed lines</th>
                <th scope="col" className="p-2">n</th>
                <th scope="col" className="p-2">Unknown review evidence</th>
                {REVIEW_ROUNDS.map((round) => <th scope="col" className="p-2" key={round}>{round}</th>)}
                <th scope="col" className="p-2">Median</th>
                <th scope="col" className="p-2 whitespace-nowrap">First-pass acceptance</th>
                <th scope="col" className="p-2">Blocking causes</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr className="border-b align-top last:border-b-0" key={row.label}>
                  <th scope="row" className="p-2 font-medium whitespace-nowrap">{row.label}</th>
                  <td className="p-2">{row.items}</td>
                  <td className="p-2">{row.unknown_items ?? 0}</td>
                  {REVIEW_ROUNDS.map((round) => <td className="p-2" key={round}>{row.rounds[round]}</td>)}
                  <td className="p-2">{row.median_rounds ?? "Unavailable"}</td>
                  <td className="p-2 whitespace-nowrap">{reviewFirstPass(row)}</td>
                  <td className="p-2 min-w-28 wrap-anywhere">
                    {row.causes.length ? (
                      <ul>
                        {row.causes.map(({ cause, count }) => (
                          <li key={JSON.stringify(cause)}>{reviewCause(cause)} · {count}</li>
                        ))}
                      </ul>
                    ) : "None"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </details>
  );
}
