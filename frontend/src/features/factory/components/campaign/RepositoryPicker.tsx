// #1520 (#1254 part 3): the repository picker of the live campaign page. The choice lives in the URL, so the page can be
// shared and Back works. The picker only chooses: every section reads the per-repository snapshot.

export function RepositoryPicker({ names, value, onChange }: { names: string[]; value: string; onChange: (value: string) => void }) {
  return (
    <label className="grid w-full min-w-0 gap-1 text-sm sm:w-80">
      Repository
      <select
        className="h-11 w-full min-w-0 rounded-md border bg-background px-2"
        value={value}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value="">All repositories in this campaign ({names.length})</option>
        {names.map((name) => <option key={name} value={name}>{name}</option>)}
      </select>
    </label>
  );
}

/** What a chosen repository means for cost and Agent Mail: they belong to members, so they are not split. */
export function RepositoryNote({ repository }: { repository: string }) {
  return (
    <p className="text-sm text-muted-foreground wrap-anywhere">
      Showing {repository}. Choosing a repository recalculates every section for it. Cost and Agent Mail stay team-wide: they
      belong to members, not repositories.
    </p>
  );
}
