import { describe, expect, it } from "vitest";
import { waitingSentence } from "@/features/factory/waitingActor";
import type { WaitingActor } from "@/types/factory";

const waiting = (actor: WaitingActor["actor"], name?: string | null): WaitingActor =>
  ({ actor, reason_code: "x", summary: "The summary.", name });

// #2140: the API value "unknown" is never shown as an actor. The owner and the verifier are named.
describe("waitingSentence", () => {
  it("shows Not determined with the summary, never the word unknown", () => {
    expect(waitingSentence(waiting("unknown"))).toBe("Not determined: The summary.");
    expect(waitingSentence(waiting("unknown", "B4"))).not.toMatch(/unknown/i);
    // The dependency is known: its text says what the item waits for.
    expect(waitingSentence({ ...waiting("unknown"), reason_code: "dependency_hold" })).toBe("The summary.");
    // The reason is a whole sentence with what to do.
    expect(waitingSentence({ ...waiting("human"), reason_code: "other_factory_label" })).toBe("The summary.");
    // #3451: the host holds new work. The text says so by itself.
    for (const reason_code of ["queued_low_disk", "queued_low_memory", "queued_host_unread"]) {
      expect(waitingSentence({ ...waiting("unknown"), reason_code })).toBe("The summary.");
    }
  });

  it.each([
    ["owner", "B4", "Waiting for owner (B4): The summary."],
    ["verifier", "V1", "Waiting for verifier (V1): The summary."],
    ["verifier", null, "Waiting for verifier: The summary."],
    ["ci", undefined, "Waiting for CI: The summary."],
    ["leader", undefined, "Waiting for Leader: The summary."],
    ["operator", undefined, "Waiting for Director: The summary."],
  ] as const)("names %s with %s", (actor, name, text) => {
    expect(waitingSentence(waiting(actor, name))).toBe(text);
  });
});
