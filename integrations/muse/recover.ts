import { historyAssistantsAfterTurn, parseHistoryTranscript, type MuseMediaPart } from './src/main/muse-native/chat'

export interface Recovered { text: string; media: MuseMediaPart[] }

/**
 * Read the finished reply of one turn from chat.history.
 * Never sends a message. Returns nothing when this turn has no completed answer yet.
 */
export async function recoverTurn(
  gw: { request: (method: string, params: unknown, timeoutMs?: number) => Promise<unknown> },
  sessionId: string,
  startedAt: number,
): Promise<Recovered | undefined> {
  if (!sessionId || !Number.isFinite(startedAt) || startedAt <= 0) return
  const hist = await gw.request('chat.history', { session_id: sessionId, limit: 50 }, 8000)
  const users = parseHistoryTranscript(hist).filter(
    (row) => row.role === 'user' && row.createdAt >= startedAt - 5000,
  )
  const last = users.at(-1)
  if (!last) return
  const ackUserMessageId = last.id.replace(/^muse_user_/, '')
  const rows = historyAssistantsAfterTurn(hist, { ackUserMessageId, turnStartedAtMs: startedAt })
  if (!rows.length || rows.some((row) => !row.completed)) return
  return {
    text: rows.map((row) => row.text).filter(Boolean).join('\n\n').trim(),
    media: rows.flatMap((row) => row.media ?? [])
  }
}
