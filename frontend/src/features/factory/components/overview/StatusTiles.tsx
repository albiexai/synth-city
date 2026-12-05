import { Link } from "react-router-dom";
import type { FactoryCounts } from "@/types/factory";
import { categories, workLink } from "../../filterHelpers";
import { panel } from "../styles";

const ORDER = ["attention", "active", "review", "queued", "finished", "unknown"] as const;
// #1937: a split parent, a deliberate hold and a deferred item are not attention. Each has its own tile, shown only
// when its count is above zero, like Unknown. The counts are absent from the response at zero.
const APART = ["split", "waiting", "deferred"] as const;
type TileId = (typeof ORDER)[number] | (typeof APART)[number];

// #1799: the grid follows the tile count, so no tile is alone in a row. Class names are written out in full so Tailwind
// finds them. Below md there are 2 columns and an odd last tile spans both. At md there are 3 columns (5 tiles give 3
// and 2, 6 give 3 and 3, 7 give 3, 3 and 1, so the last one spans the row). From xl the tiles share one row, or two
// even rows when there are too many for one.
const XL_COLUMNS: Record<number, string> = {
  5: "xl:grid-cols-5", 6: "xl:grid-cols-6", 7: "xl:grid-cols-7", 8: "xl:grid-cols-4", 9: "xl:grid-cols-3",
};

// The md span of three columns is reset at xl, where the grid gives every tile its own column (#2015).
function lastTileSpan(count: number) {
  if (count % 2 === 1 && count % 3 === 1) return "col-span-2 md:col-span-3 xl:col-span-1";
  if (count % 2 === 1) return "col-span-2 md:col-span-1";
  return count % 3 === 1 ? "md:col-span-3 xl:col-span-1" : "";
}

// Zero values are muted. Unknown, Split, Waiting and Deferred show only when they are above zero.
export function StatusTiles({
  counts, params, campaignId,
}: {
  counts: FactoryCounts;
  params: URLSearchParams;
  campaignId?: number;
}) {
  const count = (id: TileId) => counts[id] ?? 0;
  const ids: TileId[] = [
    ...ORDER.filter((id) => id !== "unknown" || counts.unknown > 0),
    ...APART.filter((id) => count(id) > 0),
  ];
  return (
    <div className={`grid grid-cols-2 gap-3 md:grid-cols-3 ${XL_COLUMNS[ids.length]}`}>
      {ids.map((id, index) => (
        <Link
          key={id}
          className={`${panel} flex items-baseline justify-between space-y-0 p-3 hover:bg-accent focus-visible:outline-solid focus-visible:outline-2 ${
            id === "attention" && counts.attention > 0 ? "border-amber-500/60" : ""
          } ${index === ids.length - 1 ? lastTileSpan(ids.length) : ""}`}
          to={workLink(params, id, campaignId)}
        >
          <span className="text-sm">{categories[id]}</span>
          <strong className={`text-xl ${count(id) === 0 ? "font-normal text-muted-foreground" : ""}`}>
            {count(id)}
          </strong>
        </Link>
      ))}
    </div>
  );
}
