import { useLayoutEffect, useMemo, useRef } from "react";
import { cn } from "@/lib/utils";
import type { CampaignChainResponse, ChainOutside, ChainStation } from "@/types/factory";
import { anchor } from "../styles";
import { layoutChain, openingScroll, OUTSIDE_WIDTH, STATION } from "./chainLayout";
import { chainStates } from "./chainStates";

const card = "absolute flex flex-col justify-between rounded-lg border bg-card px-2.5 py-1.5 text-left text-xs";

function Station({ station, x, y }: { station: ChainStation; x: number; y: number }) {
  const state = chainStates[station.state];
  return (
    <button type="button" className={cn(card, state.station, "focus-visible:outline-2 focus-visible:outline-solid")}
      style={{ left: x, top: y, ...STATION }}>
      <span className="font-bold">#{station.issue_number}</span>
      <span className="line-clamp-2 leading-snug break-words">{station.title}</span>
      <span className={cn("flex items-center gap-1 font-semibold whitespace-nowrap", state.text)}>
        <state.icon aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
        {state.label}{station.state === "under_way" && station.owner ? ` · ${station.owner}` : ""}
      </span>
    </button>
  );
}

function OutsideStation({ outside, x, y, repository, holds }: {
  outside: ChainOutside; x: number; y: number; repository: string | undefined; holds: ChainStation[];
}) {
  // The controller's sentence about this blocker, as the station that it holds has it for this reader.
  const text = holds.flatMap((station) => station.dependencies?.blockers ?? []).find((blocker) =>
    outside.hidden ? blocker.hidden && blocker.reason === outside.reason : blocker.url === outside.url)?.text;
  const from = outside.repository === repository ? "" : outside.repository;
  const name = `${from}#${outside.issue_number}`;
  // "Waiting for" the named issue says no more than the card. Each other reason shows its sentence.
  const plain = outside.reason === "blocked";
  const line = outside.hidden || !plain ? text ?? outside.title : outside.title;
  const flag = chainStates[plain ? "blocked" : "needs_attention"];
  return (
    <div role="group" aria-label={`Outside blocker ${outside.hidden ? "that you cannot see" : name}`}
      tabIndex={outside.hidden ? 0 : undefined}
      className={cn(card, "border-dashed border-muted-foreground/60 text-[11px] focus-visible:outline-2")}
      style={{ left: x, top: y, width: OUTSIDE_WIDTH, height: STATION.height }}>
      {outside.hidden
        ? <span className="font-bold">Outside issue</span>
        : (
          // A long repository name is cut; the issue number always shows.
          <a className={cn(anchor, "flex font-bold")} href={outside.url} target="_blank" rel="noreferrer" title={name}>
            <span className="truncate">{from}</span><span>#{outside.issue_number}</span>
          </a>
        )}
      <span className="line-clamp-2 leading-snug break-words" title={line}>{line}</span>
      <span className={cn("flex items-center gap-1 text-xs font-semibold", flag.text)}>
        <flag.icon aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
        {outside.reason === "blocker_cancelled" ? "Cancelled" : "Outside"}
      </span>
    </div>
  );
}

/** The graph of the chain. It scrolls sideways inside its own box; the page does not. */
export function ChainGraph({ data }: { data: CampaignChainResponse }) {
  const layout = useMemo(() => layoutChain(data), [data]);
  const box = useRef<HTMLDivElement>(null);
  const start = useRef(layout.start);
  // Once, when the graph opens. A refresh keeps the place of the reader.
  useLayoutEffect(() => {
    if (box.current) box.current.scrollLeft = openingScroll(start.current, box.current.clientWidth);
  }, []);
  const repository = data.repositories.find((each) => each.scope_id === data.scope_id)?.repository;
  const byNumber = new Map(data.stations.map((station) => [station.issue_number, station]));
  return (
    <div className="space-y-2">
      <ul aria-label="States" className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
        {Object.entries(chainStates).map(([key, state]) => (
          <li key={key} className={cn("flex items-center gap-1", state.text)}>
            <state.icon aria-hidden="true" className="h-3.5 w-3.5" />{state.label}
          </li>
        ))}
      </ul>
      <div ref={box} role="group" aria-label="Chain graph" className="overflow-x-auto rounded-lg border bg-card">
        <div className="relative min-w-full" style={{ width: layout.width, height: layout.height }}>
          {layout.lanes.map((lane) => (
            <div key={lane.name} className="absolute inset-x-0 border-t" style={{ top: lane.top, height: lane.height }}>
              <b className="sticky left-2.5 mt-1 inline-block text-xs text-muted-foreground">{lane.name}</b>
            </div>
          ))}
          <svg aria-hidden="true" className="pointer-events-none absolute top-0 left-0 overflow-visible"
            width={layout.width} height={layout.height}>
            <defs>
              {[["chain-arrow", "fill-muted-foreground"], ["chain-arrow-longest", "fill-foreground"]].map(([id, fill]) => (
                <marker key={id} id={id} viewBox="0 0 8 8" refX="6" refY="4" markerWidth="9" markerHeight="9"
                  markerUnits="userSpaceOnUse" orient="auto">
                  <path d="M0 0 8 4 0 8z" className={fill} />
                </marker>
              ))}
            </defs>
            {layout.lines.map((line) => (
              <path key={line.link} data-link={line.link} d={line.d} fill="none"
                markerEnd={`url(#chain-arrow${line.longest ? "-longest" : ""})`}
                className={line.longest ? "chain-longest stroke-foreground stroke-[4.5px]" : "stroke-muted-foreground/70 stroke-[1.5px]"} />
            ))}
          </svg>
          {layout.stations.map(({ station, x, y }) => <Station key={station.issue_number} station={station} x={x} y={y} />)}
          {layout.outside.map(({ outside, x, y }) => (
            <OutsideStation key={outside.id} outside={outside} x={x} y={y} repository={repository}
              holds={outside.holds.flatMap((number) => byNumber.get(number) ?? [])} />
          ))}
        </div>
      </div>
    </div>
  );
}
