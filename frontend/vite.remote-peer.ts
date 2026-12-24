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

/**
 * For `bypass` of a proxy entry. A browser cannot set or remove the mark, and an unknown address gets it.
 *
 * Vite calls `bypass` for every HTTP and WebSocket request, before the proxy copies the headers. The proxy's own events
 * are not enough. When the browser sends an `Expect` header, `proxyReq` does not come, and `proxyReqWs` comes when the
 * headers can no longer change: trying it ends the Vite process.
 */
export const markRemotePeer: NonNullable<ProxyOptions['bypass']> = (req) => {
  delete req.headers[REMOTE_PEER_HEADER]
  if (!isLoopback(req.socket.remoteAddress)) req.headers[REMOTE_PEER_HEADER] = '1'
}
