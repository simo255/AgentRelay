import { extractRawApprovalItems, mapMuseApproval } from './src/shared/museApprovals'
import { museEventSessionId, parseAgentStatus } from './src/main/muse-native/chat'

const APPROVAL = 'needs_approval'
const QUIET_MS = 125_000
const APPROVAL_MS = 900_000
const NO_CREDITS_MS = 10_000

function clean(text: string): string {
  return text.replace(/\s+/g, ' ').trim().slice(0, 160)
}

function approvalSession(row: Record<string, unknown>): string {
  const scope = row.scope && typeof row.scope === 'object' ? row.scope as Record<string, unknown> : {}
  for (const value of [scope.thread_id, scope.session_id, scope.session_scope_id,
    row.session_id, row.thread_id, row.session_scope_id]) {
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return museEventSessionId(row)
}

function approvalText(raw: unknown, sessionId: string): string {
  const items = extractRawApprovalItems(raw).filter((row) => {
    const id = approvalSession(row)
    return !id || id === sessionId
  })
  const mapped = items.map((row) => mapMuseApproval(row)).find((item) => item.title)
  if (!mapped) return ''
  const parts = [mapped.title]
  if (mapped.host && !mapped.title.includes(mapped.host)) parts.push(mapped.host)
  else if (mapped.detail) parts.push(mapped.detail)
  else if (mapped.reason && mapped.reason !== mapped.title) parts.push(mapped.reason)
  return clean(parts.join(' · '))
}

/**
 * Report each status of one conversation. Muse pushes them, so this adds no request.
 * Create it before subscribing: Muse sends its current state once, at that moment. An older
 * request for approval can block the conversation without any later event.
 */
export function follow(channel: any, emit: (data: object) => void) {
  const controller = new AbortController()
  const early = new Map<string, any>()
  let timer: ReturnType<typeof setTimeout>
  let sessionId = ''
  let last = ''
  let pending = false
  let detail = ''
  const arm = (ms: number) => {
    clearTimeout(timer)
    timer = setTimeout(() => controller.abort(Error('timeout')), ms)
  }
  const report = (code: string, text: string) => {
    arm(code === APPROVAL ? APPROVAL_MS : code === 'out_of_credits' ? NO_CREDITS_MS : QUIET_MS)
    const line = JSON.stringify({progress: code, text: text.slice(0, 200)})
    if (line === last) return
    last = line
    emit(JSON.parse(line))
  }
  const receive = (event: any) => {
    const p = event.payload
    const snapshot = event.name === 'approvals.snapshot'
    if (!snapshot && event.name !== 'agent.status') return
    if (!sessionId) {
      early.set(snapshot ? event.name : museEventSessionId(p), event)
    } else if (snapshot) {
      const was = pending
      const text = approvalText(p, sessionId)
      pending = extractRawApprovalItems(p).some((a: any) => {
        const id = approvalSession(a)
        return !id || id === sessionId
      })
      if (pending) {
        if (text) detail = text
        if (!was || text) report(APPROVAL, detail)
      } else if (was) {
        detail = ''
        arm(QUIET_MS)
      }
    } else if (museEventSessionId(p) === sessionId) {
      const {code, text, busy} = parseAgentStatus(p)
      if (code === APPROVAL) report(APPROVAL, detail)
      else if (busy || code === 'out_of_credits') report(code, code === APPROVAL ? '' : text ?? '')
    }
  }
  channel.on('event', receive)
  return {
    deadline: controller.signal,
    start(id: string) {
      sessionId = id
      arm(QUIET_MS)
      for (const key of [id, 'approvals.snapshot']) if (early.has(key)) receive(early.get(key))
      early.clear()
    },
    stop() { clearTimeout(timer); channel.off('event', receive) }
  }
}
