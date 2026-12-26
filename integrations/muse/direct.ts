// Optional one-shot worker built against the pinned Muse client sources.
import { randomUUID } from 'node:crypto'
import { createInterface } from 'node:readline'
import { setTimeout as delay } from 'node:timers/promises'
import { MuseNativeGateway } from './src/main/muse-native/gateway'
import { MUSE_STREAM_STOPPED, MuseChatChannel, streamChat, type MuseChatItem, type MuseMediaPart } from './src/main/muse-native/chat'
import { sendAnswer } from './files'
import { recoverTurn } from './recover'
import { follow } from './telemetry'

function connect(cookie: string, vm: string, production: boolean, elapsed: () => number) {
  return new MuseNativeGateway({
    keepAlive: false,
    fetch: async (url, init) => {
      const u = new URL(url)
      if (u.origin !== 'https://muse.ai' || !u.pathname.startsWith('/api/hatch/')) throw Error()
      const headers = new Headers(init?.headers)
      headers.set('cookie', cookie)
      let body = init?.body
      if (u.pathname === '/api/hatch/vm/wake' && typeof body === 'string') {
        const request = JSON.parse(body)
        request.vm_id ??= vm
        body = JSON.stringify(request)
      }
      const r = await fetch(u, { ...init, body, headers, redirect: 'error' })
      if (!production) console.log('http', u.pathname, r.status, elapsed())
      if (r.ok && u.pathname.endsWith('/lease-vm')) {
        const lease = await r.clone().json()
        if (vm !== lease.vmName && vm !== lease.vmId) throw Error()
      }
      return r
    }
  })
}

// Short at first: a sleeping VM is often ready well before the last attempt.
const RETRY_DELAYS_MS = [1500, 1500, 2000, 3000, 4000, 4000]

async function readyGateway(gw: MuseNativeGateway, production: boolean, elapsed: () => number) {
  // A sleeping VM may accept a wake before its gateway is ready.
  // No message has been submitted here. Never replay a chat turn.
  for (let attempt = 0; ; attempt++) {
    try {
      await gw.connect()
      return
    } catch (e: any) {
      if (attempt >= RETRY_DELAYS_MS.length || e?.code !== 'handshake_failed' ||
          ![502, 503, 504].includes(e?.status)) throw e
      if (!production) console.log('connection retry', e.status, elapsed())
      await delay(RETRY_DELAYS_MS[attempt])
    }
  }
}

async function primarySession(gw: MuseNativeGateway): Promise<string> {
  const list: any = await gw.request('sessions.list', {}, 8000)
  const primary = list.result.sessions.filter((s: any) =>
    s.is_primary && !s.is_thread && s.can_send_messages && !s.archived)
  if (primary.length !== 1 || !primary[0].session_id) throw Error()
  return primary[0].session_id
}

async function recover() {
  const input = createInterface({input: process.stdin, crlfDelay: Infinity})
  const lines = input[Symbol.asyncIterator]()
  const creds = JSON.parse((await lines.next()).value)
  const turn = JSON.parse((await lines.next()).value)
  input.close()
  const { cookie, vm } = creds
  const { sessionId, startedAt } = turn
  const gw = connect(cookie, vm, true, () => 0)
  try {
    await readyGateway(gw, true, () => 0)
    const session = typeof sessionId === 'string' && sessionId ? sessionId : await primarySession(gw)
    for (let attempt = 0; attempt < 3; attempt++) {
      const found = await recoverTurn(gw, session, Number(startedAt) || 0)
      if (found && await sendAnswer(gw, session, found.text, found.media)) return
      if (attempt < 2) await delay(2000)
    }
    console.log(JSON.stringify({error: 'recover'}))
    process.exitCode = 1
  } finally {
    gw.close()
  }
}

let stage = 'connect'
async function run() {
  const input = createInterface({input: process.stdin, crlfDelay: Infinity})
  const lines = input[Symbol.asyncIterator]()
  const init = JSON.parse((await lines.next()).value)
  const { cookie, vm, expected } = init
  const production = process.argv[2] === '--worker'
  const start = performance.now()
  const elapsed = () => Math.round(performance.now() - start)
  const gw = connect(cookie, vm, production, elapsed)
  const channel = new MuseChatChannel(gw)
  const stop = new AbortController()
  const halt = () => { if (!stop.signal.aborted) stop.abort(MUSE_STREAM_STOPPED) }
  process.on('SIGTERM', halt)
  process.on('SIGINT', halt)
  let first = 0
  const status = production ? follow(channel, data => console.log(JSON.stringify(data))) : undefined
  let sessionId: string | undefined
  let startedAt = 0
  try {
    await readyGateway(gw, production, elapsed)
    if (!production) console.log('connected', elapsed())
    stage = 'subscribe'
    await channel.ensure()
    let prompt = init.prompt
    let items: MuseChatItem[] | undefined
    if (production) {
      stage = 'session'
      sessionId = await primarySession(gw)
      console.log(JSON.stringify({ready: true, sessionId}))
      const turn = await lines.next()
      if (turn.done) return
      const parsed = JSON.parse(turn.value)
      prompt = parsed.prompt
      items = Array.isArray(parsed.items) && parsed.items.length ? parsed.items : undefined
      if (typeof prompt !== 'string' || !prompt.trim()) throw Error()
      void (async () => {
        for (;;) {
          const next = await lines.next()
          if (next.done) return
          try { if (JSON.parse(next.value).cancel) halt() } catch { /* Ignore a bad control line. */ }
        }
      })()
    }
    stage = 'message'
    if (sessionId) status?.start(sessionId)
    startedAt = Date.now()
    const deadline = status
      ? AbortSignal.any([status.deadline, stop.signal])
      : AbortSignal.any([AbortSignal.timeout(90000), stop.signal])
    const media = new Map<string, MuseMediaPart[]>()
    const sentByMsg = new Map<string, string>()
    let currentMsgId = ''
    let streamBlocked = false
    let emittedAny = false
    const result = await streamChat(gw, channel, {
      text: prompt, sessionId, nodeId: randomUUID(), items,
      onAck: () => { if (!production) console.log('ack', elapsed()) }
    }, update => {
      if (update.media) media.set(update.messageId, update.media)
      if (!production && !first && update.text) console.log('first', first = elapsed())
      if (production && !streamBlocked) {
        if (update.media?.length || (update.text && /(?:muse-artifact:\/\/|\]\(muse-|\]\(\/)/.test(update.text))) {
          streamBlocked = true
        } else if (update.text) {
          const prev = sentByMsg.get(update.messageId) ?? ''
          if (update.text.startsWith(prev) && update.text.length > prev.length) {
            let delta = update.text.slice(prev.length)
            if (currentMsgId && currentMsgId !== update.messageId && emittedAny) {
              delta = '\n\n' + delta
            }
            currentMsgId = update.messageId
            sentByMsg.set(update.messageId, update.text)
            emittedAny = true
            console.log(JSON.stringify({ delta }))
          }
        }
      }
    }, { deadline })
    if (production) {
      if (result.sessionId !== sessionId) throw Error()
      const files = result.assistantMessageIds.flatMap(id => media.get(id) ?? [])
      if (!await sendAnswer(gw, sessionId!, result.text, files)) throw Error()
      return
    }
    console.log('complete', elapsed(), 'exact', result.text.trim() === expected)
    if (result.text.trim() !== expected) process.exitCode = 2
  } catch (e) {
    if (production && sessionId && startedAt && !stop.signal.aborted) {
      stage = 'recover'
      const found = await recoverTurn(gw, sessionId, startedAt).catch(() => undefined)
      if (found && await sendAnswer(gw, sessionId, found.text, found.media)) return
    }
    throw e
  } finally {
    input.close()
    status?.stop()
    channel.stop()
    gw.close()
    process.off('SIGTERM', halt)
    process.off('SIGINT', halt)
  }
}

const mode = process.argv[2]
;(mode === '--recover' ? recover() : run()).catch(e => {
  if (mode === '--worker' || mode === '--recover') {
    console.log(JSON.stringify({error: stage, status: Number(e?.status) || 0}))
    process.exitCode = 1
    return
  }
  console.log('failed', /^[a-z_]{1,30}$/.test(e?.code) ? e.code : 'error',
    Number(e?.status) || 0, String(e?.message).match(/^(closed during handshake \(\d+|websocket rejected: HTTP \d+|websocket open timeout|websocket closed before opening|could not open Muse websocket|websocket error|handshake timeout)/)?.[0] ?? 'other')
  process.exitCode = 1
})
