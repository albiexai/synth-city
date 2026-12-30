import * as React from "react"
import { toast } from "sonner"
import { cn } from "@/lib/utils"

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: 'default' | 'destructive' | 'outline' | 'secondary' | 'ghost' | 'link'
  size?: 'default' | 'sm' | 'lg' | 'icon'
}

const variantClasses = {
  default: 'bg-primary text-primary-foreground shadow-sm hover:bg-primary/90',
  destructive: 'bg-destructive text-destructive-foreground shadow-xs hover:bg-destructive/90',
  outline: 'border border-input bg-background shadow-xs hover:bg-accent hover:text-accent-foreground',
  secondary: 'bg-secondary text-secondary-foreground shadow-xs hover:bg-secondary/80',
  ghost: 'hover:bg-accent hover:text-accent-foreground',
  link: 'text-primary underline-offset-4 hover:underline',
}

const sizeClasses = {
  default: 'h-9 px-4 py-2',
  sm: 'h-8 rounded-md px-3 text-xs',
  lg: 'h-10 rounded-md px-8',
  icon: 'h-9 w-9',
}

// eslint-disable-next-line react-refresh/only-export-components
export function buttonVariants({ variant = 'default', size = 'default', className = '' }: {
  variant?: keyof typeof variantClasses
  size?: keyof typeof sizeClasses
  className?: string
} = {}) {
  return cn(
    "inline-flex items-center justify-center whitespace-nowrap rounded-md text-sm font-medium transition-colors focus-visible:outline-hidden focus-visible:ring-1 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50 aria-disabled:cursor-not-allowed aria-disabled:opacity-50",
    variantClasses[variant],
    sizeClasses[size],
    className
  )
}

/** Show the text that describes a held-back control, where the person looks. */
function showReason(describedBy: string) {
  const reason = describedBy.split(/\s+/)
    .map((id) => document.getElementById(id)?.textContent?.trim())
    .filter(Boolean)
    .join(' ')
  // The id keeps one notice for one reason: a second press does not add a copy.
  if (reason) toast(reason, { id: describedBy })
}

const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant = 'default', size = 'default', onClick, ...props }, ref) => {
    // `aria-disabled` holds a button back but keeps it focusable, so its reason stays reachable.
    const held = props['aria-disabled'] === true || props['aria-disabled'] === 'true'
    const classes = buttonVariants({ variant, size, className })
    const refuse = (event: React.MouseEvent) => {
      event.preventDefault() // a submit button must not send its form
      event.stopPropagation() // nor act through a clickable parent
      if (props['aria-describedby']) showReason(props['aria-describedby'])
    }
    return (
      <button
        // A held-back button does not change on hover, whoever added the hover style.
        className={held ? classes.split(' ').filter((name) => !name.includes('hover:')).join(' ') : classes}
        ref={ref}
        {...props}
        onClick={held ? refuse : onClick}
      />
    )
  }
)
Button.displayName = "Button"

export { Button }
