import { isIPv4 } from 'node:net'
import type { ProxyOptions } from 'vite'

/**
 * Tells the controller that the browser is on another computer. Vite connects to the controller from this computer and
 * keeps the browser's `Host`, so without the mark such a browser can look local. The controller reads it in
 * `backend/app/services/request_locality.py`.
 */
export const REMOTE_PEER_HEADER = 'x-synth-city-remote-peer'

export function isLoopback(address: string | undefined): boolean {
  const plain = address?.replace(/^::ffff:/i, '') ?? ''
  return plain === '::1' || (isIPv4(plain) && plain.startsWith('127.'))
}

/** For `configure` of a proxy entry. A browser cannot set or remove the mark, and an unknown address gets it. */
export const markRemotePeer: NonNullable<ProxyOptions['configure']> = (proxy) => {
  // Not `proxyReq`: the proxy leaves that event out when the browser sends an `Expect` header. `start` comes for every
  // HTTP request, before the proxy copies the headers.
  proxy.on('start', (req) => {
    delete req.headers[REMOTE_PEER_HEADER]
    if (!isLoopback(req.socket.remoteAddress)) req.headers[REMOTE_PEER_HEADER] = '1'
  })
  proxy.on('proxyReqWs', (proxyReq, req) => {
    proxyReq.removeHeader(REMOTE_PEER_HEADER)
    if (!isLoopback(req.socket.remoteAddress)) proxyReq.setHeader(REMOTE_PEER_HEADER, '1')
  })
}
