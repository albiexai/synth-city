// Spike #2626 (SI-SP1). The product's Vite config, plus a log of the address Vite
// sees and three switches. From frontend/:
//   npx vite --configLoader runner --config ../scripts/spikes/local-request/vite.spike.config.ts
// SPIKE_MARK_REMOTE=1   add A13a's header when the browser is not on this computer
// SPIKE_XFWD=1          act as a proxy that adds X-Forwarded-*
// SPIKE_REWRITE_HOST=1  act as a proxy that adds nothing and rewrites Host
import type { ClientRequest, IncomingMessage } from 'node:http'
import config from '../../../frontend/vite.config'

const MARK = 'X-Synth-City-Remote-Peer'
const isLoopback = (address = '') =>
  /^(127\.|::1$)/.test(address.replace(/^::ffff:/i, ''))

function seen(kind: string, proxyReq: ClientRequest, req: IncomingMessage) {
  const address = req.socket.remoteAddress
  console.log(`vite ${kind} ${req.url} remoteAddress=${address}`)
  if (!process.env.SPIKE_MARK_REMOTE) return
  proxyReq.removeHeader(MARK)
  if (!isLoopback(address)) proxyReq.setHeader(MARK, '1')
}

type Proxies = NonNullable<NonNullable<typeof config.server>['proxy']>
const api = config.server!.proxy!['/api'] as Exclude<Proxies[string], string>
api.configure = (proxy) => {
  proxy.on('proxyReq', (proxyReq, req) => seen('http', proxyReq, req))
  proxy.on('proxyReqWs', (proxyReq, req) => seen('ws', proxyReq, req))
}
if (process.env.SPIKE_XFWD) api.xfwd = true
if (process.env.SPIKE_REWRITE_HOST) api.changeOrigin = true

export default config
