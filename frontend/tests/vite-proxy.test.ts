import { once } from 'node:events'
import { createServer as createHttpServer, request, type IncomingHttpHeaders, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import { networkInterfaces } from 'node:os'
import { afterAll, beforeAll, describe, expect, it } from 'vitest'
import { createServer, type ProxyOptions, type ViteDevServer } from 'vite'
import config from '../vite.config'
import { isLoopback, REMOTE_PEER_HEADER } from '../vite.remote-peer'

describe('isLoopback', () => {
  it.each(['127.0.0.1', '127.8.9.10', '::1', '::ffff:127.0.0.1', '::FFFF:127.0.0.1'])('%s is this computer', (address) => {
    expect(isLoopback(address)).toBe(true)
  })

  it.each([
    '192.0.2.7', '10.0.0.1', '0.0.0.0', '128.0.0.1', '::', '2001:db8::1', 'fe80::1%eth0', '::ffff:192.0.2.7',
    '127.0.0.1.example', '127.evil', 'localhost', '', undefined,
  ])('%s is not', (address) => {
    expect(isLoopback(address)).toBe(false)
  })
})

// The computer's own network address stands in for another computer: Vite sees it as the browser's address.
const ownAddress = Object.values(networkInterfaces()).flat().find((entry) => entry?.family === 'IPv4' && !entry.internal)?.address

describe('the product\'s proxy in front of a stand-in controller', () => {
  const arrived: IncomingHttpHeaders[] = []
  const vites: ViteDevServer[] = []
  let controller: Server

  async function startVite(host: string): Promise<ViteDevServer> {
    const api = config.server!.proxy!['/api'] as ProxyOptions
    const target = `http://127.0.0.1:${(controller.address() as AddressInfo).port}`
    const vite = await createServer({
      ...config,
      configFile: false,
      logLevel: 'silent',
      optimizeDeps: { noDiscovery: true },
      server: { ...config.server, host, port: 0, watch: null, proxy: { '/api': { ...api, target } } },
    })
    vites.push(vite)
    return vite.listen()
  }

  /** Sends one request through Vite and returns the headers that the controller got. */
  async function throughVite(vite: ViteDevServer, kind: 'http' | 'websocket', added: Record<string, string>) {
    const { address, port } = vite.httpServer!.address() as AddressInfo
    const upgrade = { Connection: 'Upgrade', Upgrade: 'websocket', 'Sec-WebSocket-Version': '13', 'Sec-WebSocket-Key': 'c3ludGhldGljLWtleS0xMg==' }
    arrived.length = 0
    const sent = request({
      host: address, port, path: '/api/v1/anything', agent: false,
      headers: { Host: `localhost:${port}`, Origin: `http://localhost:${port}`, ...(kind === 'websocket' ? upgrade : {}), ...added },
    })
    sent.end()
    const [answer] = await Promise.race([once(sent, 'response'), once(sent, 'upgrade')])
    answer.destroy()
    expect(arrived).toHaveLength(1)
    expect(arrived[0].host).toBe(`localhost:${port}`)
    return arrived[0]
  }

  beforeAll(async () => {
    controller = createHttpServer((incoming, answer) => {
      arrived.push(incoming.headers)
      answer.end('{}')
    })
    controller.on('upgrade', (incoming, socket) => {
      arrived.push(incoming.headers)
      socket.end('HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n')
    })
    controller.listen(0, '127.0.0.1')
    await once(controller, 'listening')
    await startVite('127.0.0.1')
    if (ownAddress) await startVite(ownAddress)
  }, 30_000)

  afterAll(async () => {
    await Promise.all(vites.map((vite) => vite.close()))
    controller.close()
  })

  const requests = [
    ['HTTP', 'http', {}],
    ['a WebSocket', 'websocket', {}],
    // With this header, the proxy's own events come too late to change a request, or not at all.
    ['HTTP with Expect', 'http', { Expect: '100-continue' }],
    ['a WebSocket with Expect', 'websocket', { Expect: '100-continue' }],
  ] as const

  it.each(requests)('%s from this computer has no mark, also when the browser sends one', async (_name, kind, added) => {
    expect(await throughVite(vites[0], kind, added)).not.toHaveProperty(REMOTE_PEER_HEADER)
    expect(await throughVite(vites[0], kind, { ...added, 'X-Synth-City-Remote-Peer': 'x' })).not.toHaveProperty(REMOTE_PEER_HEADER)
  })

  it.skipIf(!ownAddress).each(requests)('%s from another address has our mark, whatever the browser sends', async (_name, kind, added) => {
    expect(await throughVite(vites[1], kind, added)).toHaveProperty(REMOTE_PEER_HEADER, '1')
    expect(await throughVite(vites[1], kind, { ...added, 'X-Synth-City-Remote-Peer': '' })).toHaveProperty(REMOTE_PEER_HEADER, '1')
  })
})
