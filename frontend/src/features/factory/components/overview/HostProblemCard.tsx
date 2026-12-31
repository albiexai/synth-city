import { Link } from "react-router-dom";
import type { ReadState } from "../../reads";
import { anchor } from "../styles";

export type HostProblem = { level: "warning" | "critical"; holding: boolean };

export function HostProblemCard({ problem, admin, details }: {
  problem: HostProblem; admin: boolean; details: ReadState<unknown>;
}) {
  const title = problem.holding ? "New work is on hold: the factory’s computer has a problem"
    : "The factory’s computer has a problem";
  return (
    <section aria-label="Host problem" className={`rounded-lg border-2 bg-card p-4 space-y-2 ${problem.holding ? "border-destructive" : "border-amber-500/60"}`}>
      <h3 className="font-semibold">{title}</h3>
      {problem.holding && <p className="text-sm">Work that is already running continues. An admin must look at it.</p>}
      {admin && <>
        <p className="text-sm">{details.error ? "Current host details are unavailable." : "Reading current host details…"}</p>
        <Link to="/host" className={anchor}>Open Host</Link>
      </>}
    </section>
  );
}
