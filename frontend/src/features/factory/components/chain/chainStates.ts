import type { ChainState } from "@/types/factory";

// The words of the approved mockup (DP-V1b).
export const chainStates: Record<ChainState, string> = {
  delivered: "Delivered",
  under_way: "Under way",
  ready: "Ready",
  blocked: "Blocked",
  label_missing: "Label missing",
  needs_attention: "Needs attention",
};
