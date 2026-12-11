import type { FactoryUser as DirectoryUser } from '@/features/users/api'

export type FactoryUser = DirectoryUser & { removed_at?: string | null }

export interface TeamDirector {
  user_id: number
  display_name: string
  added_at: string
  added_by_user_id: number | null
}

export interface TeamDirectors {
  created_by_user_id: number | null
  directors: TeamDirector[]
}
