import { useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'
import { MoreHorizontal } from 'lucide-react'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { ReadOnlyNotice } from '@/features/agent-teams/ReadOnlyNotice'

export interface RowMenuItem {
  label: string
  onSelect: () => void
  disabled?: boolean
  reason?: string | null
}

const FOCUSABLE_ITEM = '[role="menuitem"]:not(:disabled)'

/** An action menu with keyboard navigation and readable permission refusals. The button shows three dots, or `children`. */
export function RowMenu({ label, items, children, className = 'p-1.5' }: { label: string; items: RowMenuItem[]; children?: ReactNode; className?: string }) {
  const [open, setOpen] = useState(false)
  const id = useId()
  const menu = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const notices = new Map<string, string>()
  for (const { reason } of items) {
    if (reason && !notices.has(reason)) {
      notices.set(reason, `${id}-${notices.size}`)
    }
  }

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
    event.preventDefault()
    const entries = [...(menu.current?.querySelectorAll<HTMLButtonElement>(FOCUSABLE_ITEM) ?? [])]
    const index = entries.indexOf(event.target as HTMLButtonElement)
    const next = event.key === 'ArrowDown' ? index + 1 : index - 1
    entries[(next + entries.length) % entries.length]?.focus()
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          ref={trigger}
          type="button"
          aria-label={label}
          aria-haspopup="menu"
          className={`rounded-md border hover:bg-accent focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring ${className}`}
        >
          {children ?? <MoreHorizontal aria-hidden="true" className="h-4 w-4" />}
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        role="presentation"
        className="max-h-[var(--radix-popover-content-available-height)] w-64 max-w-[calc(100vw-2rem)] overflow-y-auto"
        onOpenAutoFocus={(event) => {
          event.preventDefault()
          const target = menu.current?.querySelector<HTMLButtonElement>(FOCUSABLE_ITEM) ?? menu.current
          target?.focus()
        }}
        onCloseAutoFocus={(event) => event.preventDefault()}
        onEscapeKeyDown={(event) => {
          event.preventDefault()
          setOpen(false)
          trigger.current?.focus()
        }}
      >
        <div ref={menu} role="menu" aria-label={label} tabIndex={-1} onKeyDown={onKeyDown}>
          {items.map((item) => (
            <button
              key={item.label}
              type="button"
              role="menuitem"
              disabled={item.disabled}
              aria-disabled={item.reason ? true : undefined}
              aria-describedby={item.reason ? notices.get(item.reason) : undefined}
              onClick={() => {
                if (item.reason) return
                setOpen(false)
                item.onSelect()
              }}
              className={`block w-full rounded px-2 py-1.5 text-left text-sm focus-visible:bg-accent focus-visible:outline-hidden disabled:opacity-50 aria-disabled:opacity-50 ${item.reason ? 'cursor-not-allowed' : 'hover:bg-accent'}`}
            >
              {item.label}
            </button>
          ))}
        </div>
        {notices.size > 0 && (
          <div className="space-y-1.5 border-t px-2 py-2">
            {[...notices].map(([reason, noticeId]) => <ReadOnlyNotice key={reason} id={noticeId} reason={reason} />)}
          </div>
        )}
      </PopoverContent>
    </Popover>
  )
}
