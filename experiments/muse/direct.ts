// Optional one-shot worker built against the pinned Muse client sources.
import { randomUUID } from 'node:crypto'
import { createInterface } from 'node:readline'
import { setTimeout as delay } from 'node:timers/promises'
import { MuseNativeGateway } from './src/main/muse-native/gateway'
import { MuseChatChannel, streamChat } from './src/main/muse-native/chat'
import { follow } from './telemetry'

let stage = 'connect'
async function run() {
  const input = createInterface({input: process.stdin, crlfDelay: Infinity})
  const lines = input[Symbol.asyncIterator]()
  const init = JSON.parse((await lines.next()).value)
  const { cookie, vm, expected } = init
  const production = process.argv[2] === '--worker'
  const start = performance.now()
  const elapsed = () => Math.round(performance.now() - start)
  const gw = new MuseNativeGateway({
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
  const channel = new MuseChatChannel(gw)
  let first = 0
  const status = production ? follow(channel, data => console.log(JSON.stringify(data))) : undefined
  try {
    // A sleeping VM may accept a wake before its gateway is ready.
    // No message has been submitted here. Never replay a chat turn.
    for (let attempt = 0; ; attempt++) {
      try {
        await gw.connect()
        break
      } catch (e: any) {
        if (attempt >= 2 || e?.code !== 'handshake_failed' ||
            ![502, 503, 504].includes(e?.status)) throw e
        if (!production) console.log('connection retry', e.status, elapsed())
        await delay(attempt === 0 ? 6000 : 10000)
      }
    }
    if (!production) console.log('connected', elapsed())
    stage = 'subscribe'
    await channel.ensure()
    let sessionId: string | undefined
    let prompt = init.prompt
    if (production) {
      stage = 'session'
      const list: any = await gw.request('sessions.list', {}, 8000)
      const primary = list.result.sessions.filter((s: any) =>
        s.is_primary && !s.is_thread && s.can_send_messages && !s.archived)
      if (primary.length !== 1 || !primary[0].session_id) throw Error()
      sessionId = primary[0].session_id
      console.log(JSON.stringify({ready: true}))
      const turn = await lines.next()
      if (turn.done) return
      prompt = JSON.parse(turn.value).prompt
      if (typeof prompt !== 'string' || !prompt.trim()) throw Error()
    }
    stage = 'message'
    if (sessionId) status?.start(sessionId)
    const result = await streamChat(gw, channel, {
      text: prompt, sessionId, nodeId: randomUUID(), canCancel: () => false,
      onAck: () => { if (!production) console.log('ack', elapsed()) }
    }, update => {
      if (!production && !first && update.text) console.log('first', first = elapsed())
    }, status ? { deadline: status.deadline } : { timeoutMs: 90000 })
    if (production) {
      if (!result.text.trim() || result.sessionId !== sessionId) throw Error()
      console.log(JSON.stringify({answer: result.text}))
      return
    }
    console.log('complete', elapsed(), 'exact', result.text.trim() === expected)
    if (result.text.trim() !== expected) process.exitCode = 2
  } finally {
    input.close()
    status?.stop()
    channel.stop()
    gw.close()
  }
}
run().catch(e => {
  if (process.argv[2] === '--worker') {
    console.log(JSON.stringify({error: stage, status: Number(e?.status) || 0}))
    process.exitCode = 1
    return
  }
  console.log('failed', /^[a-z_]{1,30}$/.test(e?.code) ? e.code : 'error',
    Number(e?.status) || 0, String(e?.message).match(/^(closed during handshake \(\d+|websocket rejected: HTTP \d+|websocket open timeout|websocket closed before opening|could not open Muse websocket|websocket error|handshake timeout)/)?.[0] ?? 'other')
  process.exitCode = 1
})
