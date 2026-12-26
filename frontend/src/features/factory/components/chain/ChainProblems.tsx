import { AlertTriangle } from "lucide-react";
import type { CampaignChainResponse, ChainProblem, ChainState } from "@/types/factory";
import { anchor } from "../styles";

// The words of the approved mockup (DP-V1b).
const chainStates: Record<ChainState, string> = {
  delivered: "Delivered",
  under_way: "Under way",
  ready: "Ready",
  blocked: "Blocked",
  label_missing: "Label missing",
  needs_attention: "Needs attention",
};

/** The problems of the chain and the issues that have no place in it, as text with links. */
export function ChainProblems({ data }: { data: CampaignChainResponse }) {
  const { problems, unplaced } = data;
  if (!problems.length && !unplaced.length) return null;
  const urls = new Map([...data.stations, ...unplaced].map((issue) => [issue.issue_number, issue.url]));
  const issue = (number: number) => (
    <a key={number} className={anchor} href={urls.get(number)} target="_blank" rel="noreferrer">#{number}</a>
  );
  const issueList = (numbers: number[]) => numbers.flatMap((number, index) => [index ? ", " : "", issue(number)]);
  const sentence = ({ reason, text, issue_numbers: numbers, blocker }: ChainProblem) => {
    // The controller's sentence about a cycle names its issues. Each name becomes a link.
    if (reason === "cycle") {
      return text.split(/(#\d+)/).map((part) => {
        const number = Number(part.slice(1));
        return part.startsWith("#") && numbers.includes(number) ? issue(number) : part;
      });
    }
    if (reason !== "blocker_cancelled") return [text, ": ", ...issueList(numbers)];
    return [
      blocker?.url
        ? <a key="blocker" className={anchor} href={blocker.url} target="_blank" rel="noreferrer">{text}</a>
        : text,
      ". It holds ", ...issueList(numbers), ".",
    ];
  };
  return (
    <section className="space-y-3 rounded-lg border border-warning bg-card p-3 text-sm wrap-break-word">
      {problems.length > 0 && (
        <div>
          <h3 className="flex items-center gap-2 font-semibold">
            <AlertTriangle aria-hidden="true" className="h-4 w-4" />Problems ({problems.length})
          </h3>
          <ul aria-label="Problems" className="list-disc space-y-1 pl-5">
            {problems.map((problem, index) => <li key={index}>{sentence(problem)}</li>)}
          </ul>
        </div>
      )}
      {unplaced.length > 0 && (
        <div>
          <h3 className="font-semibold">Not placed ({unplaced.length})</h3>
          <ul aria-label="Not placed" className="list-disc space-y-1 pl-5">
            {unplaced.map((each) => (
              <li key={each.issue_number}>
                {issue(each.issue_number)} {each.title}
                <span className="text-muted-foreground"> · {chainStates[each.state]}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
