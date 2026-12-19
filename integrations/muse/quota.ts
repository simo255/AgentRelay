// Optional isolated worker. stdout is a private pipe to AgentRelay.
import { readFileSync } from 'node:fs'
import { fetchSubscription } from './src/main/muse-native/quota'
import { MuseControlPlane } from './src/main/muse-native/controlPlane'

const ORIGIN = 'https://muse.ai'

async function quota() {
  const {cookie} = JSON.parse(readFileSync(0, 'utf8'))
  if (typeof cookie !== 'string' || !cookie) throw Error()
  const signal = AbortSignal.timeout(35000)
  const plane = new MuseControlPlane(async () => new Response('{}'))
  const snapshot = await fetchSubscription(async (url, init) => {
    const u = new URL(url)
    if (u.origin !== ORIGIN) throw Error()
    const headers = new Headers(init?.headers)
    headers.set('Cookie', cookie)
    headers.set('User-Agent', (plane as any).userAgent)
    headers.set('Sec-Ch-Ua', (plane as any).clientHints.secChUa)
    headers.set('Sec-Ch-Ua-Mobile', '?0')
    headers.set('Sec-Ch-Ua-Platform', (plane as any).clientHints.secChUaPlatform)
    headers.set('Sec-Fetch-Site', 'same-origin')
    headers.set('Sec-Fetch-Mode', 'cors')
    headers.set('Sec-Fetch-Dest', 'empty')
    headers.set('Accept-Language', 'en-US,en;q=0.9')
    const r = await fetch(u, {...init, headers, signal, redirect: 'error'})
    if (!r.ok && r.status !== 404 && r.status !== 409) throw Error()
    return r
  }, {rediscover: true, signal})
  const sub = snapshot.subscription
  const usage = sub?.usage
  if (!snapshot.success || !usage || usage.state === 'UNKNOWN' && !usage.quotaStatus) throw Error()
  process.stdout.write(JSON.stringify({
    percent: usage.percentUsed,
    reset: usage.resetsAt,
    plan: sub?.tier.name ?? null,
    status: usage.quotaStatus || usage.state,
    topup: sub?.topupBalance ?? null,
    topup_label: sub?.topupRowValueLabel ?? null,
  }))
}
quota().catch(() => {process.exitCode = 1})
