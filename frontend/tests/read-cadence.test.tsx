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
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const path = String(input).replace(/^.*\/api\/v1\//, "");
    if ((init?.method ?? "GET") !== "GET") return jsonResponse({ ok: true });
    calls.push(path);
    if (path === LIST) return jsonResponse({ generated_at: "2026-11-30T12:00:00Z", total: 0, has_more: false, next_cursor: null, items: [] });
    return jsonResponse({ n: 1 });
  }));
  return { reads: (path: string) => calls.filter((call) => call === path).length };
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

  it("reads again after a write only the summary of the team it names and the lists, and combines a burst", async () => {
    const server = stubServer();
    render(<Reads endpoints={["agent-teams/presets/1/summary", "agent-teams/presets/2/summary"]} list />);
    await flush();
    await new ApiClient().post("agent-teams/presets/1/leader", {});
    await flush();
    expect([server.reads("agent-teams/presets/1/summary"), server.reads("agent-teams/presets/2/summary"), server.reads(LIST)]).toEqual([2, 1, 2]);
    // three more writes inside the next second make one more read, not three
    await Promise.all([1, 2, 3].map(() => new ApiClient().post("agent-teams/presets/1/hold", {})));
    await flush(1100);
    expect([server.reads("agent-teams/presets/1/summary"), server.reads("agent-teams/presets/2/summary"), server.reads(LIST)]).toEqual([3, 1, 3]);
  });
});
