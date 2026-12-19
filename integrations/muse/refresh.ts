// Optional isolated worker. stdout is a private pipe to the session updater.
import { readFileSync } from 'node:fs'
import { MuseControlPlane } from './src/main/muse-native/controlPlane'

async function refresh() {
  const {cookie} = JSON.parse(readFileSync(0, 'utf8'))
  let changes: string[] = []
  const client = new MuseControlPlane(async (url, init) => {
    if (url !== 'https://muse.ai/api/auth/check') throw Error()
    const headers = new Headers(init?.headers)
    headers.set('Cookie', cookie)
    const r = await fetch(url, {...init, headers, redirect: 'error', signal: AbortSignal.timeout(10000)})
    changes = r.headers.getSetCookie().filter(s => /^hatch_(sess|gw)=/.test(s))
    return r
  })
  const result = await client.authCheck()
  if (!result.ok) throw Error()
  process.stdout.write(JSON.stringify(changes))
}
refresh().catch(() => {process.exitCode = 1})
