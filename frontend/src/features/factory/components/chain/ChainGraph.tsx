import { useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { CampaignChainResponse, ChainOutside, ChainStation } from "@/types/factory";
import { anchor } from "../styles";
import { ChainDetails } from "./ChainDetails";
import { layoutChain, openingScroll, OUTSIDE_WIDTH, STATION } from "./chainLayout";
import { neighbour, places, reach } from "./chainSelection";
import { chainStates } from "./chainStates";

const card = "absolute flex flex-col justify-between rounded-lg border bg-card px-2.5 py-1.5 text-left text-xs";

const dim = "chain-dim opacity-35";

/** How a place of the graph takes part in the roving focus: one of them is the Tab stop. */
type Roving = { "data-item": string; tabIndex: number; onFocus: () => void };

function Station({ station, x, y, pressed, dimmed, onSelect, roving }: {
  station: ChainStation; x: number; y: number; pressed: boolean; dimmed: boolean; onSelect: () => void; roving: Roving;
}) {
  const state = chainStates[station.state];
  return (
    <button type="button" {...roving} aria-pressed={pressed} onClick={onSelect}
      className={cn(card, state.station, "group focus-visible:z-10 focus-visible:outline-2 focus-visible:outline-solid", dimmed && dim,
        pressed && "outline-3 outline-offset-1 outline-primary outline-solid")}
      style={{ left: x, top: y, width: STATION.width, minHeight: STATION.height }}>
      <span className="font-bold">#{station.issue_number}</span>
      <span className="line-clamp-2 leading-snug break-words">{station.title}</span>
      <span className={cn("flex items-center gap-1 font-semibold group-focus-visible:flex-wrap", state.text)}>
        <state.icon aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
        <span className="whitespace-nowrap">{state.label}</span>
        {/* A long owner is cut short in the card. Keyboard focus shows all of it, and the card grows. */}
        {station.state === "under_way" && station.owner && (
          <span className="min-w-0 truncate group-focus-visible:break-all group-focus-visible:whitespace-normal">
            {` · ${station.owner}`}
          </span>
        )}
      </span>
    </button>
  );
}

function OutsideStation({ outside, x, y, repository, holds, dimmed, roving }: {
  outside: ChainOutside; x: number; y: number; repository: string | undefined; holds: ChainStation[];
  dimmed: boolean; roving: Roving;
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
      {...(outside.hidden ? roving : {})}
      className={cn(card, "border-dashed border-muted-foreground/60 text-[11px] focus-visible:outline-2", dimmed && dim)}
      style={{ left: x, top: y, width: OUTSIDE_WIDTH, height: STATION.height }}>
      {outside.hidden
        ? <span className="font-bold">Outside issue</span>
        : (
          // A long repository name is cut; the issue number always shows.
          <a {...roving} className={cn(anchor, "flex font-bold")} href={outside.url} target="_blank" rel="noreferrer" title={name}>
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
  const [folded, setFolded] = useState(false);
  const layout = useMemo(() => layoutChain(data, folded), [data, folded]);
  const box = useRef<HTMLDivElement>(null);
  const details = useRef<HTMLDivElement>(null);
  const opened = useRef<boolean>(undefined);
  // When the graph opens, and again on a fold, which moves the columns. A refresh keeps the place of the reader.
  useLayoutEffect(() => {
    if (!box.current || opened.current === folded) return;
    opened.current = folded;
    box.current.scrollLeft = openingScroll(layout.start, box.current.clientWidth);
  }, [folded, layout.start]);
  const repository = data.repositories.find((each) => each.scope_id === data.scope_id)?.repository;
  const byNumber = new Map(data.stations.map((station) => [station.issue_number, station]));

  const [selected, setSelected] = useState<number | null>(null);
  const [message, setMessage] = useState("");
  // A refresh can take the selected issue out of the chain. The choice goes too, so that it does not come back by itself.
  if (selected !== null && !byNumber.has(selected)) {
    setSelected(null);
    setMessage("Selection cleared.");
  }
  const visible = new Set(layout.stations.map(({ station }) => station.issue_number));
  const chosen = selected !== null && visible.has(selected) ? byNumber.get(selected) : undefined;
  const marked = chosen && reach(data.links, chosen.issue_number);
  // An outside blocker is before the selection when it holds the issue or one that is before it.
  const outsideBefore = new Set(marked && data.outside.filter((each) => each.holds.some((n) => marked.before.has(n)))
    .map((each) => each.id));
  const isMarked = (number: number) => !marked || marked.before.has(number) || marked.after.has(number);
  const isPath = (from: number | string, to: number) => typeof from === "string"
    ? outsideBefore.has(from) && marked!.before.has(to)
    : (marked!.before.has(from) && marked!.before.has(to)) || (marked!.after.has(from) && marked!.after.has(to));

  // One Tab stop: the place last focused, else the first unfinished issue, which is where the graph opens.
  const [active, setActive] = useState<string>();
  const items = places(layout);
  const first = layout.stations.find(({ station }) => !station.states.includes("delivered")) ?? layout.stations[0];
  const stop = items.some((item) => item.key === active) ? active : String(first?.station.issue_number);
  const roving = (key: string): Roving => ({ "data-item": key, tabIndex: key === stop ? 0 : -1, onFocus: () => setActive(key) });

  const focus = (key: string | number, options?: FocusOptions) =>
    box.current?.querySelector<HTMLElement>(`[data-item="${key}"]`)?.focus(options);
  const clear = () => {
    // The focus returns to the station when it would be lost with the details; the graph does not move for it.
    if (details.current?.contains(document.activeElement)) focus(selected!, { preventScroll: true });
    setSelected(null);
    setMessage("Selection cleared.");
  };
  const select = (number: number) => {
    if (number === selected) return clear();
    const { before, after } = reach(data.links, number);
    const count = (marks: Set<number>) => [...marks].filter((n) => visible.has(n)).length - 1;
    const outside = data.outside.filter((each) => each.holds.some((n) => before.has(n) && visible.has(n))).length;
    setSelected(number);
    setMessage(`#${number} selected. Marked: ${count(before) + outside} before it, ${count(after)} after it.`);
  };
  const fold = () => {
    if (selected !== null) clear();
    setFolded(!folded);
  };
  const escape = useRef(clear);
  useEffect(() => { escape.current = clear; });
  const open = chosen !== undefined;
  useEffect(() => {
    if (!open) return;
    const listen = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) escape.current();
    };
    document.addEventListener("keydown", listen);
    return () => document.removeEventListener("keydown", listen);
  }, [open]);
  const move = (event: KeyboardEvent) => {
    const from = (event.target as HTMLElement).dataset.item;
    if (!from || !event.key.startsWith("Arrow") || event.altKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    const to = neighbour(items, from, event.key);
    if (to) focus(to);
  };

  return (
    <div className="space-y-2">
      <p role="status" className="sr-only">{message}</p>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <ul aria-label="States" className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
          {Object.entries(chainStates).map(([key, state]) => (
            <li key={key} className={cn("flex items-center gap-1", state.text)}>
              <state.icon aria-hidden="true" className="h-3.5 w-3.5" />{state.label}
            </li>
          ))}
        </ul>
        <Button type="button" variant="outline" size="sm" aria-pressed={folded} onClick={fold}
          className="aria-pressed:border-primary aria-pressed:bg-accent motion-reduce:transition-none">
          Hide delivered
        </Button>
      </div>
      <div className={cn("flex flex-col gap-3 lg:flex-row lg:items-start", chosen && "max-lg:pb-[48vh]")}>
      <div ref={box} role="group" aria-label="Chain graph" onKeyDown={move}
        className="min-w-0 flex-1 overflow-x-auto rounded-lg border bg-card">
        <div className="relative min-w-full" style={{ width: layout.width, height: layout.height }}>
          {layout.lanes.map((lane) => (
            <div key={lane.name} className="absolute inset-x-0 border-t" style={{ top: lane.top, height: lane.height }}>
              <b className="sticky left-2.5 mt-1 inline-block text-xs text-muted-foreground">{lane.name}</b>
            </div>
          ))}
          <svg aria-hidden="true" className="pointer-events-none absolute top-0 left-0 overflow-visible"
            width={layout.width} height={layout.height}>
            <defs>
              {[["chain-arrow", "fill-muted-foreground"], ["chain-arrow-longest", "fill-foreground"],
                ["chain-arrow-sel", "fill-primary"]].map(([id, fill]) => (
                <marker key={id} id={id} viewBox="0 0 8 8" refX="6" refY="4" markerWidth="9" markerHeight="9"
                  markerUnits="userSpaceOnUse" orient="auto">
                  <path d="M0 0 8 4 0 8z" className={fill} />
                </marker>
              ))}
            </defs>
            {layout.lines.map((line) => {
              const sel = marked !== undefined && isPath(line.from, line.to);
              return (
                <path key={line.link} data-link={line.link} d={line.d} fill="none"
                  markerEnd={`url(#chain-arrow${sel ? "-sel" : line.longest ? "-longest" : ""})`}
                  className={cn(line.longest ? "chain-longest stroke-foreground stroke-[4.5px]" : "stroke-muted-foreground/70 stroke-[1.5px]",
                    sel ? "chain-sel stroke-primary" : marked && dim)} />
              );
            })}
            {/* After all lines, so that no line crosses a number. */}
            {layout.lines.filter((line) => line.passed > 0).map(({ link, mid, passed, from, to }) => (
              <g key={link} data-passed={link} className={cn(marked && !isPath(from, to) && "opacity-35")}>
                <circle cx={mid.x} cy={mid.y} r={9} className="fill-card stroke-muted-foreground" />
                <text x={mid.x} y={mid.y} textAnchor="middle" dominantBaseline="central" className="fill-foreground text-[11px]">
                  {passed}
                </text>
              </g>
            ))}
          </svg>
          {layout.stations.map(({ station, x, y }) => (
            <Station key={station.issue_number} station={station} x={x} y={y} pressed={station === chosen}
              dimmed={!isMarked(station.issue_number)} onSelect={() => select(station.issue_number)}
              roving={roving(String(station.issue_number))} />
          ))}
          {layout.outside.map(({ outside, x, y }) => (
            <OutsideStation key={outside.id} outside={outside} x={x} y={y} repository={repository}
              holds={outside.holds.flatMap((number) => byNumber.get(number) ?? [])}
              dimmed={marked !== undefined && !outsideBefore.has(outside.id)} roving={roving(outside.id)} />
          ))}
        </div>
      </div>
      {chosen && <div ref={details} className="contents"><ChainDetails data={data} station={chosen} onClose={clear} /></div>}
      </div>
    </div>
  );
}
