// Upload pending recordings oldest-first. A recording is deleted from the watch only after
// the Mac answers /v1/commit with ok, the same rid and the same byte count.
import { setTimeout } from '@zos/timer'
import {
  listPending, fileSize, readMeta, openForRead, readAt, close, removeRecording,
} from './storage'
import { crc32Update } from './crc32'
import { relay, ping, describeError } from './relay'

const CHUNK = 12 * 1024
const RETRIES = 3

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function call(request, path, fields, payload, method) {
  let last = null
  for (let attempt = 1; attempt <= RETRIES; attempt++) {
    try {
      const res = await relay(request, path, fields, payload, method)
      if (res && res.ok) return res.body || {}
      last = new Error(serverError(res))
      // A definite answer from the Mac (4xx) will not change on retry.
      if (res && res.status >= 400 && res.status < 500) throw last
    } catch (e) {
      last = e
      if (e && e.message && e.message.indexOf('Mac:') === 0) throw e
    }
    if (attempt < RETRIES) await sleep(1500 * attempt)
  }
  throw last
}

function serverError(res) {
  if (!res) return 'No reply from phone'
  if (res.error === 'NETWORK') return 'Mac not reachable from phone'
  const b = res.body || {}
  if (res.status === 401) return 'Mac: wrong token'
  return 'Mac: ' + (b.error || ('HTTP ' + res.status))
}

async function uploadOne(request, rid, onProgress) {
  const size = fileSize(rid)
  const meta = readMeta(rid) || { utcMs: parseInt(rid.slice(3), 10) || null, source: 'bip6' }
  const total = Math.ceil(size / CHUNK)
  let crc = 0
  let skipped = false
  if (total > 0) {
    const fd = openForRead(rid)
    try {
      for (let idx = 0; idx < total; idx++) {
        const len = Math.min(CHUNK, size - idx * CHUNK)
        const buf = readAt(fd, idx * CHUNK, len)
        crc = crc32Update(crc, buf)
        const r = await call(request, '/v1/chunk', { rid, idx, total }, buf)
        if (r.already_committed) { skipped = true; break }
        onProgress(Math.floor(((idx + 1) * 100) / total))
      }
    } finally {
      close(fd)
    }
  }
  const res = await call(request, '/v1/commit', {
    rid, total, size, crc32: skipped ? null : crc, meta,
  })
  if (res.ok && res.rid === rid && res.bytes === size) {
    removeRecording(rid)
    return true
  }
  throw new Error('Mac: commit not confirmed')
}

// onStatus(text) updates the screen. Resolves to {sent, left, error}.
export async function syncAll(request, onStatus) {
  const rids = listPending()
  if (!rids.length) return { sent: 0, left: 0, error: null }
  try {
    onStatus('Contacting phone…')
    await ping(request)
    onStatus('Contacting Mac…')
    await call(request, '/health', {}, null, 'GET')
  } catch (e) {
    return { sent: 0, left: rids.length, error: describeError(e) }
  }
  let sent = 0
  for (let i = 0; i < rids.length; i++) {
    const label = 'Sending ' + (i + 1) + '/' + rids.length
    onStatus(label)
    try {
      await uploadOne(request, rids[i], (pct) => onStatus(label + '  ' + pct + '%'))
      sent++
    } catch (e) {
      console.log('[tb] upload failed', rids[i], e && e.message)
      return { sent, left: rids.length - sent, error: describeError(e) }
    }
  }
  return { sent, left: 0, error: null }
}
