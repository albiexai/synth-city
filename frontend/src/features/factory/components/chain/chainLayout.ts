import type { CampaignChainResponse, ChainOutside, ChainStation } from "@/types/factory";

// The measures of the approved mockup, in pixels.
export const STATION = { width: 188, height: 86 };
export const OUTSIDE_WIDTH = 150;
const COLUMN = 228;
const ROW = 104;
const OUTSIDE_COLUMN = 190;
const LANE_HEAD = 26;
const PEEK = 36;
const EDGE = 8;

type Point = { x: number; y: number };

export type ChainLayout = {
  width: number;
  height: number;
  lanes: { name: string; top: number; height: number }[];
  /** In reading order: by column, then from the top. */
  stations: (Point & { station: ChainStation })[];
  outside: (Point & { outside: ChainOutside })[];
  /** ``from`` is the number of an issue, or the id of an outside blocker. ``passed`` counts folded issues on a line. */
  lines: { link: string; from: number | string; to: number; d: string; longest: boolean; passed: number; mid: Point }[];
  /** The left side of the first column with an issue that is not delivered; 0 when there is none or it is the first. */
  start: number;
};

type Line = ChainLayout["lines"][number] & { spots: Point[]; source: number; rise: number };

/** A line between two stations. A long one runs between two rows, so that it never passes behind a station.
 *  ``spots`` are the places where its count can stand: on the last bend, then back along the line. */
function path(from: Point, to: Point, width: number) {
  const x1 = from.x + width, y1 = from.y + STATION.height / 2, x2 = to.x - 3, y2 = to.y + STATION.height / 2;
  const middle = (x1 + x2) / 2;
  // Points on the last bend, from ``x0`` at the height ``y0`` to the end. Each destination has its own bend.
  // The first is past the middle, where two bends can cross, so that it is on one destination's line only.
  const bend = (x0: number, c1: number, c2: number, y0: number) => [0.65, 0.35].map((t) => ({
    x: (1 - t) ** 3 * x0 + 3 * (1 - t) ** 2 * t * c1 + 3 * (1 - t) * t ** 2 * c2 + t ** 3 * x2,
    y: y0 + (y2 - y0) * t * t * (3 - 2 * t),
  }));
  if (x2 - x1 < COLUMN) {
    const spots = bend(x1, middle, middle, y1);
    return { d: `M${x1} ${y1}C${middle} ${y1} ${middle} ${y2} ${x2} ${y2}`, mid: spots[0]!, spots,
      rise: Math.abs(y2 - y1) };
  }
  const gap = from.y + STATION.height + (ROW - STATION.height) / 2, g = COLUMN - STATION.width;
  const spots = bend(x2 - g, x2 - g / 3, x2 - g / 2, gap);
  for (let x = x2 - g - 8; x > x1 + g; x -= 20) spots.push({ x, y: gap });
  return {
    d: `M${x1} ${y1}C${x1 + g / 2} ${y1} ${x1 + g / 3} ${gap} ${x1 + g} ${gap}`
      + `L${x2 - g} ${gap}C${x2 - g / 3} ${gap} ${x2 - g / 2} ${y2} ${x2} ${y2}`,
    mid: spots[0]!, spots, rise: Math.abs(y2 - gap),
  };
}

/** No two counts share a place. A line with a nearer source, then a flatter one, has less room: it goes first. */
function separate(lines: Line[]) {
  const taken: Point[] = [];
  for (const line of lines.filter((each) => each.passed).sort((a, b) => b.source - a.source || a.rise - b.rise)) {
    line.mid = line.spots.find((spot) => taken.every((other) => Math.hypot(spot.x - other.x, spot.y - other.y) >= 20))
      ?? line.mid;
    taken.push(line.mid);
  }
}

/** The links between the stations that show. A folded issue passes its links on; a line counts those that it passes. */
function through(links: CampaignChainResponse["links"], shown: (number: number) => boolean) {
  const found = new Map<string, CampaignChainResponse["links"][number] & { passed: number }>();
  for (const link of links.filter((each) => shown(each.to))) {
    const todo = [{ ...link, passed: 0 }];
    const seen = new Set<string>();
    for (const each of todo) {  // the list grows while it is read, the nearest issues first
      if (shown(each.from)) {
        const key = `${each.from}-${each.to}`;
        if (!found.has(key) || (each.longest && !found.get(key)!.longest)) found.set(key, each);
        continue;
      }
      for (const before of links.filter((other) => other.to === each.from)) {
        const longest = each.longest && before.longest;  // thick only when each step is thick
        if (seen.has(`${before.from}:${longest}`)) continue;
        seen.add(`${before.from}:${longest}`);
        todo.push({ from: before.from, to: each.to, longest, passed: each.passed + 1 });
      }
    }
  }
  return [...found.values()];
}

export function layoutChain(data: CampaignChainResponse, folded = false): ChainLayout {
  const visible = data.stations.filter((station) => !folded || !station.states.includes("delivered"));
  // Empty columns and rows close up.
  const used = [...new Set(visible.map((station) => station.column))].sort((a, b) => a - b);
  const left = data.outside.length ? OUTSIDE_COLUMN : EDGE;
  const lanes: ChainLayout["lanes"] = [];
  const at = new Map<number, Point>();
  let height = 0;
  for (const name of data.lanes) {
    const members = visible.filter((station) => station.lane === name).sort((a, b) => a.row - b.row);
    const rows = new Map<number, number>();  // of each column, the rows that are taken
    for (const station of members) {
      const column = used.indexOf(station.column), row = rows.get(column) ?? 0;
      rows.set(column, row + 1);
      at.set(station.issue_number, { x: left + column * COLUMN, y: height + LANE_HEAD + row * ROW });
    }
    const size = LANE_HEAD + ROW * Math.max(1, ...rows.values());
    lanes.push({ name, top: height, height: size });
    height += size;
  }
  const stations = visible
    .flatMap((station) => {
      const point = at.get(station.issue_number);
      return point ? [{ station, ...point }] : [];
    })
    .sort((a, b) => a.x - b.x || a.y - b.y);

  // Each outside blocker stands once, beside the first station that it holds, below the one before it.
  const level = (each: ChainOutside) => Math.min(...each.holds.flatMap((number) => at.get(number)?.y ?? []), height);
  let free = LANE_HEAD;
  const outside = [...data.outside].sort((a, b) => level(a) - level(b)).map((each) => {
    const y = Math.max(free, level(each) < height ? level(each) : free);
    free = y + ROW;
    return { outside: each, x: EDGE, y };
  });

  const lines: Line[] = [];
  for (const link of through(data.links, (number) => at.has(number))) {
    const from = at.get(link.from)!;
    lines.push({ link: `${link.from}-${link.to}`, ...link, source: from.x, ...path(from, at.get(link.to)!, STATION.width) });
  }
  for (const each of outside) {
    for (const number of each.outside.holds) {
      const to = at.get(number);
      if (to) lines.push({ link: `${each.outside.id}-${number}`, from: each.outside.id, to: number, longest: false,
        passed: 0, source: each.x, ...path(each, to, OUTSIDE_WIDTH) });
    }
  }
  separate(lines);

  const unfinished = stations.find(({ station }) => !station.states.includes("delivered"));
  return {
    width: left + used.length * COLUMN,
    height: Math.max(height, free - LANE_HEAD),
    lanes,
    stations,
    outside,
    lines,
    start: unfinished && unfinished.x > left ? unfinished.x : 0,
  };
}

/** Where the scroll box opens: a column that is already in view stays; else a part of the column before it shows. */
export function openingScroll(start: number, width: number) {
  return start && start + STATION.width > width ? start - (COLUMN - STATION.width) - PEEK : 0;
}
