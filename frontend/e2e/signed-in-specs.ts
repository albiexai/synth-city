// SI-C10 (#2664): the specs that run in the `signed-in` project: required sign-in, and the admin's session in the page.
// Every other spec runs in the old project, with sign-in off. The list grows until SI-C11 removes the old project.
export const SIGNED_IN_SPECS = [
  'g0/contrast-helper.spec.ts',
  'g0/invalid-id.spec.ts',
  'g0/person.spec.ts',
  'g1/filters.spec.ts',
  'g1/identity.spec.ts',
  'g1/legacy-routes.spec.ts',
  'g1/no-poll-flicker.spec.ts',
  'g1/repositories-mobile-390.spec.ts',
  'g1/route-fetch.spec.ts',
  'g1/work-mobile-390.spec.ts',
  'lane-a/chain-view.spec.ts',
  'lane-a/item-page.spec.ts',
  'lane-e/session-list.spec.ts',
  'lane-e/team-lanes.spec.ts',
  'lane-f/controls.spec.ts',
  'lane-f/harness-list.spec.ts',
  'lane-f/harness-page.spec.ts',
  'lane-f/loading.spec.ts',
  'lane-f/local-signin.spec.ts',
  'lane-f/navigation.spec.ts',
  'lane-f/projects-a11y.spec.ts',
  'lane-f/quick-switcher.spec.ts',
  'lane-f/sidebar-nav.spec.ts',
  'lane-g/ci-unreadable.spec.ts',
  'lane-g/no-active-project.spec.ts',
  'lane-g/release-reminders.spec.ts',
  'lane-g/supervisor-line.spec.ts',
].map((spec) => `**/e2e/${spec}`)

// #3225: these run in both projects, because the header differs with a session. SI-C11 removes this list with the old project.
export const BOTH_PROJECTS_SPECS = ['g1/header-layout.spec.ts'].map((spec) => `**/e2e/${spec}`)
