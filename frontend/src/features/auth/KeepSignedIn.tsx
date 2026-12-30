import { useId } from 'react'
import { Checkbox } from '@/components/ui/checkbox'

/** SI-A10 (#2921): the person's choice to stay signed in, for all tabs of this browser. Only for a factory that offers it. */
export function KeepSignedIn({ checked, disabled, onChange }: { checked: boolean; disabled: boolean; onChange: (checked: boolean) => void }) {
  const id = useId()
  return (
    <div className="flex items-start gap-2.5">
      <Checkbox id={id} aria-describedby={`${id}-hint`} className="mt-0.5" checked={checked} disabled={disabled} onCheckedChange={(next) => onChange(next === true)} />
      <div className="text-sm">
        <label htmlFor={id}>Keep me signed in on this computer</label>
        <p id={`${id}-hint`} className="text-[13px] text-muted-foreground sm:text-xs">Use this only on your own computer.</p>
      </div>
    </div>
  )
}
