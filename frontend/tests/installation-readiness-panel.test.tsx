import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { InstallationReadinessPanel, type InstallationAdvisories } from "../src/features/factory/InstallationReadinessPanel";

const warning = {
  code: "scope.first_campaign_caution",
  state: "warn",
  summary: "First campaign on this scope",
  checked_at: null,
  acknowledged: false,
  acknowledged_by: null,
  acknowledged_at: null,
  reason: null,
} as const;
const reasonText = "<b>Backup retried successfully</b>";
const advisories: InstallationAdvisories = {
  cache_state: "stale",
  would_block: [
    { code: "github.ci_on_base", state: "fail", summary: "CI misses the base branch", checked_at: null },
    { code: "scope.ready_label", state: "unknown", summary: "Ready label is unknown", checked_at: null },
  ],
  warnings: [
    warning,
    {
      ...warning, code: "services.backup_age", summary: "Last backup is 31 hours old",
      acknowledged: true, acknowledged_by: "fixture-director", acknowledged_at: "2026-12-10T18:02:00Z",
      reason: reasonText,
    },
    { ...warning, code: "github.agent_token_rights", state: "unknown", summary: "Agent token rights are unknown" },
    { ...warning, code: "resources.memory", state: "warn", summary: "Available memory is low" },
  ],
};

const warningButton = `Acknowledge ${warning.summary}`;

function panel(canAcknowledge: boolean, onAcknowledge: (code: string, reason: string) => Promise<void>) {
  return <MemoryRouter><InstallationReadinessPanel
    advisories={advisories} canAcknowledge={canAcknowledge} busy={false} onAcknowledge={onAcknowledge}
  /></MemoryRouter>;
}

describe("installation readiness advisories", () => {
  it("orders the advisory, unknown and warning states and disables acknowledgements for a non-Director", () => {
    const acknowledge = vi.fn(async () => {});
    render(panel(false, acknowledge));

    expect(screen.getAllByRole("heading").map((heading) => heading.textContent)).toEqual([
      "Installation checks that would block", "Unknown checks", "Warnings",
    ]);
    expect(screen.getByText("Installation check results are stale.")).toBeVisible();
    const advisory = within(screen.getByRole("region", { name: "Installation checks that would block" }));
    expect(advisory.getByText("CI misses the base branch")).toBeVisible();
    expect(advisory.getByText(/advisory in 4.5/)).toBeVisible();
    expect(advisory.getByRole("link", { name: "Open fix on Installation" })).toHaveAttribute("href", "/installation");
    const unknown = within(screen.getByRole("region", { name: "Unknown checks" }));
    expect(unknown.getByText("Ready label is unknown")).toBeVisible();
    expect(unknown.getByText("Agent token rights are unknown")).toBeVisible();
    expect(unknown.queryByRole("button")).not.toBeInTheDocument();

    expect(screen.getAllByText("Only a Director of this team can acknowledge warnings.")).toHaveLength(1);
    const actions = screen.getAllByRole("button", { name: /^Acknowledge / });
    expect(actions).toHaveLength(2);
    for (const action of actions) {
      expect(action).toBeDisabled();
      fireEvent.click(action);
    }
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(acknowledge).not.toHaveBeenCalled();
    const time = screen.getByText(/Acknowledged by fixture-director/).querySelector("time");
    expect(time).toHaveAttribute("datetime", "2026-12-10T18:02:00Z");
    expect(time).toHaveTextContent("UTC");
    expect(screen.getByText(reasonText)).toBeVisible();
    expect(screen.getByText(reasonText).querySelector("b")).toBeNull();
    expect(screen.getByText("Lapses when a new backup is taken.")).toBeVisible();
  });

  it("sends a bounded trimmed reason once while the acknowledgement is in flight", async () => {
    let finish!: () => void;
    const acknowledge = vi.fn(() => new Promise<void>((resolve) => { finish = resolve; }));
    render(panel(true, acknowledge));
    fireEvent.click(screen.getByRole("button", { name: warningButton }));
    const form = screen.getByRole("form", { name: warningButton });
    const input = within(form).getByRole("textbox", { name: /Why is this acceptable/ });
    const submit = within(form).getByRole("button", { name: "Acknowledge" });
    for (const value of ["   ", "a".repeat(501)]) {
      fireEvent.change(input, { target: { value } });
      expect(submit).toBeDisabled();
      fireEvent.submit(form);
    }
    expect(acknowledge).not.toHaveBeenCalled();

    const bounded = "a".repeat(500);
    fireEvent.change(input, { target: { value: `  ${bounded}  ` } });
    act(() => {
      fireEvent.submit(form);
      fireEvent.submit(form);
    });
    expect(acknowledge).toHaveBeenCalledExactlyOnceWith(warning.code, bounded);
    finish();
    await waitFor(() => expect(form).not.toBeInTheDocument());
  });

  it("keeps the reason after a refusal and stops a submit when the Director permission is removed", async () => {
    const acknowledge = vi.fn(async () => { throw new Error("The scope Director assignment changed."); });
    const view = render(panel(true, acknowledge));
    fireEvent.click(screen.getByRole("button", { name: warningButton }));
    const form = screen.getByRole("form", { name: warningButton });
    const input = within(form).getByRole("textbox");
    fireEvent.change(input, { target: { value: "A deliberate reason" } });
    fireEvent.submit(form);
    expect(await screen.findByRole("alert")).toHaveTextContent("The scope Director assignment changed.");
    expect(input).toHaveValue("A deliberate reason");

    view.rerender(panel(false, acknowledge));
    expect(input).toBeDisabled();
    fireEvent.submit(form);
    expect(acknowledge).toHaveBeenCalledTimes(1);
  });
});
