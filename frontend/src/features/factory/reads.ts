import { useCallback, useMemo, useRef, useSyncExternalStore } from "react";
import { ApiHttpError, apiClient, onApiWrite } from "@/lib/api";
import type { WorkCampaign } from "@/types/factory";

// Shared per-URL read state. No mutation, credential, owner claim or GitHub poll.
export interface ReadState<T> {
  data: T | null;
  error: Error | null;
  refreshing: boolean;
  // A transient error: the next read is scheduled.
  retrying: boolean;
  // A permanent error: polling stopped until a manual refresh.
  stopped: boolean;
}
// #1648: three read cadences, and no read at all while the tab is hidden. What the Director must see first (what
// needs them and the operations findings) is read every 15 s. Any other live read is read every 30 s. What changes
// rarely (the repositories and the teams) is read every 60 s.
const NEEDS_YOU_MS = 15000;
const LIVE_MS = 30000;
const SLOW_MS = 60000;
const SUMMARY_ENDPOINT = /^agent-teams\/presets\/(\d+)\/summary(\?|$)/;
const FINDINGS_ENDPOINT = /^health\/findings(\?|$)/;
const SLOW_ENDPOINT = /^(factory\/repositories|agent-teams\/presets)(\?|$)/;
// The reads that return a list of rows (the lists of a page). After a write the lists on screen are read again.
// A cursor list is a list too. This pattern names the reads that go through useObservation.
// A campaign's own reads: its health, its snapshots (also one repository's) and its asks. A write that names the
// campaign (a URL agent-teams/campaigns/{id}/... or factory/campaigns/{id}/...) reads these again, and only these.
const CAMPAIGN_READ = /^(?:factory|agent-teams)\/campaigns\/(\d+)\/(?:health|snapshot|asks)(?:\/|\?|$)/;
const LIST_ENDPOINT =
  /^(agent-teams\/presets|factory\/(repositories|campaigns|work-items|milestone-states)|agent-mail\/(messages|team)|agent-bridge\/sessions|health\/findings|agent-teams\/presets\/\d+\/(github-work-items|github-scopes))(\?|$)/;
function cadenceFor(endpoint: string) {
  if (SUMMARY_ENDPOINT.test(endpoint) || FINDINGS_ENDPOINT.test(endpoint)) return NEEDS_YOU_MS;
  if (SLOW_ENDPOINT.test(endpoint)) return SLOW_MS;
  return LIVE_MS;
}
const RETRY_MS = [5000, 10000, 30000, 60000];
// The request will fail again until the URL or the server data changes.
const PERMANENT = new Set([400, 401, 404, 410, 422]);
function isPermanent(error: unknown) {
  return error instanceof ApiHttpError && PERMANENT.has(error.status);
}
function retryDelay(failures: number) {
  return RETRY_MS[Math.min(failures, RETRY_MS.length) - 1];
}
class Observation<T> {
  state: ReadState<T> = {
    data: null,
    error: null,
    refreshing: false,
    retrying: false,
    stopped: false,
  };
  listeners = new Set<() => void>();
  pollingListeners = new Set<() => void>();
  timer: ReturnType<typeof setTimeout> | null = null;
  failures = 0;
  generation = 0;
  promise: Promise<void> | null = null;
  private forced = false;
  readonly endpoint: string;
  readonly pollMs: number;
  // A write finished while the tab was hidden: the shown data is older than the write. The next visible read fixes it.
  stale = false;
  constructor(endpoint: string) {
    this.endpoint = endpoint;
    this.pollMs = cadenceFor(endpoint);
  }
  publish(state: ReadState<T>) {
    this.state = state;
    this.listeners.forEach((fn) => fn());
  }
  schedule(delay: number | null) {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    if (delay !== null && this.pollingListeners.size)
      this.timer = setTimeout(this.tick, delay);
  }
  tick = () => {
    this.timer = null;
    if (document.visibilityState === "visible") void this.refresh();
    else this.schedule(this.pollMs);
  };
  // The data may be older than a write the user just made. A read in flight may hold pre-write data, so its
  // answer is dropped at once. A visible page reads again now. A hidden page makes no request: it reads once
  // when the tab is visible again.
  refreshNow = () => {
    this.generation++;
    this.promise = null;
    if (document.visibilityState !== "visible") {
      this.stale = true;
      this.schedule(this.pollMs);
      this.publish({ ...this.state, refreshing: false });
      return Promise.resolve();
    }
    return this.refreshFresh();
  };
  refreshFresh = () => this.refresh(true);
  private refresh = (force = false) => {
    const forced = force && SUMMARY_ENDPOINT.test(this.endpoint);
    if (this.promise) {
      if (!forced || this.forced) return this.promise;
      this.generation++;
    }
    this.stale = false;
    this.forced = forced;
    const generation = this.generation;
    this.publish({ ...this.state, refreshing: true });
    const endpoint = forced ? `${this.endpoint}${this.endpoint.includes("?") ? "&" : "?"}force=true` : this.endpoint;
    const request: Promise<void> = apiClient<T>(endpoint)
      .then((data) => {
        if (generation !== this.generation) return;
        this.failures = 0;
        this.publish({
          data,
          error: null,
          refreshing: false,
          retrying: false,
          stopped: false,
        });
        this.schedule(this.pollMs);
      })
      .catch((error: Error) => {
        if (generation !== this.generation) return;
        const stopped = isPermanent(error);
        const retrying = !stopped && this.pollingListeners.size > 0;
        this.failures = stopped ? 0 : this.failures + 1;
        this.publish({
          ...this.state,
          error,
          refreshing: false,
          retrying,
          stopped,
        });
        // The poll interval is a floor for an automatic retry. A longer backoff stays.
        this.schedule(retrying ? Math.max(retryDelay(this.failures), this.pollMs) : null);
      })
      .finally(() => {
        // An older read must not clear the promise of the newer one.
        if (this.promise === request) this.promise = null;
      });
    this.promise = request;
    return request;
  };
  visibleRefresh = () => {
    const initial = this.state.data === null && this.state.error === null;
    if (document.visibilityState === "visible" &&
        (this.stale || (!this.state.stopped && (this.pollingListeners.size > 0 || initial))))
      void this.refresh(this.stale);
  };
  subscribe = (fn: () => void, poll = true) => {
    const wasPolling = this.pollingListeners.size > 0;
    this.listeners.add(fn);
    if (poll) this.pollingListeners.add(fn);
    if (this.listeners.size === 1) {
      if (!this.state.stopped) this.tick();
      document.addEventListener("visibilitychange", this.visibleRefresh);
    } else if (poll && !wasPolling && !this.state.stopped && !this.promise) {
      this.schedule(this.pollMs);
    }
    return () => {
      this.listeners.delete(fn);
      this.pollingListeners.delete(fn);
      if (!this.pollingListeners.size) {
        this.schedule(null);
        if (this.state.retrying) this.publish({ ...this.state, retrying: false });
      }
      if (!this.listeners.size) {
        document.removeEventListener("visibilitychange", this.visibleRefresh);
        queueMicrotask(() => {
          if (!this.listeners.size) {
            this.generation++;
            if (observations.get(this.endpoint) === this)
              observations.delete(this.endpoint);
          }
        });
      }
    };
  };
  snapshot = () => this.state;
}
const observations = new Map<string, Observation<unknown>>();
// #1173, #1648: after a write the user made, what the write touched is read again at once: every list on screen
// (the cursor lists and the reads that match LIST_ENDPOINT) and the summary of the team that the write names (a URL
// agent-teams/presets/{id}/...) and the reads of the campaign that the write names. A write that names no team or
// campaign refreshes no summary and no campaign read: nothing is guessed. No other read is refreshed by a write; it
// keeps its cadence. Writes in a burst are combined: the first one reads at once, and the writes in the next second
// make one more read.
const BURST_MS = 1000;
let burstTimer: ReturnType<typeof setTimeout> | null = null;
let trailing: Set<string> | null = null;
// What a write names: "team:7", "campaign:41" or "campaigns". A write that names none of them gives nothing. A write
// to the campaign of a team (a start or an adjusted start, URL agent-teams/{id}/campaign...) changes the one campaign of
// that team, which the URL does not number: it names every campaign read on screen (#1637).
function written(endpoint?: string) {
  const team = endpoint?.match(/^agent-teams\/presets\/(\d+)(\/|\?|$)/);
  if (team) return `team:${team[1]}`;
  if (endpoint?.match(/^agent-teams\/\d+\/campaign(\/|\?|$)/)) return "campaigns";
  const campaign = endpoint?.match(/^(?:factory|agent-teams)\/campaigns\/(\d+)(\/|\?|$)/);
  return campaign ? `campaign:${campaign[1]}` : null;
}
function refreshAfterWrite(named: Set<string>) {
  observations.forEach((observation) => {
    if (!observation.listeners.size) return;
    const summary = observation.endpoint.match(SUMMARY_ENDPOINT);
    const campaign = observation.endpoint.match(CAMPAIGN_READ);
    if (
      LIST_ENDPOINT.test(observation.endpoint) ||
      (summary && named.has(`team:${summary[1]}`)) ||
      (campaign && (named.has(`campaign:${campaign[1]}`) || named.has("campaigns")))
    ) void observation.refreshNow();
  });
  lists.forEach((list) => list.refreshNow());
}
/** Drops every campaign read and list that is in flight and reads again at once, as a successful write does. A read that
 * began before a refused write (a changed start, #1637) may hold the old value, and an ordinary refresh reuses it. */
export function supersedeCampaignReads() {
  refreshAfterWrite(new Set(["campaigns"]));
}
function endBurst() {
  burstTimer = null;
  if (!trailing) return;
  const teams = trailing;
  trailing = null;
  refreshAfterWrite(teams);
  burstTimer = setTimeout(endBurst, BURST_MS);
}
onApiWrite((endpoint) => {
  const named = written(endpoint);
  if (burstTimer) {
    trailing ??= new Set();
    if (named !== null) trailing.add(named);
    return;
  }
  refreshAfterWrite(named === null ? new Set() : new Set([named]));
  burstTimer = setTimeout(endBurst, BURST_MS);
});
// A null endpoint holds the read until the caller can build a valid URL.
const IDLE: ReadState<never> = {
  data: null,
  error: null,
  refreshing: true,
  retrying: false,
  stopped: false,
};
const idleRead = {
  subscribe: () => () => undefined,
  snapshot: () => IDLE,
  refreshFresh: () => Promise.resolve(),
};
export function useObservation<T>(endpoint: string | null, poll = true) {
  let read: Pick<Observation<T>, "subscribe" | "snapshot" | "refreshFresh">;
  if (endpoint === null) read = idleRead;
  else {
    if (!observations.has(endpoint))
      observations.set(endpoint, new Observation(endpoint));
    read = observations.get(endpoint)! as Observation<T>;
  }
  const subscribe = useCallback((listener: () => void) => read.subscribe(listener, poll), [read, poll]);
  const state = useSyncExternalStore(subscribe, read.snapshot) as ReadState<T>;
  return { ...state, refresh: read.refreshFresh };
}

// Several reads at once, for a page that combines the same data as its cards.
// Each endpoint keeps its own shared state, so a card that reads one of them
// adds no request. The snapshot stays the same object until one state changes.
export function useObservations<T>(endpoints: (string | { endpoint: string; poll: boolean })[]) {
  const key = JSON.stringify(endpoints);
  const reads = useMemo(
    () =>
      (JSON.parse(key) as typeof endpoints).map((target) => {
        const { endpoint, poll } = typeof target === "string" ? { endpoint: target, poll: true } : target;
        if (!observations.has(endpoint))
          observations.set(endpoint, new Observation(endpoint));
        return { read: observations.get(endpoint)! as Observation<T>, poll };
      }),
    [key],
  );
  const last = useRef<ReadState<T>[]>([]);
  const subscribe = useCallback(
    (listener: () => void) => {
      const stops = reads.map(({ read, poll }) => read.subscribe(listener, poll));
      return () => stops.forEach((stop) => stop());
    },
    [reads],
  );
  const snapshot = useCallback(() => {
    const next = reads.map(({ read }) => read.snapshot());
    const previous = last.current;
    if (previous.length === next.length && previous.every((state, i) => state === next[i]))
      return previous;
    last.current = next;
    return next;
  }, [reads]);
  const states = useSyncExternalStore(subscribe, snapshot);
  const refresh = useCallback(
    () => Promise.all(reads.map(({ read }) => read.refreshFresh())).then(() => undefined),
    [reads],
  );
  return { states, refresh };
}

export interface Page<T> {
  generated_at: string;
  total: number;
  has_more: boolean;
  next_cursor: string | null;
  rows: T[];
  campaign?: WorkCampaign;
}
export interface ListState<T> extends ReadState<Page<T>> {
  paused: boolean;
  needsRefresh: boolean;
}
export interface ListPosition {
  top: number;
  left: number;
  focusHref: string | null;
  focusText: string | null;
}
class CursorList<T> {
  position: ListPosition | null = null;
  getPosition = () => this.position;
  rememberPosition = (position: ListPosition) => {
    if (this.state.paused) this.position = position;
  };
  state: ListState<T> = {
    data: null,
    error: null,
    refreshing: false,
    paused: false,
    needsRefresh: false,
    retrying: false,
    stopped: false,
  };
  listeners = new Set<() => void>();
  timer: ReturnType<typeof setTimeout> | null = null;
  failures = 0;
  generation = 0;
  firstRequest = 0;
  readonly endpoint: string;
  readonly rowsKey: string;
  readonly id: (row: T) => number;
  constructor(endpoint: string, rowsKey: string, id: (row: T) => number) {
    this.endpoint = endpoint;
    this.rowsKey = rowsKey;
    this.id = id;
  }
  publish(state: ListState<T>) {
    this.state = state;
    this.listeners.forEach((fn) => fn());
  }
  async fetchPage(cursor: string | null, generation: number, request: number) {
    const endpoint =
      this.endpoint +
      (cursor
        ? `${this.endpoint.includes("?") ? "&" : "?"}cursor=${encodeURIComponent(cursor)}`
        : "");
    try {
      const raw = await apiClient<Record<string, unknown>>(endpoint);
      if (
        generation !== this.generation ||
        (!cursor && request !== this.firstRequest)
      )
        return;
      const rows = raw[this.rowsKey] as T[];
      const combined = cursor
        ? [...(this.state.data?.rows ?? []), ...rows]
        : rows;
      const unique = [
        ...new Map(combined.map((row) => [this.id(row), row])).values(),
      ];
      this.publish({
        ...this.state,
        data: {
          generated_at: raw.generated_at as string,
          total: raw.total as number,
          has_more: raw.has_more as boolean,
          next_cursor: raw.next_cursor as string | null,
          rows: unique,
          campaign: raw.campaign as WorkCampaign | undefined,
        },
        error: null,
        refreshing: false,
        retrying: false,
        stopped: false,
      });
      if (!cursor) {
        this.failures = 0;
        this.schedule(LIVE_MS);
      }
    } catch (error) {
      if (
        generation === this.generation &&
        (cursor || request === this.firstRequest)
      ) {
        // A failed older page is shown; only a first-page read retries.
        const stopped = !cursor && isPermanent(error);
        const retrying = !cursor && !stopped;
        this.failures = retrying ? this.failures + 1 : 0;
        this.publish({
          ...this.state,
          error: error as Error,
          refreshing: false,
          retrying,
          stopped,
        });
        // An automatic retry is never sooner than the cadence of the list.
        if (!cursor) this.schedule(retrying ? Math.max(retryDelay(this.failures), LIVE_MS) : null);
      }
    }
  }
  schedule(delay: number | null) {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    if (delay !== null && this.listeners.size)
      this.timer = setTimeout(this.tick, delay);
  }
  tick = () => {
    this.timer = null;
    this.poll();
  };
  poll = () => {
    if (this.state.stopped) return;
    if (
      this.state.paused ||
      this.state.refreshing ||
      document.visibilityState !== "visible"
    ) {
      this.schedule(LIVE_MS);
      return;
    }
    this.publish({ ...this.state, refreshing: true });
    void this.fetchPage(null, this.generation, ++this.firstRequest);
  };
  // #1648: a write the user made. A list that the user paged into only says that it is old, as for the work lists.
  // Any other list drops a first page in flight (it may hold data from before the write) and reads again. A hidden
  // tab makes no request: it reads once when the tab shows again.
  refreshNow = () => {
    if (!this.listeners.size || this.state.stopped) return;
    if (this.state.paused) {
      this.markDirty();
      return;
    }
    this.firstRequest++;
    if (this.state.refreshing) this.publish({ ...this.state, refreshing: false });
    this.poll();
  };
  more = () => {
    const cursor = this.state.data?.next_cursor;
    if (!cursor || (this.state.refreshing && this.state.paused)) return;
    // Synchronous generation change prevents an in-flight first page from landing.
    this.generation++;
    this.publish({ ...this.state, paused: true, refreshing: true });
    void this.fetchPage(cursor, this.generation, this.firstRequest);
  };
  restart = () => {
    this.position = null;
    this.generation++;
    this.publish({
      data: null,
      error: null,
      paused: false,
      refreshing: false,
      needsRefresh: false,
      retrying: false,
      stopped: false,
    });
    this.failures = 0;
    this.poll();
  };
  markDirty = () => this.publish({ ...this.state, needsRefresh: true });
  subscribe = (fn: () => void) => {
    this.listeners.add(fn);
    if (this.listeners.size === 1) {
      // A different URL in this list family is an explicit filter change.
      // Detail navigation leaves the current paused URL cached without polling.
      const family = this.endpoint.split("?")[0];
      lists.forEach((list, endpoint) => {
        if (
          endpoint !== this.endpoint &&
          endpoint.split("?")[0] === family &&
          !list.listeners.size
        ) {
          list.generation++;
          lists.delete(endpoint);
        }
      });
      this.poll();
      document.addEventListener("visibilitychange", this.poll);
    }
    return () => {
      this.listeners.delete(fn);
      if (!this.listeners.size) {
        this.schedule(null);
        document.removeEventListener("visibilitychange", this.poll);
        queueMicrotask(() => {
          if (!this.listeners.size) {
            if (!this.state.paused) {
              this.generation++;
              if (lists.get(this.endpoint) === this)
                lists.delete(this.endpoint);
            }
            // A paused page may still be fetching its next cursor. Let it finish
            // while detached; no timers remain and detail actions can mark it dirty.
          }
        });
      }
    };
  };
  snapshot = () => this.state;
}
const lists = new Map<string, CursorList<unknown>>();
export function useCursorList<T>(
  endpoint: string,
  rowsKey: string,
  id: (row: T) => number,
) {
  if (!lists.has(endpoint))
    lists.set(
      endpoint,
      new CursorList(endpoint, rowsKey, id as (row: unknown) => number),
    );
  const list = lists.get(endpoint)! as CursorList<T>;
  return {
    ...useSyncExternalStore(list.subscribe, list.snapshot),
    more: list.more,
    restart: list.restart,
    getPosition: list.getPosition,
    rememberPosition: list.rememberPosition,
  };
}
export function markWorkListsDirty() {
  lists.forEach((list, endpoint) => {
    if (endpoint.startsWith("factory/work-items")) list.markDirty();
  });
}
// Used by fixture tests to isolate shared read generations.
export function resetFactoryReads() {
  observations.clear();
  lists.clear();
  if (burstTimer) clearTimeout(burstTimer);
  burstTimer = null;
  trailing = null;
}
