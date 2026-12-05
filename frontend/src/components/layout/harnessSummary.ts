import { scopedVersionBadge } from "../../features/harnesses/versionLine";
import { harnesses as shortNames } from "../../features/factory/filterHelpers";

type HarnessStatus = {
  id?: string; display_name: string; installed: boolean; version?: string | null; unavailable_reason?: string | null;
  version_user?: string | null; version_source?: string | null; version_unknown_reason?: string | null;
};

// The provider list names Codex "Codex CLI"; its API display name is the shorter "Codex".
const nameOf = (harness: HarnessStatus) => (harness.id === "codex-cli" ? shortNames["codex-cli"] : harness.display_name);

/** One header badge for every harness, so the header keeps one row as harnesses are added. */
export function harnessSummary(harnesses: HarnessStatus[], selected?: Pick<HarnessStatus, "installed"> | null) {
  const installed = harnesses.filter((harness) => harness.installed).length;
  const noun = harnesses.length === 1 ? "harness" : "harnesses";
  return {
    label: `${installed} installed`,
    problem: selected?.installed === false,
    title: [`${installed} of ${harnesses.length} supported ${noun} installed for this factory`,
      ...harnesses.map((harness) => {
        // A chosen user's version (or its unknown message) is named whether or not the controller has a claude of its own.
        const scoped = scopedVersionBadge(harness);
        if (scoped) {
          const named = harness.version ? `${scoped} (${harness.version_user})` : scoped;
          return harness.installed
            ? `${nameOf(harness)} ${named}`
            : `${nameOf(harness)} ${named}; controller binary missing${harness.unavailable_reason ? `: ${harness.unavailable_reason}` : ""}`;
        }
        return harness.installed
          ? `${nameOf(harness)} ${harness.version ? `v${harness.version}` : "installed"}`
          : `${nameOf(harness)} missing${harness.unavailable_reason ? `: ${harness.unavailable_reason}` : ""}`;
      }),
    ].join("\n"),
  };
}
