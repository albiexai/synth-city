import { useState } from 'react'
import type { GithubAccount } from './api'

export function UserAvatar({ name, src }: { name: string; src: string | null }) {
  const [failedSrc, setFailedSrc] = useState<string | null>(null)
  const initials = name.trim().split(/\s+/).slice(0, 2).map((part) => part[0]?.toUpperCase()).join('')
  return (
    <span aria-hidden="true" className="flex size-9 shrink-0 items-center justify-center overflow-hidden rounded-full bg-primary/15 text-xs font-semibold text-primary">
      {src && src !== failedSrc
        ? <img alt="" src={src} referrerPolicy="no-referrer" onError={() => setFailedSrc(src)} className="size-full object-cover" />
        : initials}
    </span>
  )
}

export function AccountPreview({ account, claim = false }: { account: GithubAccount; claim?: boolean }) {
  const year = account.created_at?.slice(0, 4)
  return (
    <div className="flex items-start gap-3 rounded-lg border bg-muted/50 p-3">
      <UserAvatar name={account.name ?? account.login} src={account.avatar_url} />
      <div className="min-w-0 space-y-1">
        <p className="break-words text-sm font-semibold">
          {claim && 'Is this you? '}{account.name ?? account.login}{' '}
          <span className="font-normal text-muted-foreground">@{account.login}</span>
        </p>
        <p className="font-mono text-xs text-muted-foreground">GitHub account {account.github_user_id}{year && ` · joined ${year}`}</p>
        <p className="text-xs text-muted-foreground">
          {claim ? "This account becomes the first admin. Cancel if it isn't yours."
            : 'Saving uses this account number. If the login changes hands since this preview, saving is refused.'}
        </p>
      </div>
    </div>
  )
}
