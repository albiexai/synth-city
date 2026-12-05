import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import type { RepositoryTestDetector, RepositoryTestSuite } from "@/types/agentTeams"

const detectors: Record<RepositoryTestDetector, string> = {
  pytest: "pytest", unittest: "unittest", javascript: "Jest, Vitest or Mocha", playwright: "Playwright",
  google_test: "Google Test", catch2: "Catch2", check: "Check", go: "Go",
  rust: "Rust", junit: "JUnit", xunit: "xUnit", regex: "Custom regex",
}
const MAX_SUITES = 32

function normalizeTestSuites(suites: RepositoryTestSuite[] = []): RepositoryTestSuite[] {
  return suites.map((suite) => ({
    name: suite.name.trim(),
    workflow: suite.workflow.trim(),
    job: suite.job.trim(),
    report_glob: suite.report_glob?.trim() || null,
    artifact_glob: suite.artifact_glob?.trim() || null,
    source_globs: (suite.source_globs ?? []).map((glob) => glob.trim()).filter(Boolean),
    detector: suite.detector || null,
    source_regex: suite.detector === "regex" ? suite.source_regex || null : null,
  }))
}

function sameTestSuites(first?: RepositoryTestSuite[], second?: RepositoryTestSuite[]): boolean {
  return JSON.stringify(normalizeTestSuites(first)) === JSON.stringify(normalizeTestSuites(second))
}

function invalidTestSuites(suites: RepositoryTestSuite[] = []): boolean {
  const clean = normalizeTestSuites(suites)
  const names = new Set(clean.map((suite) => suite.name.toLowerCase()))
  return names.size !== clean.length || clean.some((suite) =>
    !suite.name || !suite.workflow || !suite.job || (suite.artifact_glob && !suite.report_glob) ||
    (suite.detector === "regex" && !suite.source_regex),
  )
}

// eslint-disable-next-line react-refresh/only-export-components -- Shared with the two settings save paths.
export { invalidTestSuites, normalizeTestSuites, sameTestSuites }

export function TestSuiteEditor({
  suites = [], suggestions = [], onChange, disabled,
}: {
  suites?: RepositoryTestSuite[]
  suggestions?: RepositoryTestSuite[]
  onChange: (suites: RepositoryTestSuite[]) => void
  disabled?: boolean
}) {
  const update = (index: number, patch: Partial<RepositoryTestSuite>) =>
    onChange(suites.map((suite, position) => position === index ? { ...suite, ...patch } : suite))

  return (
    <fieldset className="space-y-3 rounded border p-3" disabled={disabled}>
      <legend className="px-1 text-sm font-medium">Test suites</legend>
      {suggestions.length > 0 && (
        <div className="space-y-2">
          <p className="text-sm">Suggestions from recent GitHub Actions jobs</p>
          <ul className="space-y-1">
            {suggestions.map((suite) => (
              <li key={JSON.stringify([suite.workflow, suite.job])} className="flex flex-wrap items-center gap-2 text-sm">
                <span>{suite.workflow} · {suite.job}</span>
                <Button type="button" size="sm" variant="outline"
                  disabled={suites.length >= MAX_SUITES || suites.some((item) => item.workflow === suite.workflow && item.job === suite.job)}
                  onClick={() => onChange([...suites, suite])}>
                  Add suggested {suite.job}
                </Button>
              </li>
            ))}
          </ul>
        </div>
      )}
      {suites.map((suite, index) => (
        <fieldset key={index} className="grid gap-2 rounded border p-3 sm:grid-cols-2">
          <legend className="px-1 text-sm font-medium">{suite.name || "New suite"}</legend>
          <label className="space-y-1 text-sm">Suite name
            <Input required maxLength={255} value={suite.name} onChange={(e) => update(index, { name: e.target.value })} />
          </label>
          <label className="space-y-1 text-sm">Workflow name
            <Input required maxLength={255} value={suite.workflow} onChange={(e) => update(index, { workflow: e.target.value })} />
          </label>
          <label className="space-y-1 text-sm">Job name
            <Input required maxLength={255} value={suite.job} onChange={(e) => update(index, { job: e.target.value })} />
          </label>
          <label className="space-y-1 text-sm">Report file glob
            <Input maxLength={255} placeholder="**/junit*.xml" value={suite.report_glob ?? ""} onChange={(e) => update(index, { report_glob: e.target.value })} />
          </label>
          <label className="space-y-1 text-sm">Report artifact glob
            <Input maxLength={255} value={suite.artifact_glob ?? ""} onChange={(e) => update(index, { artifact_glob: e.target.value })} />
          </label>
          <label className="space-y-1 text-sm">Detector
            <select className="block h-9 w-full rounded-md border bg-background px-2" value={suite.detector ?? ""}
              onChange={(e) => update(index, { detector: (e.target.value || null) as RepositoryTestDetector | null })}>
              <option value="">None</option>
              {Object.entries(detectors).map(([key, title]) => <option key={key} value={key}>{title}</option>)}
            </select>
          </label>
          <label className="space-y-1 text-sm">Source globs, one per line
            <textarea className="block w-full rounded-md border bg-background px-2 py-1" rows={2}
              value={(suite.source_globs ?? []).join("\n")} onChange={(e) => update(index, { source_globs: e.target.value.split("\n") })} />
          </label>
          {suite.detector === "regex" && <label className="space-y-1 text-sm">Source regex
            <Input required maxLength={160} value={suite.source_regex ?? ""} onChange={(e) => update(index, { source_regex: e.target.value })} />
            <span className="text-xs text-muted-foreground">Start with ^ and use at most one *, + or ?.</span>
          </label>}
          <div className="sm:col-span-2">
            <Button type="button" variant="outline" size="sm"
              onClick={() => onChange(suites.filter((_, position) => position !== index))}>
              Remove {suite.name || "new suite"}
            </Button>
          </div>
        </fieldset>
      ))}
      {invalidTestSuites(suites) && <p className="text-xs text-muted-foreground">
        Enter a unique name, workflow and job for each suite. Complete any artifact glob or custom regex settings.
      </p>}
      <Button type="button" variant="outline" size="sm" disabled={suites.length >= MAX_SUITES}
        onClick={() => onChange([...suites, { name: "", workflow: "", job: "" }])}>
        Add suite
      </Button>
    </fieldset>
  )
}
