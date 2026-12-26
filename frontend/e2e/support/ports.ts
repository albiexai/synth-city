import net from 'node:net'

// Each run chooses its own free ports, so parallel runs on one host do not
// collide. E2E_PORT and E2E_ISOLATION_PORT override the choice.

/** A port that is free now on 127.0.0.1 (the kernel chooses it). */
export function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.unref()
    server.on('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const address = server.address()
      const port = typeof address === 'object' && address ? address.port : 0
      server.close(() => (port ? resolve(port) : reject(new Error('no free port'))))
    })
  })
}

function parsePort(name: string, value: string): number {
  const port = Number(value)
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error(`${name} is not a port: ${value}`)
  return port
}

/** The ports of the two instances and of the isolation probes: overrides, or free ports that differ. */
export async function resolvePorts(env: NodeJS.ProcessEnv): Promise<{ port: number; isolationPort: number; signedInPort: number }> {
  const taken: number[] = []
  const choose = async (name: string) => {
    let port = env[name] ? parsePort(name, env[name]) : await freePort()
    while (!env[name] && taken.includes(port)) port = await freePort()
    taken.push(port)
    return port
  }
  return {
    port: await choose('E2E_PORT'),
    isolationPort: await choose('E2E_ISOLATION_PORT'),
    signedInPort: await choose('E2E_SIGNED_IN_PORT'),
  }
}
