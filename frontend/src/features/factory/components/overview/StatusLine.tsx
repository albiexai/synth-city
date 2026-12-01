import { Link } from "react-router-dom";
import { buttonVariants } from "@/components/ui/button";
import type { OverviewResponse } from "@/types/factory";
import { statusSentence } from "./statusSentence";

const DOT = { on: "bg-primary", off: "bg-muted-foreground", warn: "bg-amber-500" } as const;

/** `onDetails` opens the Automation details: a warning says what is wrong, and the details say why. */
export function StatusLine({ data, teams, onDetails, detailsOpen = false }: {
  data: OverviewResponse; teams: number | null; onDetails?: () => void; detailsOpen?: boolean;
}) {
  const { tone, text } = statusSentence(data, teams);
  const [lead, ...rest] = text.split(/(?<=\.)\s/);
  return (
    <div className={`flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-card px-4 py-3 text-sm ${tone === "warn" ? "border-amber-500/60" : ""}`}>
      <p>
        <span aria-hidden="true" className={`mr-2 inline-block h-2 w-2 rounded-full ${DOT[tone as keyof typeof DOT]}`} />
        <strong>{lead}</strong> {rest.join(" ")}
      </p>
      {tone === "warn" && onDetails && (
        <button type="button" className={buttonVariants({ variant: "outline", size: "sm" })} aria-controls="automation-details"
          aria-expanded={detailsOpen} onClick={onDetails}>
          Automation details
        </button>
      )}
      {tone === "off" && (
        <Link className={buttonVariants({ variant: "outline", size: "sm" })} to="/teams">
          Open Teams
        </Link>
      )}
    </div>
  );
}
