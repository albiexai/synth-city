import deckOmpMail from './omp-entry.ts'
import type { OmpAPI } from './activity.ts'
import { manifest } from './manifest.ts'

const tools = new Set<string>()
const events = new Map<string, number>()
const api = {
  on(event: string) { events.set(event, (events.get(event) || 0) + 1) },
  registerTool(tool: { name: string }) { tools.add(tool.name) },
} as unknown as OmpAPI

deckOmpMail(api)
if (tools.size || events.size) throw new Error('mail_enabled_without_opt_in')
process.env.SYNTH_CITY_MAIL_OPT_IN = '1'
deckOmpMail(api)
if (tools.size !== manifest.length || manifest.some(tool => !tools.has(tool.name))
  || !events.has('session_start') || !events.has('session_shutdown') || !events.has('tool_call')
  || events.get('tool_approval_requested') !== 2) throw new Error('omp_mail_incomplete')
process.stdout.write('ready')
