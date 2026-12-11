import { useEffect, useState } from 'react'
import { failureMessage } from '@/features/users/api'
import type { FactoryUser, TeamDirectors } from '@/types/users'
import { listTeamDirectors, listUsers } from './directorsApi'

export interface DirectorRead {
  listing: TeamDirectors | null
  users: FactoryUser[] | null
  error: string | null
  refresh(): void
}

type Snapshot = Omit<DirectorRead, 'refresh'> & { presetId: number }

export function useTeamDirectors(presetId: number | undefined): DirectorRead {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    if (presetId === undefined) return
    const controller = new AbortController()
    void Promise.allSettled([
      listTeamDirectors(presetId, controller.signal),
      listUsers(controller.signal),
    ]).then(([assignment, directory]) => {
      if (controller.signal.aborted) return
      const listing = assignment.status === 'fulfilled' && Array.isArray(assignment.value?.directors)
        ? assignment.value : null
      const users = directory.status === 'fulfilled' && Array.isArray(directory.value) ? directory.value : null
      setSnapshot({
        presetId,
        listing,
        users,
        error: listing ? null : assignment.status === 'rejected'
          ? failureMessage(assignment.reason, 'Director assignments could not be loaded.')
          : 'Director assignments could not be loaded.',
      })
    })
    return () => controller.abort()
  }, [presetId, revision])

  const current = snapshot?.presetId === presetId ? snapshot : null
  return {
    listing: current?.listing ?? null,
    users: current?.users ?? null,
    error: current?.error ?? null,
    refresh: () => setRevision((value) => value + 1),
  }
}

export function directorActorLabel(users: FactoryUser[] | null, id: number): string {
  if (!users) return 'User details unavailable'
  const user = users.find(({ id: userId }) => userId === id)
  if (!user || user.removed_at) return user?.github_login ? `removed user (${user.github_login})` : 'removed user'
  return user.github_login ?? user.display_name
}

export function directorDate(value: string): string | null {
  const date = new Date(/(?:Z|[+-]\d\d:\d\d)$/i.test(value) ? value : `${value}Z`)
  return Number.isNaN(date.getTime()) ? null : date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })
}
