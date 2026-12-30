import { useState } from "react";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { Button, buttonVariants } from "@/components/ui/button";
import { categories, harnesses } from "./filterHelpers";
import { useFactoryFilters, type FilterOption } from "./filterOptions";
import { WORK_FILTER_CHANGE } from "./rememberedWorkFilters";

const select = "h-9 rounded-md border bg-background px-2";

export function NameSelect({
  label,
  all,
  options,
  value,
  onChange,
}: {
  label: string;
  all: string;
  options: FilterOption[];
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <label className="grid gap-1 text-sm">
      {label}
      <select
        className={`${select} max-w-64`}
        value={value}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value="">{all}</option>
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    </label>
  );
}

// Active is every item that is not finished. A link can also name one category.
const CHIPS: [string, string][] = [
  ["open", "Active"],
  ["finished", "Finished"],
  ["all", "All"],
];

function CategoryChips({
  value,
  showQueued,
  onChange,
}: {
  value: string;
  showQueued: boolean;
  onChange: (value: string) => void;
}) {
  const choices = showQueued ? [...CHIPS, ["queued", "Queued"]] : CHIPS;
  const chips = choices.some(([id]) => id === value)
    ? choices
    : [...choices, [value, categories[value as keyof typeof categories] ?? value]];
  return (
    <div role="group" aria-label="Category" className="flex items-end gap-2">
      {chips.map(([id, label]) => (
        <button
          key={id}
          type="button"
          aria-pressed={id === value}
          onClick={() => onChange(id)}
          className={`h-9 rounded-full border px-3 text-sm ${
            id === value
              ? "border-primary bg-accent font-medium"
              : "text-muted-foreground hover:bg-accent"
          }`}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

// One removable chip for each filter that is set. The remove button drops only that filter.
function FilterChips({ chips, onRemove }: { chips: { key: string; text: string }[]; onRemove: (key: string) => void }) {
  if (chips.length === 0) return null;
  return (
    <div role="group" aria-label="Active filters" className="flex min-w-0 max-w-full flex-wrap items-center gap-2">
      {chips.map(({ key, text }) => (
        <span key={key} className="inline-flex min-h-9 min-w-0 max-w-full items-center rounded-full border border-primary bg-accent pl-3 text-sm">
          <span className="min-w-0 py-1 [overflow-wrap:anywhere]">{text}</span>
          <button
            type="button"
            aria-label={`Remove filter ${text}`}
            onClick={() => onRemove(key)}
            className="h-9 shrink-0 rounded-full px-3 text-muted-foreground hover:text-foreground"
          >
            ×
          </button>
        </span>
      ))}
    </div>
  );
}

export function FactoryFilters({
  work = false,
  defaultWorkCategory = "open",
}: {
  work?: boolean;
  repository?: boolean;
  defaultWorkCategory?: "open" | "all";
}) {
  const [raw, setParams] = useSearchParams();
  const location = useLocation();
  const { params, unknown, teams, repositories, owners, ready } = useFactoryFilters(work);
  const [open, setOpen] = useState(false);
  const owner = params.get("owner_slot_id") ?? "";
  const update = (name: string, value: string) => {
    // Values that name nothing are dropped on any change.
    const next = new URLSearchParams(params);
    next.delete("cursor");
    if (work && (name === "team_id" || name === "scope_id") && next.get("campaign_id") !== "all")
      next.delete("campaign_id");
    if (value) next.set(name, value);
    else next.delete(name);
    setParams(next, { state: WORK_FILTER_CHANGE });
  };
  const active = ["team_id", "scope_id", "provider"].some((key) =>
    raw.has(key),
  ) || (work && (raw.has("owner_slot_id") || raw.has("campaign_id") || raw.has("dependency"))) ||
    (raw.has("category") && raw.get("category") !== defaultWorkCategory);
  const names = unknown.map((key) => ({ team_id: "team", scope_id: "repository", owner_slot_id: "owner" })[key]);
  // The chips read the same name lists as the selects. A value that passed the check but is not in the list (the
  // list can be one page of many) still draws a chip, named by its number, so it can be removed. While the names load
  // no such chip is drawn, so a name does not flash as a number.
  const named = (list: { value: string; label: string }[], value: string | null, noun: string) =>
    value ? list.find((option) => option.value === value)?.label ?? (ready ? `${noun} ${value}` : undefined) : undefined;
  const provider = params.get("provider");
  const chips = [
    { key: "team_id", prefix: "Team", text: named(teams, params.get("team_id"), "team") },
    { key: "scope_id", prefix: "Repository", text: named(repositories, params.get("scope_id"), "scope") },
    { key: "provider", prefix: "Harness", text: provider ? harnesses[provider as keyof typeof harnesses] ?? provider : undefined },
    { key: "owner_slot_id", prefix: "Owner", text: work ? named(owners, owner || null, "slot") : undefined },
  ].flatMap(({ key, prefix, text }) => (text ? [{ key, text: `${prefix}: ${text}` }] : []));
  if (work && params.get("dependency") === "true") chips.push({ key: "dependency", text: "Dependency problems" });
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="button"
          variant="outline"
          aria-expanded={open}
          aria-controls="factory-filter-panel"
          onClick={() => setOpen((value) => !value)}
        >
          Filter
        </Button>
        <FilterChips chips={chips} onRemove={(key) => update(key, "")} />
        {work && (
          <CategoryChips
            value={params.get("category") ?? defaultWorkCategory}
            showQueued={Boolean(owner)}
            onChange={(value) => update("category", value === defaultWorkCategory ? "" : value)}
          />
        )}
        {active && (
          <Link
            className={buttonVariants({ variant: "outline" })}
            to={{ pathname: location.pathname }}
            state={WORK_FILTER_CHANGE}
          >
            Reset filters
          </Link>
        )}
      </div>
      {open && (
        <form
          id="factory-filter-panel"
          className="flex flex-wrap items-end gap-3 rounded-lg border bg-card p-3"
          onSubmit={(event) => event.preventDefault()}
          aria-label="Delivery filters"
        >
          {teams.length > 1 && (
            <NameSelect
              label="Team"
              all="All teams"
              options={teams}
              value={params.get("team_id") ?? ""}
              onChange={(value) => update("team_id", value)}
            />
          )}
          {repositories.length > 1 && (
            <NameSelect
              label="Repository"
              all="All repositories"
              options={repositories}
              value={params.get("scope_id") ?? ""}
              onChange={(value) => update("scope_id", value)}
            />
          )}
          <label className="grid gap-1 text-sm">
            Assigned harness
            <select
              className={select}
              value={params.get("provider") ?? ""}
              onChange={(event) => update("provider", event.target.value)}
            >
              <option value="">All harnesses</option>
              {Object.entries(harnesses).map(([id, label]) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          {work && (
            <NameSelect label="Owner" all="All owners" options={owners} value={owner}
              onChange={(value) => update("owner_slot_id", value)} />
          )}
        </form>
      )}
      {names.length > 0 && (
        <p role="status" className="text-sm">
          The {names.join(" and ")} in this link {names.length > 1 ? "were" : "was"} not
          found, so {names.length > 1 ? "those filters are" : "that filter is"} ignored.
        </p>
      )}
    </div>
  );
}
