import { useEffect } from "react";
import { useLocation, useSearchParams } from "react-router-dom";

// #1938: the Work filters of this browser tab. One sessionStorage key holds the filter parameters only, never a
// cursor, so nothing is shared between tabs and nothing outlives the tab. The URL stays the single source of truth.
const KEY = "albiex-synth-city:work-filters";
const FILTER_KEYS = ["team_id", "scope_id", "provider", "category", "owner_slot_id", "campaign_id", "dependency"] as const;

/**
 * The navigation state of every change that the filter controls make (a chip, a select, Reset filters). An empty
 * query with this flag is a deliberate clear. An empty query without it is a visit to plain Work, for example the
 * sidebar link, and brings the remembered filters back (#2014).
 */
export const WORK_FILTER_CHANGE = { workFilterChange: true } as const;

function filterParams(params: URLSearchParams) {
  const result = new URLSearchParams();
  for (const key of FILTER_KEYS) {
    const value = params.get(key);
    if (value) result.set(key, value);
  }
  return result;
}

// Storage can be missing or refuse a write (private windows, blocked site data). Work then keeps the URL only.
function read() {
  try {
    return filterParams(new URLSearchParams(sessionStorage.getItem(KEY) ?? ""));
  } catch {
    return new URLSearchParams();
  }
}

function write(filters: URLSearchParams) {
  try {
    if (filters.size) sessionStorage.setItem(KEY, filters.toString());
    else sessionStorage.removeItem(KEY);
  } catch {
    // Not remembered. The URL still shows the filters.
  }
}

/**
 * Whenever Work shows no filter and the filter controls did not clear it, restore the remembered filters into the URL.
 * That covers arriving at plain /work and clicking the sidebar link from filtered Work. A URL that has filter
 * parameters wins and becomes the remembered set. A change by the filter controls, including Reset filters and the
 * removal of the last chip, replaces the set, so it forgets the filters too.
 */
export function useRememberedWorkFilters() {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const cleared = (location.state as typeof WORK_FILTER_CHANGE | null)?.workFilterChange === true;
  const restoring = !cleared && !filterParams(params).size && read().size > 0;
  useEffect(() => {
    const current = filterParams(params);
    if (!current.size && !cleared) {
      const saved = read();
      if (saved.size) {
        const next = new URLSearchParams(params);
        saved.forEach((value, key) => next.set(key, value));
        setParams(next, { replace: true });
        return;
      }
    }
    write(current);
  }, [params, setParams, cleared, location.key]);
  return restoring;
}
