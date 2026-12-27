import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearOperatorToken, setOperatorToken } from "../src/features/agent-teams/operatorAuth";
import { CampaignAdjustStart } from "../src/features/factory/components/campaign/CampaignAdjustStart";
import { resetFactoryReads, useObservation, useObservations } from "../src/features/factory/reads";
import { fixtureFetch, jsonResponse } from "./helpers/factory";

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

// #1637 part A: a Director moves an active campaign's start from the page. The request carries the start that the page
// showed, so a change made meanwhile is refused (campaign_start_changed) and the page offers a reload.
const SHOWN = "2026-11-26T08:00:00";
const PAST = "2026-11-25T10:55";

function open(answer: (body: Record<string, string>) => Response = () => jsonResponse({ campaign_id: 41, status: "active" })) {
  const sent: { path: string; method: string; token: string | null; body: Record<string, string> }[] = [];
  fixtureFetch((path, _query, options) => {
    const headers = new Headers(options?.headers);
    const body = typeof options?.body === "string" ? JSON.parse(options.body) : {};
    sent.push({ path, method: options?.method ?? "GET", token: headers.get("x-synth-city-operator-token"), body });
    return answer(body);
  });
  const onChanged = vi.fn();
  render(<CampaignAdjustStart teamId={9} startedAt={SHOWN} onChanged={onChanged} />);
  fireEvent.click(screen.getByRole("button", { name: "Adjust start" }));
  return { sent, onChanged, input: () => screen.getByLabelText("New start (local)") as HTMLInputElement,
    submit: () => fireEvent.click(screen.getByRole("button", { name: "Move the start" })) };
}

beforeEach(() => { resetFactoryReads(); setOperatorToken("director-key"); });
afterEach(() => { cleanup(); clearOperatorToken(); resetFactoryReads(); });

describe("Adjust start", () => {
  it("sends the new start with the start that was shown, then closes and refreshes", async () => {
    const page = open();
    expect(screen.getByRole("dialog")).toHaveTextContent("Current start");
    fireEvent.change(page.input(), { target: { value: PAST } });
    page.submit();
    await waitFor(() => expect(page.onChanged).toHaveBeenCalledTimes(1));
    expect(page.sent).toEqual([{ path: "agent-teams/9/campaign/start", method: "PATCH", token: "director-key",
      body: { started_at: new Date(PAST).toISOString(), expected_started_at: SHOWN } }]);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("refuses a start in the future before it sends anything", () => {
    const page = open();
    fireEvent.change(page.input(), { target: { value: "2999-01-01T00:00" } });
    page.submit();
    expect(screen.getByRole("alert")).toHaveTextContent("Enter a start time at or before now.");
    expect(page.sent).toEqual([]);
  });

  it("offers a reload when the start changed since the page loaded", async () => {
    const page = open(() => jsonResponse({ detail: "campaign_start_changed" }, 409));
    fireEvent.change(page.input(), { target: { value: PAST } });
    page.submit();
    expect(await screen.findByRole("alert")).toHaveTextContent("The start changed since this page loaded.");
    expect(page.onChanged).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(page.onChanged).toHaveBeenCalledTimes(1);
  });

  it("keeps the new start when a snapshot read that began before the write answers last", async () => {
    const held: ((response: Response) => void)[] = [];
    let reads = 0;
    fixtureFetch((path, _query, options) => {
      if (options?.method === "PATCH") return jsonResponse({ campaign_id: 41, status: "active" });
      if (path !== "factory/campaigns/41/snapshot") return jsonResponse({});
      reads += 1;
      if (reads === 1) return new Promise<Response>((resolve) => held.push(resolve)); // the read that began before the write
      return jsonResponse({ start: "the new start" });
    });
    function Page() {
      const snapshot = useObservation<{ start: string }>("factory/campaigns/41/snapshot");
      return (
        <>
          <p data-testid="start">{snapshot.data?.start ?? "no data"}</p>
          <CampaignAdjustStart teamId={9} startedAt={SHOWN} onChanged={() => void snapshot.refresh()} />
        </>
      );
    }
    render(<Page />);
    await waitFor(() => expect(held).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Adjust start" }));
    fireEvent.change(screen.getByLabelText("New start (local)"), { target: { value: PAST } });
    fireEvent.click(screen.getByRole("button", { name: "Move the start" }));
    await waitFor(() => expect(screen.getByTestId("start")).toHaveTextContent("the new start"));
    held[0](jsonResponse({ start: "the old start" })); // the old answer comes last
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByTestId("start")).toHaveTextContent("the new start");
  });

  it.each([
    ["the header (a snapshot read)", "factory/campaigns/41/snapshot"],
    ["the list row (a campaign list read)", "factory/campaigns?status=all"],
  ])("Reload after a changed start is not answered by a read that began before the conflict: %s", async (_name, endpoint) => {
    const held: ((response: Response) => void)[] = [];
    const patched: Record<string, string>[] = [];
    let reads = 0;
    fixtureFetch((path, query, options) => {
      if (options?.method === "PATCH") {
        patched.push(JSON.parse(String(options.body)));
        return patched.length === 1 ? jsonResponse({ detail: "campaign_start_changed" }, 409) : jsonResponse({ campaign_id: 41, status: "active" });
      }
      if (`${path}${query.size ? `?${query}` : ""}` !== endpoint) return jsonResponse({});
      reads += 1;
      if (reads === 1) return new Promise<Response>((resolve) => held.push(resolve)); // began before the conflict
      return jsonResponse({ start: "2026-11-23T08:00:00" }); // what the other Director set
    });
    function Page() {
      const header = useObservation<{ start: string }>(endpoint.includes("snapshot") ? endpoint : null);
      const list = useObservations<{ start: string }>(endpoint.includes("snapshot") ? [] : [endpoint]);
      const state = endpoint.includes("snapshot") ? header : { data: list.states[0]?.data, refresh: list.refresh };
      const start = state.data?.start ?? SHOWN;
      return (
        <>
          <p data-testid="start">{start}</p>
          <CampaignAdjustStart teamId={9} startedAt={start} onChanged={() => void state.refresh()} />
        </>
      );
    }
    render(<Page />);
    await waitFor(() => expect(held).toHaveLength(1));
    const adjust = () => {
      fireEvent.click(screen.getByRole("button", { name: "Adjust start" }));
      fireEvent.change(screen.getByLabelText("New start (local)"), { target: { value: PAST } });
      fireEvent.click(screen.getByRole("button", { name: "Move the start" }));
    };
    adjust();
    fireEvent.click(await screen.findByRole("button", { name: "Reload" }));
    held[0](jsonResponse({ start: SHOWN })); // the old answer comes last
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByTestId("start")).toHaveTextContent("2026-11-23T08:00:00");
    adjust(); // the next adjustment names the start that is shown now
    await waitFor(() => expect(patched).toHaveLength(2));
    expect(patched[1].expected_started_at).toBe("2026-11-23T08:00:00");
  });
});
