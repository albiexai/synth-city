import { Copy } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import { usePermissions } from '@/features/auth/usePermissions'
import { useObservation } from '@/features/factory/reads'
import type { ConnectPhone as ConnectPhoneRead } from '../types'

/**
 * #2129: add this factory to the Android app. The server answers only to an admin, and only when sign-in is on, the
 * device flow is on and the public URL is HTTPS. Any other answer, a refusal or a failed read shows nothing (no data).
 * The code holds the public address and the factory id, no secret.
 */
export function ConnectPhone() {
  // Only an admin session asks. The browser sends no Director key on this read, so any other caller would be refused (401).
  const { mode, role } = usePermissions()
  const read = useObservation<ConnectPhoneRead>(mode === 'session' && role === 'admin' ? 'installation/connect-phone' : null, false)
  const answer = read.data
  if (!answer?.available) return null

  const copy = () => navigator.clipboard.writeText(answer.payload).then(
    () => toast.success('Copied the connection text.'), () => toast.error('Copy failed. Select the text and copy it.'),
  )
  return (
    <section aria-labelledby="connect-phone-title" className="flex flex-col gap-4 rounded-lg border bg-card p-4 sm:flex-row">
      {/* A data URI in an image tag never runs a script. The white ground keeps the code readable in the dark theme. */}
      <img
        alt="QR code that adds this factory to the Synth City app"
        src={`data:image/svg+xml;utf8,${encodeURIComponent(answer.svg)}`}
        className="size-48 shrink-0 self-center rounded bg-white sm:self-start"
      />
      <div className="min-w-0 flex-1 space-y-2">
        <h3 id="connect-phone-title" className="text-lg font-semibold">Connect a phone</h3>
        <p className="text-sm text-muted-foreground">
          In the Android app, choose Add a factory and scan this code. You can also paste the text below.
          The code holds the address and the id of this factory. It holds no key.
        </p>
        <Label htmlFor="connect-phone-text">Connection text</Label>
        <Textarea id="connect-phone-text" readOnly rows={5} value={answer.payload} className="field-sizing-content break-all font-mono text-xs" />
        <Button type="button" variant="outline" onClick={copy}><Copy className="mr-2 h-4 w-4" />Copy text</Button>
      </div>
    </section>
  )
}
