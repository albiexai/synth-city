import type { CampaignChainResponse } from "@/types/factory";
import { anchor } from "../styles";

const issues = (count: number) => `${count} ${count === 1 ? "issue" : "issues"}`;

/** The longest remaining chain, in words. It does not depend on the graph. */
export function ChainStrip({ data }: { data: CampaignChainResponse }) {
  const { longest, stations, unplaced, note } = data;
  const byNumber = new Map(stations.map((station) => [station.issue_number, station]));
  const delivered = longest.issue_numbers.filter((number) => byNumber.get(number)?.states.includes("delivered"));
  // Only a complete reading can say that nothing remains. An unknown is never shown as zero.
  const complete = note === null && !longest.incomplete;
  let headline = `Longest remaining chain: ${issues(longest.length)}`;
  if (!longest.length) headline = complete ? "No issue remains." : "The longest remaining chain is not known.";
  return (
    <section aria-label="Longest remaining chain" className="space-y-1 rounded-lg border bg-card p-3 text-sm">
      <p className="font-semibold">{headline}</p>
      {longest.length > 0 && (
        <ol className="flex flex-wrap gap-x-2">
          {longest.issue_numbers.map((number, index) => (
            <li key={number} className="flex gap-2">
              {index > 0 && <span aria-hidden="true" className="text-muted-foreground">→</span>}
              <a className={anchor} href={byNumber.get(number)?.url} target="_blank" rel="noreferrer">#{number}</a>
            </li>
          ))}
        </ol>
      )}
      <p className="text-muted-foreground">
        This counts issues, not time.
        {longest.length > 0 && stations.length > 0 && " The thick line in the graph is this chain."}
        {delivered.map((number) => ` #${number} is delivered and is not counted.`).join("")}
        {longest.length > 0 && longest.incomplete && (unplaced.length
          ? ` ${issues(unplaced.length)} ${unplaced.length === 1 ? "is" : "are"} not placed, so the chain can be longer.`
          : " Some links are not known, so the chain can be longer.")}
      </p>
    </section>
  );
}
