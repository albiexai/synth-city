import type { ChainLayout } from "./chainLayout";

/** The issue and all that is before it, and the issue and all that is after it. */
export function reach(links: { from: number; to: number }[], number: number) {
  const walk = (next: (at: number) => number[]) => {
    const found = new Set([number]);
    for (const at of found) next(at).forEach((each) => found.add(each));  // a Set visits what is added on the way
    return found;
  };
  return {
    before: walk((at) => links.filter((link) => link.to === at).map((link) => link.from)),
    after: walk((at) => links.filter((link) => link.from === at).map((link) => link.to)),
  };
}

/** The places of the graph by their key: a station by its number, an outside blocker by its id. */
export function places(layout: ChainLayout) {
  return [
    ...layout.stations.map(({ station, x, y }) => ({ key: String(station.issue_number), x, y })),
    ...layout.outside.map(({ outside, x, y }) => ({ key: outside.id, x, y })),
  ];
}

/** Where an arrow key goes: up and down stay in the column, left and right go to the nearest place of the next one. */
export function neighbour(items: { key: string; x: number; y: number }[], key: string, arrow: string) {
  const at = items.find((item) => item.key === key);
  const sign = arrow === "ArrowRight" || arrow === "ArrowDown" ? 1 : -1;
  if (!at) return undefined;
  if (arrow === "ArrowUp" || arrow === "ArrowDown") {
    return items.filter((item) => item.x === at.x && (item.y - at.y) * sign > 0)
      .sort((a, b) => (a.y - b.y) * sign)[0]?.key;
  }
  return items.filter((item) => (item.x - at.x) * sign > 0)
    .sort((a, b) => (a.x - b.x) * sign || Math.abs(a.y - at.y) - Math.abs(b.y - at.y))[0]?.key;
}
