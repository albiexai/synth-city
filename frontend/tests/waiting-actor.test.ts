import { describe, expect, it } from "vitest";
import { waitingActorLabel, waitingPhrase } from "../src/features/factory/waitingActor";

// #2140: the Work page never prints the word "unknown" as the one a verifying item waits for, and names
// the owner and the verifier when the factory stored who they are.
describe("who a work item waits for", () => { // invariant
  it("labels every actor in plain words, and never prints unknown", () => {
    const labels = ["owner", "leader", "operator", "human", "ci", "verifier", "unknown"].map(waitingActorLabel);
    expect(labels).toEqual(["owner", "Leader", "Director", "human", "CI", "verifier", "Not determined"]);
    expect(labels.join(" ")).not.toMatch(/unknown/i);
  });

  it.each([
    [{ actor: "ci", summary: "Required checks are running." }, "Waiting for CI: Required checks are running."],
    [{ actor: "owner", name: "B4", summary: "Changes are requested at the current head." },
      "Waiting for owner B4: Changes are requested at the current head."],
    [{ actor: "verifier", name: "V1", summary: "No verifier acceptance is recorded at the current head." },
      "Waiting for verifier V1: No verifier acceptance is recorded at the current head."],
    [{ actor: "verifier", summary: "No verifier acceptance is recorded at the current head." },
      "Waiting for verifier: No verifier acceptance is recorded at the current head."],
    [{ actor: "unknown", summary: "Required checks have not been observed at the current head." },
      "Not determined: Required checks have not been observed at the current head."],
  ])("writes the sentence for %j", (waiting, sentence) => {
    expect(waitingPhrase(waiting)).toBe(sentence);
    expect(waitingPhrase(waiting)).not.toMatch(/unknown/i);
  });
});
