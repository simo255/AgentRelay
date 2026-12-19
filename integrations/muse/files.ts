import { canonicalMediaPath } from './src/shared/mediaIdentity'
import { resolveMuseArtifactFile, sanitizeDownloadFilename } from './src/main/muse-native/artifacts'
import type { MuseNativeGateway } from './src/main/muse-native/gateway'
import type { MuseMediaPart } from './src/main/muse-native/chat'

const MAX_FILES = 8
const MAX_FILE_BYTES = 20 * 1024 * 1024
const MAX_TOTAL_BYTES = 40 * 1024 * 1024
const BUDGET_MS = 90_000
// A multiple of 4, so each piece is valid base64. The relay reads lines of up to 1 MiB.
const CHUNK = 512 * 1024

/** Public web pictures stay links. Files inside Muse need its private connection. */
function webLink(path: string): string {
  if (!/^https:\/\//i.test(path)) return ''
  return /^https:\/\/(?:[^/]*\.)?muse\.ai\//i.test(path) ? '' : path
}

/** Plain download without the Muse login, cut off at the size limit. */
async function limitedFetch(url: string, limit: number): Promise<Response> {
  const r = await fetch(url, { redirect: 'error', signal: AbortSignal.timeout(30_000) })
  const chunks: Uint8Array[] = []
  let size = 0
  for await (const chunk of (r.body ?? []) as AsyncIterable<Uint8Array>) {
    size += chunk.length
    if (size > limit) throw Error('too large')
    chunks.push(chunk)
  }
  return new Response(Buffer.concat(chunks), { status: r.status, headers: r.headers })
}

async function read(gw: MuseNativeGateway, part: MuseMediaPart, sessionId: string, limit: number) {
  const inline = /^data:([^;,]*);base64,(.*)$/is.exec(part.path)
  if (inline) return { mimeType: inline[1]!, dataBase64: inline[2]!.replace(/\s+/g, '') }
  const artifact = /^muse-artifact:\/\//i.test(part.path)
  return resolveMuseArtifactFile(
    { ...(artifact ? parseArtifact(part.path) : { path: part.path }), name: part.name, mimeType: part.mimeType, sessionId },
    {
      download: true,
      request: (method, params) => gw.request(method, params, 15_000),
      requestBinary: (method, params) => gw.requestBinary(method, params, 60_000, limit),
      httpFetch: (url) => limitedFetch(url, limit)
    }
  )
}

function parseArtifact(uri: string): { artifactId?: string } {
  const id = uri.slice('muse-artifact://'.length)
  return id.startsWith('by-name/') ? {} : { artifactId: decodeURIComponent(id) }
}

/** Point links to files inside Muse at their position in the list. The relay adds the address. */
export function markFiles(text: string, parts: MuseMediaPart[]): string {
  const paths = parts.map((part) => canonicalMediaPath(part.path))
  return text.replace(/(!?\[[^\]]*\])\(([^)\s]+)\)/g, (all, label, target) => {
    const index = paths.indexOf(canonicalMediaPath(target))
    return index < 0 || webLink(target) ? all : `${label}(muse-file:${index})`
  })
}

/**
 * Print the answer first, then its files. A failed or slow download never loses the answer.
 * Returns false when there is nothing to send.
 */
export async function sendAnswer(
  gw: MuseNativeGateway, sessionId: string, text: string, media: MuseMediaPart[],
  emit: (data: object) => void = (data) => console.log(JSON.stringify(data))
): Promise<boolean> {
  const parts = media.filter((part) => part.path).slice(0, MAX_FILES)
  if (!text.trim() && !parts.length) return false
  emit({ answer: markFiles(text, parts), files: parts.length })
  const stop = Date.now() + BUDGET_MS
  let left = MAX_TOTAL_BYTES
  for (const [file, part] of parts.entries()) {
    const image = part.kind === 'image'
    const name = sanitizeDownloadFilename(part.name, part.path, part.mimeType)
    const url = webLink(part.path)
    if (url) {
      emit({ file, name, image, url })
      continue
    }
    try {
      const limit = Math.min(left, MAX_FILE_BYTES)
      const wait = stop - Date.now()
      if (limit <= 0 || wait <= 0) throw Error('limit')
      const found = await Promise.race([
        read(gw, part, sessionId, limit),
        new Promise<never>((_, reject) => setTimeout(() => reject(Error('timeout')), wait).unref())
      ])
      const size = Buffer.byteLength(found.dataBase64, 'base64')
      if (!size || size > limit) throw Error('size')
      left -= size
      emit({ file, name: sanitizeDownloadFilename(part.name, part.path, found.mimeType), image, size })
      for (let at = 0; at < found.dataBase64.length; at += CHUNK) {
        emit({ data: found.dataBase64.slice(at, at + CHUNK) })
      }
    } catch {
      emit({ file, name, image, error: true })
    }
  }
  return true
}
