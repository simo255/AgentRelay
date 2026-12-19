import { extractRawApprovalItems } from './src/shared/museApprovals'
import { museEventSessionId, parseAgentStatus } from './src/main/muse-native/chat'

const APPROVAL = 'needs_approval'
const QUIET_MS = 125_000
const APPROVAL_MS = 900_000
const NO_CREDITS_MS = 10_000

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
      pending = extractRawApprovalItems(p).some((a: any) => a.scope?.thread_id === sessionId)
      if (pending && !was) report(APPROVAL, '')
      else if (was && !pending) arm(QUIET_MS)
    } else if (museEventSessionId(p) === sessionId) {
      const {code, text, busy} = parseAgentStatus(p)
      if (busy || code === 'out_of_credits') report(code, code === APPROVAL ? '' : text ?? '')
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
