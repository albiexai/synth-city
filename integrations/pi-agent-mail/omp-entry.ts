import type { OmpAPI } from './activity.ts'
import { registerMail } from './extension.ts'

export default function deckOmpMail(omp: OmpAPI) {
  if (process.env.SYNTH_CITY_MAIL_OPT_IN !== '1') return
  registerMail(omp, 'omp-cli')
  // Keep the guards active even if Agent Mail fails to register.
  omp.on('tool_call', event => {
    if (event.toolName === 'ask') {
      return { block: true, reason: 'Unattended Synth City sessions cannot ask interactive questions.' }
    }
  })
  omp.on('tool_approval_requested', (event, ctx) => {
    if (event.answerable) ctx.resolveToolApproval(event.approvalId, 'deny')
  })
}
