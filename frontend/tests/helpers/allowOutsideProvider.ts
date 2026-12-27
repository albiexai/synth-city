// #3301: with no PermissionsProvider above it, a component is refused. A suite that renders without one, and tests
// something else, opts in with its own vi.mock line. A component under a provider keeps the real rules.
import type * as Permissions from '../../src/features/auth/usePermissions'

const EVERYTHING: Permissions.Permissions = {
  mode: 'signed_out', role: null, canAct: () => true, whyNot: () => null, refresh: async () => undefined,
}

export function allowOutsideProvider(original: typeof Permissions): typeof Permissions {
  return {
    ...original,
    usePermissions: () => {
      const permissions = original.usePermissions()
      return permissions === original.OUTSIDE_PROVIDER ? EVERYTHING : permissions
    },
  }
}
