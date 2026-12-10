import { Link } from "react-router-dom";
import type {
  CampaignSuiteGrowth, PullGrowthSummary, RepositoryGrowth, RepositoryListResponse, RepositoryProjection, RuntimeSummary,
  SnapshotReviews, SuiteCount, SuiteCountUnit, SuiteGrowth, SuiteGrowthTotal,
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
// #1889: minutes with one decimal. A time that is not recorded is Unknown, never 0.
const minutes = (seconds: number | null | undefined) => (seconds == null ? "Unknown" : (seconds / 60).toFixed(1));
const runs = (window: RuntimeSummary) => `${window.n}${window.unknown > 0 ? ` (${window.unknown} unknown)` : ""}`;
const pair = (first: number | null | undefined, last: number | null | undefined) => `${minutes(first)} → ${minutes(last)}`;

/** The CI time of a suite job in the first and the last two days, in minutes. Absent in a snapshot from before it was recorded. */
function CiTime({ first, last }: { first?: RuntimeSummary; last?: RuntimeSummary }) {
  if (!first || !last) return null;
  return (
    <p className="text-xs text-muted-foreground">
      CI time in minutes, first two days → last two days, from the suite job's runs: median {pair(first.median_seconds, last.median_seconds)}
      {" "}· p85 {pair(first.p85_seconds, last.p85_seconds)} · measured runs {runs(first)} → {runs(last)}
    </p>
  );
}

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

function End({ label, count }: { label: string; count: SuiteCount | null }) {
  return (
    <p>
      {label} {count === null ? <span className="font-semibold">Unknown</span> : (
        <>
          <span className="font-semibold">{number.format(count.value)} {UNIT[count.unit]}</span>
          <span className="block text-xs text-muted-foreground">{SOURCE[count.source]}</span>
        </>
      )}
    </p>
  );
}

function SuiteRow({ suite }: { suite: SuiteGrowth }) {
  const { start, end } = suite;
  const comparable = start !== null && end !== null && start.unit === end.unit;
  return (
    <li className="space-y-1 border-t pt-2 text-sm wrap-anywhere">
      <h5 className="font-semibold">{suite.name}</h5>
      <p className="text-xs text-muted-foreground">{suite.workflow} · {suite.job}{suite.required ? " · required" : ""}</p>
      {comparable ? (
        <>
          <p><Range start={start.value} end={end.value} change={suite.change} changePercent={suite.change_percent} unit={start.unit} /></p>
          <p className="text-xs text-muted-foreground">
            {start.source === end.source ? SOURCE[end.source] : `start ${SOURCE[start.source]} · end ${SOURCE[end.source]}`}
          </p>
        </>
      ) : (
        <>
          <End label="Start" count={start} />
          <End label="End" count={end} />
          <p className="text-xs text-muted-foreground">
            Unknown change · {start !== null && end !== null ? "the start and the end are not counted the same way" : "one end is not recorded"}
          </p>
        </>
      )}
      <CiTime first={suite.first_two_days} last={suite.last_two_days} />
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

const PAGE = (team: number) => `factory/repositories?limit=100&team_id=${team}`;
const sameRepository = (row: RepositoryProjection, repository: string) =>
  `${row.github.owner}/${row.github.name}`.toLowerCase() === repository.toLowerCase();

/** Reads the campaign team's repository list page by page. The link is shown only when exactly one of its scopes has this owner and name. */
function SettingsLink({ repository, team, cursor = null, found = [] }: { repository: string; team: number | null; cursor?: string | null; found?: number[] }) {
  const page = useObservation<RepositoryListResponse>(team === null ? null : cursor ? `${PAGE(team)}&cursor=${encodeURIComponent(cursor)}` : PAGE(team), false);
  if (team === null) return <p className="text-xs text-muted-foreground">The campaign's team is not known here, so there is no settings link.</p>;
  if (!page.data) return page.error ? <p className="text-xs text-muted-foreground">The repository list could not be read, so there is no settings link.</p> : null;
  const scopes = [...found, ...page.data.repositories.filter((row) => sameRepository(row, repository)).map((row) => row.scope_id)];
  if (page.data.has_more && page.data.next_cursor) return <SettingsLink repository={repository} team={team} cursor={page.data.next_cursor} found={scopes} />;
  const ids = [...new Set(scopes)];
  if (ids.length === 1) return <Link className={`${anchor} text-sm`} to={`/repositories/${ids[0]}`}>Open the scope settings of {repository} ›</Link>;
  return (
    <p className="text-xs text-muted-foreground">
      {ids.length === 0 ? "The campaign's team has no scope for this repository." : "More than one scope of the campaign's team has this repository. Open it from Repositories."}
    </p>
  );
}

function Repository({ row, team }: { row: RepositoryGrowth; team: number | null }) {
  const unconfigured = row.unknown_reasons.includes("suites_not_configured");
  const other = row.unknown_reasons.filter((reason) => reason !== "suites_not_configured");
  return (
    <div role="group" aria-label={row.repository} className="space-y-3 border-t pt-3">
      <h4 className="text-sm font-semibold wrap-anywhere">{row.repository}</h4>
      {unconfigured ? (
        <div className="space-y-1">
          <p className="text-sm">Suites not configured</p>
          <SettingsLink repository={row.repository} team={team} />
        </div>
      ) : (
        <>
          <Totals label="Repository total" totals={row.size} />
          {row.suites.length === 0
            ? <p className="text-sm text-muted-foreground">Unknown · no suite size is recorded.</p>
            : <ul className="space-y-2" aria-label={`Suites of ${row.repository}`}>{row.suites.map((suite) => <SuiteRow key={`${suite.name}/${suite.job}`} suite={suite} />)}</ul>}
          {row.pulls.map((summary) => <Pulls key={summary.unit} summary={summary} />)}
          {row.suites.some((suite) => suite.first_two_days) && (
            <p className="text-xs text-muted-foreground">Only runs with at least one test count in the CI time.</p>
          )}
        </>
      )}
      {other.length > 0 && <p className="text-xs text-muted-foreground">Unknown parts: {[...new Set(other.map(reasonText))].join(", ")}</p>}
    </div>
  );
}

/** Net tests per 100 changed lines, per unit. Unknown when no pull request has both a count and its changed lines. */
function netTests(pulls: PullGrowthSummary[]) {
  return pulls.filter((summary) => summary.net_tests_per_100_lines != null).map((summary) => {
    const rated = summary.pulls_with_changed_lines;
    const sample = rated === undefined ? "" : ` (from ${rated} of ${summary.expected_pulls} merged pull requests)`;
    return `${summary.net_tests_per_100_lines!.toFixed(1)} net ${UNIT[summary.unit]} per 100 changed lines${sample}`;
  });
}

/** The review items behind the median. ``items`` counts only the measured ones; ``unknown_items`` are those with no recorded rounds. */
function measured(reviews?: SnapshotReviews | null) {
  const items = reviews?.overall.items ?? 0;
  const unknown = reviews?.overall.unknown_items ?? 0;
  return unknown > 0 ? `${items} items measured, ${unknown} unknown` : `${items} items measured`;
}

/** Growth against value (#1889): net tests per 100 changed lines beside the review rounds per item. Rounds are Unknown, never 0. */
function ValueLine({ pulls, reviews }: { pulls: PullGrowthSummary[]; reviews?: SnapshotReviews | null }) {
  const lines = netTests(pulls);
  const median = reviews?.overall.median_rounds ?? null;
  return (
    <div role="group" aria-label="Growth against value" className="space-y-1 text-sm">
      <p>{lines.length > 0 ? lines.join(" · ") : "Net tests per 100 changed lines: Unknown"}</p>
      <p>
        {median === null ? "Review rounds per item: Unknown"
          : `Median ${median} review ${median === 1 ? "round" : "rounds"} per item (${measured(reviews)})`}
      </p>
    </div>
  );
}

function Total({ total }: { total: SuiteGrowthTotal }) {
  return (
    <div className="text-sm">
      <dt className="text-xs text-muted-foreground">{UNIT[total.unit][0].toUpperCase() + UNIT[total.unit].slice(1)}</dt>
      <dd>
        <Range start={total.start} end={total.end} change={total.change} changePercent={total.change_percent} unit={total.unit} />
        <span className="block text-xs text-muted-foreground">
          {total.known_suites < total.expected_suites
            ? `partial: ${total.known_suites} of ${total.expected_suites} suites known, change unknown for ${total.expected_suites - total.known_suites}`
            : `${total.known_suites} of ${total.expected_suites} suites known`}
        </span>
      </dd>
    </div>
  );
}

function Totals({ label, totals, children }: { label: string; totals: SuiteGrowthTotal[]; children?: React.ReactNode }) {
  const known = totals.filter((total) => total.known_suites > 0);
  return (
    <div role="group" aria-label={label} className="space-y-1">
      <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {known.length === 0
          ? <p className="text-sm text-muted-foreground">Unknown · no suite size is recorded.</p>
          : known.map((total) => <Total key={total.unit} total={total} />)}
      </dl>
      {children}
    </div>
  );
}

/** ``team`` is the campaign's team id, or null when the team was retired. It picks the scope that a settings link opens. */
export function CampaignSuites({ growth, team, version, reviews }: {
  growth?: CampaignSuiteGrowth | null; team: number | null; version?: number | null; reviews?: SnapshotReviews | null;
}) {
  return (
    <section aria-label="Test growth" className="space-y-3">
      <h4 className="text-sm font-semibold">Test growth</h4>
      {growth == null ? (
        <p className="text-sm text-muted-foreground">Unknown · test growth is measured when the snapshot is frozen.</p>
      ) : (
        <>
          {version != null && (
            <p data-testid="suite-growth-source" className="text-xs text-muted-foreground">
              {version === 1 ? "Measured when the snapshot was frozen (version 1)." : `From the Director's recomputation (version ${version}).`}
            </p>
          )}
          <Totals label="Campaign total" totals={growth.size}>
            <p className="text-xs text-muted-foreground">
              {growth.repositories_with_counts} of {growth.expected_repositories} repositories have counts
            </p>
          </Totals>
          {(reviews != null || growth.pulls.some((summary) => summary.net_tests_per_100_lines !== undefined)) && (
            <ValueLine pulls={growth.pulls} reviews={reviews} />
          )}
          {growth.repositories.map((row) => <Repository key={row.repository} row={row} team={team} />)}
        </>
      )}
    </section>
  );
}
