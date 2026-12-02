import type { CampaignSuiteGrowth, SuiteCount, SuiteCountUnit, SuiteDay } from "@/types/factory";

// #1924 (#1580 part 4b-ii): the daily trend of the campaign's test suites, from the snapshot's suite growth. A figure that is not
// recorded reads "Unknown", never zero.
const number = new Intl.NumberFormat("en-GB");
const UNIT: Record<SuiteCountUnit, string> = { test_cases: "test cases", test_definitions: "test definitions" };
const SOURCE: Record<SuiteCount["source"], string> = { report: "from test reports", check_output: "from check output", source: "counted from source" };
const minutes = (seconds: number | null | undefined) => (seconds == null ? "Unknown" : (seconds / 60).toFixed(1));
const DAY = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });

/** The recorded sources of the counts, per unit, over every suite of every repository. */
function sources(growth: CampaignSuiteGrowth): string {
  const byUnit = new Map<SuiteCountUnit, Set<string>>();
  for (const row of growth.repositories) {
    for (const suite of row.suites) {
      for (const count of [suite.start, suite.end]) {
        if (count) byUnit.set(count.unit, (byUnit.get(count.unit) ?? new Set()).add(SOURCE[count.source]));
      }
    }
  }
  return [...byUnit].map(([unit, set]) => `${UNIT[unit]} ${[...set].join(", ")}`).join("; ") || "source not recorded";
}

/** One row of the daily table: every unit with a known size that day, and the slowest required suite's median. */
function dayRow(day: SuiteDay, unreadable: boolean) {
  const sizes = day.size.filter((total) => total.value !== null)
    .map((total) => `${number.format(total.value!)} ${UNIT[total.unit]} (${total.known_suites} of ${total.expected_suites} suites)`);
  const slow = day.slowest_required_suite;
  return {
    key: day.date,
    date: DAY.format(Date.parse(day.date)),
    sizes: sizes.length ? sizes : ["Unknown"],
    slowest: unreadable ? "Unknown" : day.expected_required_suites === 0 ? "no required suite"
      : slow ? `${slow.suite} ${minutes(slow.median_seconds)} min (n = ${slow.n})` : "Unknown",
    measured: unreadable || day.expected_required_suites === 0 ? null : `${day.known_required_suites} of ${day.expected_required_suites} required suites measured`,
  };
}

/** Closed by default, so it adds no length to the Analysis tab. Nothing without a daily series. */
export function DailyTrend({ growth }: { growth?: CampaignSuiteGrowth | null }) {
  const days = growth?.daily;
  if (!growth || !days?.length) return null;
  const unreadable = growth.repositories.some((row) => row.unknown_reasons?.includes("repository_suite_evidence_unavailable"));
  return (
    <details className="text-sm">
      <summary className="w-fit cursor-pointer">Test suite size and CI time by day</summary>
      <div className="mt-2 overflow-x-auto">
        <table aria-label="Test suite size and CI time by day" className="w-full text-left text-xs">
          <thead>
            <tr>
              <th className="pr-3 font-medium">Day (UTC)</th><th className="pr-3 font-medium">Tests</th>
              <th className="pr-3 font-medium">Slowest required suite (median of that day's runs)</th><th className="font-medium">Measured</th>
            </tr>
          </thead>
          <tbody>
            {days.map((day) => {
              const row = dayRow(day, unreadable);
              return (
                <tr key={row.key} className="align-top">
                  <td className="pr-3 whitespace-nowrap">{row.date}</td>
                  <td className="pr-3">{row.sizes.map((size) => <span key={size} className="block">{size}</span>)}</td>
                  <td className="pr-3 wrap-anywhere">{row.slowest}</td>
                  <td>{row.measured ?? ""}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="mt-1 text-xs text-muted-foreground wrap-anywhere">Counts: {sources(growth)}. CI time: the median of the suite job's runs that day.</p>
    </details>
  );
}
