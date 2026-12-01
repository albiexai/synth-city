import { ExternalLink } from 'lucide-react'
import { docsUrl } from '@/lib/constants'

export function Footer() {
  return (
    <footer className="border-t border-border/40 bg-background/50 px-4 py-1">
      <div className="flex items-center justify-between text-xs text-muted-foreground">
        <span className="flex flex-wrap items-center gap-x-3">
          <span>Synth City v{APP_VERSION}</span>
          <a
            href={docsUrl()}
            target="_blank"
            rel="noopener noreferrer"
            aria-label="Documentation (opens in a new tab)"
            className="inline-flex min-h-6 items-center gap-1 rounded-sm hover:text-foreground transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
          >
            Documentation
            <ExternalLink aria-hidden="true" className="h-3 w-3" />
          </a>
        </span>
        <a
          href="https://github.com/albiexai/synth-city"
          target="_blank"
          rel="noopener noreferrer"
          className="hover:text-foreground transition-colors"
        >
          GitHub
        </a>
      </div>
    </footer>
  )
}
