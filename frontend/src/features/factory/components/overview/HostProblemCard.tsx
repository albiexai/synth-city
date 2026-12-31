import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { apiFetch } from "@/lib/api";
import { parseServerTime } from "@/lib/serverTime";
import { amount, hostView, STALE_MS, type HostReport } from "@/features/host/hostReport";
import { anchor } from "../styles";

export type HostProblem = { level: "warning" | "critical"; holding: boolean };
type CompactReport = HostReport & { observed_at: string };
const clockNow = () => ({ wall: Date.now(), mono: performance.now() });

function neutralTitle(problem: HostProblem) {
  return problem.holding ? "New work is on hold: the factory’s computer has a problem"
    : "The factory’s computer has a problem";
}

function signalDetails(report: CompactReport, now: number): string[] {
  return ["memory", "swap"].flatMap(reason => {
    if (!report.current_levels.some(level => level.reason === reason)) return [];
    const sample = report.readings.find(row => row.kind === reason);
    const at = sample ? parseServerTime(sample.observed_at).getTime() : NaN;
    const values = sample?.values;
    if (!values || !(now - at >= 0 && now - at < STALE_MS) || !Number.isFinite(values.free_bytes) || values.free_bytes < 0) {
      return [`${reason === "memory" ? "Memory" : "Swap"} cannot be read.`];
    }
    if (reason === "memory") return [`${amount(values.free_bytes / 1024 ** 2)} MiB available.`];
    return values.total_bytes > 0 && values.free_bytes <= values.total_bytes
      ? [`Swap: ${amount(100 * (values.total_bytes - values.free_bytes) / values.total_bytes)}% used.`]
      : ["Swap cannot be read."];
  });
}

function AdminHostProblem({ problem }: { problem: HostProblem }) {
  const [read, setRead] = useState<{ report: CompactReport | null; serverAt: number | null; readAt: number;
    mono: number; failed: boolean; problem: HostProblem | null }>({
    report: null, serverAt: null, readAt: 0, mono: 0, failed: false, problem: null,
  });
  const [clock, setClock] = useState(clockNow);
  useEffect(() => {
    const controller = new AbortController();
    const sent = clockNow();
    // Each successful public health poll or explicit Refresh supplies a new problem object.
    void apiFetch("health/host?summary=true", { signal: controller.signal, cache: "no-store" }).then(async response => {
      if (!response.ok) throw new Error("Host details unavailable");
      const report = await response.json() as CompactReport;
      if (controller.signal.aborted) return;
      const date = Date.parse(response.headers.get("date") ?? "");
      // The compact response also carries the server's own snapshot time.
      const snapshot = parseServerTime(report.observed_at).getTime();
      const serverAt = Number.isFinite(date)
        ? (Number.isFinite(snapshot) && Math.abs(date - snapshot) < 1000 ? Math.max(date, snapshot) : date)
        : Number.isFinite(snapshot) ? snapshot : null;
      setClock(clockNow());
      setRead({ report, serverAt, readAt: sent.wall, mono: sent.mono, failed: false, problem });
    }).catch(() => {
      if (!controller.signal.aborted) setRead(value => ({ ...value, failed: true }));
    });
    return () => controller.abort();
  }, [problem]);
  useEffect(() => {
    const timer = window.setInterval(() => setClock(clockNow()), 10_000);
    return () => window.clearInterval(timer);
  }, []);

  const elapsed = Math.max(0, clock.wall - read.readAt, clock.mono - read.mono);
  const sameProblem = read.problem?.holding === problem.holding && read.problem?.level === problem.level;
  const report = sameProblem && !read.failed && elapsed <= STALE_MS ? read.report : null;
  const snapshot = report ? parseServerTime(report.observed_at).getTime() : NaN;
  const now = read.serverAt === null ? NaN : read.serverAt + elapsed;
  const fresh = report && now - snapshot >= 0 && now - snapshot < STALE_MS;
  // An immediate memory hold or exception needs a confirmed level to be a reason for this card.
  const confirmed = (source: string, reason: string) => report?.current_levels.some(level =>
    level.source_key === source && level.reason === reason && level.level === "critical");
  const view = fresh && report.current_readings && hostView({ ...report,
    current_holds: { ...report.current_holds,
      held: report.current_holds.held.filter(([source, reason]) => confirmed(source, reason)),
      excepted: report.current_holds.excepted?.filter(item => confirmed(item.source_key, item.reason)),
    },
  }, { serverAt: read.serverAt, readAt: read.readAt, elapsed, failed: false }).state;
  const known = view && view.tone !== "ok" && view.tone !== "unknown";
  const lines = fresh ? signalDetails(report, now) : [];
  return <>
    <h3 className="font-semibold">{known ? view.title : neutralTitle(problem)}</h3>
    {known ? view.lines.map(line => <p key={line} className="text-sm wrap-break-word">{line}</p>)
      : <p className="text-sm">{!read.report && !read.failed ? "Reading current host details…" : "Current host details are unavailable."}</p>}
    {lines.map(line => <p key={line} className="text-sm">{line}</p>)}
    <Link to="/host" className={anchor}>Open Host</Link>
  </>;
}

export function HostProblemCard({ problem, admin }: { problem: HostProblem; admin: boolean }) {
  return (
    <section aria-label="Host problem" className={`rounded-lg border-2 bg-card p-4 space-y-2 ${problem.holding ? "border-destructive" : "border-warning"}`}>
      {admin ? <AdminHostProblem problem={problem} /> : <>
        <h3 className="font-semibold">{neutralTitle(problem)}</h3>
        {problem.holding && <p className="text-sm">Work that is already running continues. An admin must look at it.</p>}
      </>}
    </section>
  );
}
