import { useId, useState } from "react";
import { AlertTriangle, Hourglass, Info } from "lucide-react";
import type { DependencyBlocker, DependencyInfo } from "@/types/factory";
import { anchor } from "./styles";

type Issue = { repository: string; number: number; url: string };

const NAMES = /((?:[\w.-]+\/[\w.-]+)?#\d+)/;
const fullName = (issue: Issue) => `${issue.repository}#${issue.number}`;

// A blocker that this reader may not see has no repository, number or address, so it never becomes a link.
function visibleIssue({ hidden, repository, number, url }: DependencyBlocker): Issue[] {
  return hidden || !repository || !number || !url ? [] : [{ repository, number, url }];
}

/** A text of the API. Each of `issues` that it names becomes a link, and one that it does not name follows it. */
function LinkedText({ text, issues }: { text: string; issues: Issue[] }) {
  const parts = text.split(NAMES); // the names have the odd places
  const urls = new Map<string, string>();
  const unnamed: Issue[] = [];
  for (const issue of issues) {
    const name = [fullName(issue), `#${issue.number}`].find((each) => parts.includes(each));
    if (name) urls.set(name, issue.url);
    else unnamed.push(issue);
  }
  const link = (name: string, url: string, key: number | string) => (
    <a key={key} className={anchor} href={url} target="_blank" rel="noreferrer">{name}</a>
  );
  return (
    <>
      {parts.map((part, index) => (urls.has(part) ? link(part, urls.get(part)!, index) : part))}
      {unnamed.map((issue, index) => [index ? ", " : ": ", link(fullName(issue), issue.url, issue.url)])}
    </>
  );
}

function nameOf(blocker: DependencyBlocker, issue: Issue) {
  return blocker.text.match(NAMES)?.[0] ?? fullName(issue);
}

/** Why work waits, or what someone must do, in the words of the API. `all` lists every blocker without a button. */
export function DependencyReason({ info, all = false }: { info: DependencyInfo; all?: boolean }) {
  const [open, setOpen] = useState(false);
  const listId = useId();
  const { cycle, reason, state } = info;
  const blockers = [...info.blockers].sort((a, b) => Number(a.hidden) - Number(b.hidden));
  // The first line names these. A plain wait names two, a cycle its issues, another reason the first one with its text.
  const waits = state === "held" && reason === "blocked" ? blockers.filter((each) => !each.hidden).slice(0, 2) : [];
  const named = waits.length === 2 ? waits
    : reason === "cycle" ? blockers.filter((each) => cycle?.issues.some((issue) => issue.url === each.url))
      : blockers.filter((each) => each.text === info.text).slice(0, 1);
  const rest = blockers.filter((each) => !named.includes(each));
  const listed = all ? (blockers.length > 1 ? blockers : []) : open ? rest : [];
  const text = waits.length === 2
    ? `Waiting for ${waits.flatMap((each) => visibleIssue(each).map((issue) => nameOf(each, issue))).join(rest.length ? ", " : " and ")}`
    : info.text;
  const waiting = state === "held" && (reason === "blocked" || reason === "links_unread");
  const Icon = state === "warning" ? Info : waiting ? Hourglass : AlertTriangle;
  return (
    <div data-dependency-reason className="flex min-w-0 items-start gap-1.5 text-xs">
      <Icon aria-hidden="true" className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <div className="min-w-0 space-y-1 wrap-anywhere">
        <p>
          <LinkedText text={text} issues={reason === "cycle" && cycle ? cycle.issues : named.flatMap(visibleIssue)} />
          {rest.length > 0 && (
            <>
              {" and "}
              {all ? `${rest.length} more` : (
                <button type="button" className={anchor} aria-expanded={open} aria-controls={listId}
                  onClick={() => setOpen((value) => !value)}>
                  {rest.length} more
                </button>
              )}
            </>
          )}
        </p>
        {cycle && reason !== "cycle" && <p><LinkedText text={cycle.text} issues={cycle.issues} /></p>}
        {listed.length > 0 && (
          <ul id={listId} aria-label={all ? "All blockers" : "Other blockers"} className="list-disc space-y-1 pl-4">
            {listed.map((each, index) => (
              <li key={index}>
                <LinkedText text={each.text} issues={visibleIssue(each)} />
                {each.title && <span className="text-muted-foreground"> {each.title}</span>}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
