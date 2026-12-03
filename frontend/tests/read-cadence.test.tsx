import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetFactoryReads, useCursorList, useObservation } from "../src/features/factory/reads";
import { ApiClient } from "../src/lib/api";
import { jsonResponse } from "./helpers/factory";

// #1648: three read cadences, no read while the tab is hidden, and one read of what a write touched.
const flush = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const LIST = "factory/work-items";

function stubServer() {
  const calls: string[] = [];
  const state = { listStatus: 200 };
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const path = String(input).replace(/^.*\/api\/v1\//, "");
    if ((init?.method ?? "GET") !== "GET") return jsonResponse({ ok: true });
    calls.push(path);
    if (path === LIST && state.listStatus !== 200) return jsonResponse({ detail: "Unavailable" }, state.listStatus);
    if (path === LIST) return jsonResponse({ generated_at: "2026-11-30T12:00:00Z", total: 0, has_more: false, next_cursor: null, items: [] });
    return jsonResponse({ n: 1 });
  }));
  return { state, reads: (path: string) => calls.filter((call) => call === path).length };
}
function Reads({ endpoints, list = false }: { endpoints: string[]; list?: boolean }) {
  endpoints.forEach((endpoint) => useObservation(endpoint)); // eslint-disable-line react-hooks/rules-of-hooks
  if (list) useCursorList(LIST, "items", (row: { id: number }) => row.id); // eslint-disable-line react-hooks/rules-of-hooks
  return null;
}
function setVisibility(value: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
  document.dispatchEvent(new Event("visibilitychange"));
}

beforeEach(() => {
  vi.useFakeTimers();
  resetFactoryReads();
  setVisibility("visible");
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("shared read cadence", () => {
  it("reads what needs the Director every 15 s, a live read every 30 s and the repositories every 60 s", async () => {
    const server = stubServer();
    render(<Reads endpoints={["health/findings", "factory/overview", "factory/repositories?limit=100"]} list />);
    await flush();
    await flush(15500);
    expect([server.reads("health/findings"), server.reads("factory/overview"), server.reads("factory/repositories?limit=100"), server.reads(LIST)]).toEqual([2, 1, 1, 1]);
    await flush(15000);
    expect([server.reads("health/findings"), server.reads("factory/overview"), server.reads(LIST)]).toEqual([3, 2, 2]);
    await flush(30000);
    expect(server.reads("factory/repositories?limit=100")).toBe(2);
  });

  it("makes no request while the tab is hidden and reads once when it shows again", async () => {
    const server = stubServer();
    render(<Reads endpoints={["factory/overview"]} list />);
    await flush();
    setVisibility("hidden");
    await flush(120000);
    expect([server.reads("factory/overview"), server.reads(LIST)]).toEqual([1, 1]);
    setVisibility("visible");
    await flush();
    expect([server.reads("factory/overview"), server.reads(LIST)]).toEqual([2, 2]);
  });

  it("reads again after a write every list and only the summary of the team it names, and combines a burst", async () => {
    const server = stubServer();
    const others = ["agent-teams/presets", "factory/campaigns?status=live&team_id=1&limit=5", "factory/campaigns/41/health", "factory/overview"];
    const summaries = ["agent-teams/presets/1/summary", "agent-teams/presets/2/summary"];
    render(<Reads endpoints={[...summaries, ...others]} list />);
    await flush();
    const forcedReads = (path: string) => server.reads(`${path}?force=true`);
    const counts = () => [
      ...summaries.map((path) => server.reads(path) + forcedReads(path)),
      ...others.map((path) => server.reads(path)),
      server.reads(LIST),
    ];
    expect(counts()).toEqual([1, 1, 1, 1, 1, 1, 1]);
    await new ApiClient().post("agent-teams/presets/1/leader", {});
    await flush();
    // team 1's summary, the teams list, the campaign list and the cursor list; not team 2, the campaign health or the overview
    expect(counts()).toEqual([2, 1, 2, 2, 1, 1, 2]);
    expect(summaries.map(forcedReads)).toEqual([1, 0]);
    // three more writes inside the next second make one more read, not three
    await Promise.all([1, 2, 3].map(() => new ApiClient().post("agent-teams/presets/1/hold", {})));
    await flush(1100);
    expect(counts()).toEqual([3, 1, 3, 3, 1, 1, 3]);
    expect(summaries.map(forcedReads)).toEqual([2, 0]);
  });

  it("reads again after a write only the reads of the campaign it names, and none after a write that names nothing", async () => {
    const server = stubServer();
    const reads = ["factory/campaigns/41/health", "factory/campaigns/41/snapshot", "agent-teams/campaigns/41/asks", "factory/campaigns/42/health"];
    render(<Reads endpoints={reads} />);
    await flush();
    const counts = () => reads.map((path) => server.reads(path));
    expect(counts()).toEqual([1, 1, 1, 1]);
    await new ApiClient().post("agent-teams/campaigns/41/asks", {});
    await flush();
    expect(counts()).toEqual([2, 2, 2, 1]);
    await flush(1100); // the burst window of the first write ends
    await new ApiClient().post("agent-teams/slots/9", {});
    await flush();
    expect(counts()).toEqual([2, 2, 2, 1]);
  });

  it("retries a failed cursor list no sooner than its 30 s cadence", async () => {
    const server = stubServer();
    server.state.listStatus = 503;
    render(<Reads endpoints={[]} list />);
    await flush();
    await flush(29000);
    expect(server.reads(LIST)).toBe(1);
    await flush(2000);
    expect(server.reads(LIST)).toBe(2);
  });
});
