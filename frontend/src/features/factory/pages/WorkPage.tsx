import { WaitingNotice } from "../components/MilestoneStates";
import { WorkResults } from "../components/WorkResults";
import { factoryQuery } from "../filterHelpers";
import { FactoryFilters } from "../filters";
import { useFactoryFilters } from "../filterOptions";
import { useRememberedWorkFilters } from "../rememberedWorkFilters";

export function WorkPage() {
  useRememberedWorkFilters();
  const { params, ready } = useFactoryFilters(true);
  // Active work is the default: every item that is not finished.
  const withDefault = new URLSearchParams(params);
  if (!withDefault.get("category")) withDefault.set("category", "open");
  const query = factoryQuery(withDefault, true);
  const owner = params.get("owner_slot_id");
  return (
    <section className="space-y-5">
      <h2 className="text-2xl font-semibold">Work</h2>
      <p className="text-muted-foreground">
        Work across your teams. Open an item to see its history and actions.
      </p>
      <FactoryFilters work />
      {ready && !owner && (
        <WaitingNotice
          teamId={Number(params.get("team_id")) || undefined}
          scopeId={Number(params.get("scope_id")) || undefined}
        />
      )}
      {ready && (
        <WorkResults key={query} query={query} showOwnerQueue={Boolean(owner) && withDefault.get("category") === "queued"} />
      )}
    </section>
  );
}
