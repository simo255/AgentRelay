import { fetchSubscription } from './src/main/muse-native/quota'
import { extractRawApprovalItems } from './src/shared/museApprovals'
import { museEventSessionId, parseAgentStatus } from './src/main/muse-native/chat'

// Only emit fixed activity codes. Do not forward raw events, tool inputs or partial replies.
export async function quota(cookie: string) {
  const signal = AbortSignal.timeout(4000)
  const snapshot = await fetchSubscription(async (url, init) => {
    if (!['https://muse.ai/', 'https://muse.ai/settings'].includes(url) ||
        init?.method !== 'POST') throw Error()
    const headers = new Headers(init.headers)
    headers.set('Cookie', cookie)
    headers.set('Sec-Fetch-Site', 'same-origin')
    headers.set('Sec-Fetch-Dest', 'empty')
    const r = await fetch(url, {...init, headers, signal, redirect: 'error'})
    if (!r.ok && r.status !== 404) throw Error()
    return r
  }, {rediscover: false, signal})
  const usage = snapshot.subscription?.usage
  if (!snapshot.success || !usage || usage.state === 'UNKNOWN' && !usage.quotaStatus) return
  return {percent: usage.percentUsed, reset: usage.resetsAt, plan: snapshot.subscription?.tier.name}
}

export function follow(channel: any, gateway: any, sessionId: string, emit: (data: object) => void) {
  let active = true
  let checking = false
  let alerted = false
  let last = ''
  const progress = (phase: string) => {
    if (!active || last === phase) return
    last = phase
    emit({progress: phase})
  }
  const receive = async (event: any) => {
    if (!active || event.name !== 'agent.status') return
    const p = event.payload
    const scope = museEventSessionId(p)
    if (scope && scope !== sessionId) return
    const {code, busy} = parseAgentStatus(p)
    if (code === 'needs_approval') {
      if (checking || alerted) return
      checking = true
      try {
        const raw = await gateway.request('egress.approvals', {}, 3000)
        const pending = extractRawApprovalItems(raw).some(item => {
          const id = museEventSessionId(item)
          return (item.approval_id || item.id) && (id ? id === sessionId : scope === sessionId)
        })
        if (active && pending) {
          alerted = true
          progress('approval')
        }
      } catch { /* A status lookup cannot interrupt the chat. */ }
      finally { checking = false }
    } else if (busy || code === 'out_of_credits') {
      progress(code)
    }
  }
  channel.on('event', receive)
  return {progress, stop() { active = false; channel.off('event', receive) }}
}
