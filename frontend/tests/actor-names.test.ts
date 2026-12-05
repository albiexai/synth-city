import { describe, expect, it } from "vitest";
import { actorEvidence, actorText } from "@/features/factory/actorNames";

// v4.4.1: a required check is shown by its name, not its full identity "owner/repo[app]:name"
describe("actor names", () => { // invariant
  it("shows a required check by its name, and keeps other actors as before", () => {
    expect(actorText("albiexai/synth-city[github-actions]:Full backend regression tests")).toBe("Full backend regression tests");
    expect(actorText("o/a1[github-actions]:e2e")).toBe("e2e");
    expect(actorText("leader")).toBe("leader");
    expect(actorText("member:57", { "member:57": "V1 GPT-6.2 Astra reviewer" })).toBe("V1 GPT-6.2 Astra reviewer");
    expect(actorText("member:58")).toBe("Member #58");
    expect(actorText("o/r[github-actions]:E2E shard ${{ matrix.shard }}")).toBe("E2E shard …");
  });

  it("keeps a required check's full identity beside its name, and reads any other actor as actorText", () => {
    expect(actorEvidence("o/a1[github-actions]:e2e")).toBe("e2e (o/a1[github-actions]:e2e)");
    expect(actorEvidence("o/a2[github-actions]:e2e")).toBe("e2e (o/a2[github-actions]:e2e)");
    expect(actorEvidence("member:57", { "member:57": "V1" })).toBe("V1");
    expect(actorEvidence("leader")).toBe("leader");
  });
});
