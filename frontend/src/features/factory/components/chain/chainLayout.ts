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
  /** ``from`` is the number of an issue, or the id of an outside blocker. */
  lines: { link: string; from: number | string; to: number; d: string; longest: boolean }[];
  /** The left side of the first column with an issue that is not delivered; 0 when there is none or it is the first. */
  start: number;
};

/** A line between two stations. A long one runs between two rows, so that it never passes behind a station. */
function path(from: Point, to: Point, width: number) {
  const x1 = from.x + width, y1 = from.y + STATION.height / 2, x2 = to.x - 3, y2 = to.y + STATION.height / 2;
  if (x2 - x1 < COLUMN) {
    const middle = (x1 + x2) / 2;
    return `M${x1} ${y1}C${middle} ${y1} ${middle} ${y2} ${x2} ${y2}`;
  }
  const gap = from.y + STATION.height + (ROW - STATION.height) / 2, g = COLUMN - STATION.width;
  return `M${x1} ${y1}C${x1 + g / 2} ${y1} ${x1 + g / 3} ${gap} ${x1 + g} ${gap}`
    + `L${x2 - g} ${gap}C${x2 - g / 3} ${gap} ${x2 - g / 2} ${y2} ${x2} ${y2}`;
}

export function layoutChain(data: CampaignChainResponse): ChainLayout {
  const left = data.outside.length ? OUTSIDE_COLUMN : EDGE;
  const lanes: ChainLayout["lanes"] = [];
  const at = new Map<number, Point>();
  let height = 0;
  for (const name of data.lanes) {
    const members = data.stations.filter((station) => station.lane === name);
    for (const station of members) {
      at.set(station.issue_number, { x: left + station.column * COLUMN, y: height + LANE_HEAD + station.row * ROW });
    }
    const size = LANE_HEAD + ROW * (1 + Math.max(0, ...members.map((station) => station.row)));
    lanes.push({ name, top: height, height: size });
    height += size;
  }
  const stations = data.stations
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

  const lines: ChainLayout["lines"] = [];
  for (const link of data.links) {
    const from = at.get(link.from), to = at.get(link.to);
    if (from && to) lines.push({
      link: `${link.from}-${link.to}`, from: link.from, to: link.to, d: path(from, to, STATION.width), longest: link.longest });
  }
  for (const each of outside) {
    for (const number of each.outside.holds) {
      const to = at.get(number);
      if (to) lines.push({
        link: `${each.outside.id}-${number}`, from: each.outside.id, to: number, d: path(each, to, OUTSIDE_WIDTH), longest: false });
    }
  }

  const columns = Math.max(0, ...stations.map(({ station }) => station.column + 1));
  const unfinished = stations.find(({ station }) => !station.states.includes("delivered"));
  return {
    width: left + columns * COLUMN,
    height: Math.max(height, free - LANE_HEAD),
    lanes,
    stations,
    outside,
    lines,
    start: unfinished && unfinished.station.column > 0 ? unfinished.x : 0,
  };
}

/** Where the scroll box opens: a column that is already in view stays; else a part of the column before it shows. */
export function openingScroll(start: number, width: number) {
  return start && start + STATION.width > width ? start - (COLUMN - STATION.width) - PEEK : 0;
}
