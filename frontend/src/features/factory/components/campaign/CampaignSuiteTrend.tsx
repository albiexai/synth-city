import type { CampaignSuiteGrowth, SuiteCount, SuiteCountUnit, SuiteDay } from "@/types/factory";

// #1924 (#1580 part 4b-ii): the daily trend of the campaign's test suites, from the snapshot's suite growth. A figure that is not
// recorded reads "Unknown", never zero.
const number = new Intl.NumberFormat("en-GB");
const UNIT: Record<SuiteCountUnit, string> = { test_cases: "test cases", test_definitions: "test definitions" };
const SOURCE: Record<SuiteCount["source"], string> = { report: "from test reports", check_output: "from check output", source: "counted from source" };
const minutes = (seconds: number | null | undefined) => (seconds == null ? "Unknown" : (seconds / 60).toFixed(1));
const DAY = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });

/** The sources of one unit's counts on one date: the counts the repositories recorded for that date, not the campaign's endpoints. */
function daySources(growth: CampaignSuiteGrowth, date: string, unit: SuiteCountUnit): string {
  const sources = new Set<string>();
  for (const row of growth.repositories) {
    for (const count of Object.values(row.daily?.find((day) => day.date === date)?.suite_counts ?? {})) {
      if (count && count.unit === unit) sources.add(SOURCE[count.source]);
    }
  }
  return sources.size === 0 ? "source not recorded" : [...sources].join(", ");
}

/** One row of the daily table: every unit with a known size that day with its sources, and the slowest required suite's median. A
 * repository whose suite list is empty for any reason but "nothing configured" could not be read: its suites are unknown, not absent. */
function dayRow(growth: CampaignSuiteGrowth, day: SuiteDay) {
  const missing = growth.repositories.filter((row) => row.suites.length === 0 && !row.unknown_reasons?.includes("suites_not_configured")).length;
  const unread = missing ? `${missing} ${missing === 1 ? "repository" : "repositories"} could not be read` : "";
  const sizes = day.size.filter((total) => total.value !== null).map((total) =>
    `${number.format(total.value!)} ${UNIT[total.unit]} (${total.known_suites} of ${total.expected_suites} suites) · ${daySources(growth, day.date, total.unit)}`);
  const slow = day.slowest_required_suite;
  return {
    key: day.date,
    date: DAY.format(Date.parse(day.date)),
    sizes: sizes.length ? sizes : ["Unknown"],
    slowest: slow ? `${slow.suite} ${minutes(slow.median_seconds)} min (n = ${slow.n})${missing ? " (slowest observed)" : ""}`
      : missing ? "Unknown" : day.expected_required_suites === 0 ? "no required suite" : "Unknown",
    measured: [day.expected_required_suites > 0 ? `${day.known_required_suites} of ${day.expected_required_suites} required suites measured` : "", unread]
      .filter(Boolean).join(" · "),
  };
}

/** Closed by default, so it adds no length to the Analysis tab. Nothing without a daily series. */
export function DailyTrend({ growth }: { growth?: CampaignSuiteGrowth | null }) {
  const days = growth?.daily;
  if (!growth || !days?.length) return null;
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
              const row = dayRow(growth, day);
              return (
                <tr key={row.key} className="align-top">
                  <td className="pr-3 whitespace-nowrap">{row.date}</td>
                  <td className="pr-3">{row.sizes.map((size) => <span key={size} className="block">{size}</span>)}</td>
                  <td className="pr-3 wrap-anywhere">{row.slowest}</td>
                  <td>{row.measured}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="mt-1 text-xs text-muted-foreground wrap-anywhere">CI time: the median of the suite job's runs that day.</p>
    </details>
  );
}
