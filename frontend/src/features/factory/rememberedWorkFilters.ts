import { useEffect, useRef } from "react";
import { useSearchParams } from "react-router-dom";

// #1938: the Work filters of this browser tab. One sessionStorage key holds the filter parameters only, never a
// cursor, so nothing is shared between tabs and nothing outlives the tab. The URL stays the single source of truth.
const KEY = "albiex-synth-city:work-filters";
const FILTER_KEYS = ["team_id", "scope_id", "provider", "category", "owner_slot_id"] as const;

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
 * On arrival at plain /work, restore the remembered filters into the URL. A URL that has filter parameters wins and
 * becomes the remembered set. Later changes, including Reset filters, replace it, so a reset forgets the filters too.
 */
export function useRememberedWorkFilters() {
  const [params, setParams] = useSearchParams();
  const arriving = useRef(true);
  useEffect(() => {
    const current = filterParams(params);
    const first = arriving.current;
    arriving.current = false;
    if (first && !current.size) {
      const saved = read();
      if (saved.size) {
        const next = new URLSearchParams(params);
        saved.forEach((value, key) => next.set(key, value));
        setParams(next, { replace: true });
        return;
      }
    }
    write(current);
  }, [params, setParams]);
}
