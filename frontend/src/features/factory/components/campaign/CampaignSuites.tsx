import { Link } from "react-router-dom";
import type {
  CampaignSuiteGrowth, PullGrowthSummary, RepositoryGrowth, RepositoryListResponse, SuiteCount, SuiteCountUnit, SuiteGrowth,
  SuiteGrowthTotal,
} from "@/types/factory";
import { useObservation } from "../../reads";
import { anchor } from "../styles";
import { reasonText } from "./campaignReasons";

// #1860 (#1580 part 4a): how much each repository's test suites grew during the campaign. Every figure names its source.
// A figure that is not recorded reads "Unknown", never zero.
const number = new Intl.NumberFormat("en-GB");
const UNIT: Record<SuiteCountUnit, string> = { test_cases: "test cases", test_definitions: "test definitions" };
const SOURCE: Record<SuiteCount["source"], string> = {
  report: "from test reports", check_output: "from check output", source: "counted from source",
};
const signed = (value: number) => `${value > 0 ? "+" : value < 0 ? "−" : ""}${number.format(Math.abs(value))}`;
const percent = (value: number | null) => (value === null ? "" : `, ${value > 0 ? "+" : value < 0 ? "−" : ""}${Math.abs(value).toFixed(1)}%`);
const BAND_ORDER = ["below 0", "0", "1–5", "6–20", "over 20"];
const pullNumber = (url: string) => `#${url.split("/").pop()}`;

function Range({ start, end, change, changePercent, unit }: {
  start: number | null; end: number | null; change: number | null; changePercent: number | null; unit?: SuiteCountUnit;
}) {
  if (start === null || end === null || change === null) return <span className="font-semibold">Unknown</span>;
  return (
    <>
      <span className="font-semibold">{number.format(start)} → {number.format(end)}{unit && ` ${UNIT[unit]}`}</span>
      <span> ({signed(change)}{percent(changePercent)})</span>
    </>
  );
}

function SuiteRow({ suite }: { suite: SuiteGrowth }) {
  const { start, end } = suite;
  const unit = (end ?? start)?.unit;
  const comparable = start !== null && end !== null && start.unit === end.unit;
  return (
    <li className="space-y-1 border-t pt-2 text-sm wrap-anywhere">
      <h5 className="font-semibold">{suite.name}</h5>
      <p className="text-xs text-muted-foreground">{suite.workflow} · {suite.job}{suite.required ? " · required" : ""}</p>
      <p>
        <Range start={comparable ? start.value : null} end={comparable ? end.value : null} change={comparable ? suite.change : null}
          changePercent={suite.change_percent} unit={comparable ? unit : undefined} />
      </p>
      <p className="text-xs text-muted-foreground">
        {comparable
          ? start.source === end.source ? SOURCE[end.source] : `start ${SOURCE[start.source]} · end ${SOURCE[end.source]}`
          : "Unknown · the start and the end are not counted the same way"}
      </p>
    </li>
  );
}

function Pulls({ summary }: { summary: PullGrowthSummary }) {
  if (summary.bands === null) {
    return <p className="text-sm text-muted-foreground">{UNIT[summary.unit]}: Unknown · no merged pull request has a count.</p>;
  }
  const bands = summary.bands;
  return (
    <div className="space-y-2 text-sm">
      <p className="font-semibold">
        {UNIT[summary.unit][0].toUpperCase() + UNIT[summary.unit].slice(1)} added per merged pull request
      </p>
      <p className="text-xs text-muted-foreground">
        {summary.known_pulls} of {summary.expected_pulls} pull requests known{summary.median !== null && ` · median ${summary.median}`}
      </p>
      <ul className="flex flex-wrap gap-x-4 gap-y-1" aria-label={`Bands of ${UNIT[summary.unit]} added`}>
        {BAND_ORDER.filter((band) => band in bands).map((band) => <li key={band}>{band}: <span className="font-semibold">{bands[band]}</span></li>)}
      </ul>
      {summary.top.length > 0 && (
        <ul className="space-y-1" aria-label={`Largest pull requests by ${UNIT[summary.unit]} added`}>
          {summary.top.map((pull) => (
            <li key={pull.url}><a className={anchor} href={pull.url}>{pullNumber(pull.url)}</a> {signed(pull.net_tests)}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

function SettingsLink({ repository }: { repository: string }) {
  const options = useObservation<RepositoryListResponse>("factory/repositories?limit=100");
  const [owner, name] = repository.toLowerCase().split("/");
  const scope = (options.data?.repositories ?? []).find((row) => row.github.owner.toLowerCase() === owner && row.github.name.toLowerCase() === name);
  return scope ? <Link className={`${anchor} text-sm`} to={`/repositories/${scope.scope_id}`}>Open the scope settings of {repository} ›</Link> : null;
}

function Repository({ row }: { row: RepositoryGrowth }) {
  const unconfigured = row.unknown_reasons.includes("suites_not_configured");
  const other = row.unknown_reasons.filter((reason) => reason !== "suites_not_configured");
  return (
    <div role="group" aria-label={row.repository} className="space-y-3 border-t pt-3">
      <h4 className="text-sm font-semibold wrap-anywhere">{row.repository}</h4>
      {unconfigured ? (
        <div className="space-y-1">
          <p className="text-sm">Suites not configured</p>
          <SettingsLink repository={row.repository} />
        </div>
      ) : (
        <>
          {row.suites.length === 0
            ? <p className="text-sm text-muted-foreground">Unknown · no suite size is recorded.</p>
            : <ul className="space-y-2" aria-label={`Suites of ${row.repository}`}>{row.suites.map((suite) => <SuiteRow key={`${suite.name}/${suite.job}`} suite={suite} />)}</ul>}
          {row.pulls.map((summary) => <Pulls key={summary.unit} summary={summary} />)}
        </>
      )}
      {other.length > 0 && <p className="text-xs text-muted-foreground">Unknown parts: {[...new Set(other.map(reasonText))].join(", ")}</p>}
    </div>
  );
}

function Total({ total }: { total: SuiteGrowthTotal }) {
  return (
    <div className="text-sm">
      <dt className="text-xs text-muted-foreground">{UNIT[total.unit][0].toUpperCase() + UNIT[total.unit].slice(1)}</dt>
      <dd>
        <Range start={total.start} end={total.end} change={total.change} changePercent={total.change_percent} unit={total.unit} />
        <span className="block text-xs text-muted-foreground">{total.known_suites} of {total.expected_suites} suites known</span>
      </dd>
    </div>
  );
}

export function CampaignSuites({ growth }: { growth?: CampaignSuiteGrowth | null }) {
  const totals = (growth?.size ?? []).filter((total) => total.known_suites > 0);
  return (
    <section aria-label="Test growth" className="space-y-3">
      <h4 className="text-sm font-semibold">Test growth</h4>
      {growth == null ? (
        <p className="text-sm text-muted-foreground">Unknown · test growth is measured when the snapshot is frozen.</p>
      ) : (
        <>
          <div role="group" aria-label="Campaign total" className="space-y-1">
            <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {totals.length === 0
                ? <p className="text-sm text-muted-foreground">Unknown · no suite size is recorded.</p>
                : totals.map((total) => <Total key={total.unit} total={total} />)}
            </dl>
            <p className="text-xs text-muted-foreground">
              {growth.repositories_with_counts} of {growth.expected_repositories} repositories have counts
            </p>
          </div>
          {growth.repositories.map((row) => <Repository key={row.repository} row={row} />)}
        </>
      )}
    </section>
  );
}
