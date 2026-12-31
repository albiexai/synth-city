import { CheckCircle2, Circle, Factory, Lock, PlayCircle, Tag, TriangleAlert, type LucideIcon } from "lucide-react";
import type { ChainState } from "@/types/factory";

// The words and symbols of the approved mockup (DP-V1b). A state never shows by colour alone.
export const chainStates: Record<ChainState, { label: string; icon: LucideIcon; text: string; station: string }> = {
  delivered: { label: "Delivered", icon: CheckCircle2, text: "text-success", station: "border-success bg-success/10" },
  under_way: { label: "Under way", icon: PlayCircle, text: "text-success", station: "border-success" },
  ready: { label: "Ready", icon: Circle, text: "text-foreground", station: "" },
  blocked: { label: "Blocked", icon: Lock, text: "text-muted-foreground", station: "" },
  label_missing: { label: "Label missing", icon: Tag, text: "text-muted-foreground", station: "border-dashed" },
  needs_attention: { label: "Needs attention", icon: TriangleAlert, text: "text-foreground", station: "border-warning bg-warning/15" },
  with_another_factory: { label: "With another factory", icon: Factory, text: "text-muted-foreground", station: "border-dotted" },
};
