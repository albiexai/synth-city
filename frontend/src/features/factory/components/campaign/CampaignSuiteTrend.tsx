import type { SuiteCountUnit, SuiteDay } from "@/types/factory";

// #1924 (#1580 part 4b-ii): the daily trend of the campaign's test suites, from the snapshot's suite growth. A figure that is not
// recorded reads "Unknown", never zero.
const number = new Intl.NumberFormat("en-GB");
const UNIT: Record<SuiteCountUnit, string> = { test_cases: "test cases", test_definitions: "test definitions" };
const minutes = (seconds: number | null | undefined) => (seconds == null ? "Unknown" : (seconds / 60).toFixed(1));
const DAY = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });

/** One row of the daily table: the campaign size that day and the slowest required suite's median. */
function dayRow(day: SuiteDay) {
  const size = day.size.find((total) => total.value !== null);
  const slow = day.slowest_required_suite;
  return {
    key: day.date,
    date: DAY.format(Date.parse(day.date)),
    size: size ? `${number.format(size.value!)} ${UNIT[size.unit]}` : "Unknown",
    slowest: day.expected_required_suites === 0 ? "no required suite"
      : slow ? `${slow.suite} ${minutes(slow.median_seconds)} min (n = ${slow.n})` : "Unknown",
    measured: day.expected_required_suites === 0 ? null : `${day.known_required_suites} of ${day.expected_required_suites} required suites measured`,
  };
}

/** Closed by default, so it adds no length to the Analysis tab. Nothing without a daily series. */
export function DailyTrend({ days }: { days?: SuiteDay[] }) {
  if (!days?.length) return null;
  return (
    <details className="text-sm">
      <summary className="w-fit cursor-pointer">Test suite size and CI time by day</summary>
      <div className="mt-2 overflow-x-auto">
        <table aria-label="Test suite size and CI time by day" className="w-full text-left text-xs">
          <thead>
            <tr><th className="pr-3 font-medium">Day (UTC)</th><th className="pr-3 font-medium">Tests</th><th className="pr-3 font-medium">Slowest required suite</th><th className="font-medium">Measured</th></tr>
          </thead>
          <tbody>
            {days.map((day) => {
              const row = dayRow(day);
              return (
                <tr key={row.key} className="align-top">
                  <td className="pr-3 whitespace-nowrap">{row.date}</td>
                  <td className="pr-3">{row.size}</td>
                  <td className="pr-3 wrap-anywhere">{row.slowest}</td>
                  <td>{row.measured ?? ""}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </details>
  );
}
