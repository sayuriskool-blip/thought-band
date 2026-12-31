// Upload pending recordings oldest-first. A recording is deleted from the watch only after
// the Mac answers /v1/commit with ok, the same rid and the same byte count, and only if the
// file still has exactly that many bytes.
import { setTimeout } from '@zos/timer'
import {
  listAll, fileSize, readMeta, readEnd, openForRead, readAt, close, removeRecording,
  readProgress, writeProgress, clearProgress, waitLeft,
} from './storage'
import { crc32Update } from './crc32'
import { relay, ping, describeError, EXPECTED_SIDE } from './relay'
import * as clock from './clock'

const CHUNK = 12 * 1024
const RETRIES = 3
const SAVE_PROGRESS_EVERY = 8 // chunks, about 100 KB

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

// scope 'file': only this recording has a problem, carry on with the next one.
// scope 'link': phone, network or token problem, every other recording would fail too.
function failure(message, scope, reason) {
  const e = new Error(message)
  e.scope = scope
  e.reason = reason
  return e
}

async function withRetries(fn) {
  let last = null
  for (let attempt = 1; attempt <= RETRIES; attempt++) {
    try {
      return await fn()
    } catch (e) {
      last = e
      if (e && e.final) throw e
    }
    if (attempt < RETRIES) await sleep(1500 * attempt)
  }
  throw last
}

function call(request, path, fields, payload, method) {
  return withRetries(async () => {
    const res = await relay(request, path, fields, payload, method)
    if (res && res.ok) return res.body || {}
    const e = replyError(res)
    // A definite answer from the Mac (4xx) will not change on retry.
    e.final = !!res && res.status >= 400 && res.status < 500
    throw e
  })
}

function replyError(res) {
  if (!res) return failure('No reply from phone', 'link')
  const status = res.status || 0
  const reason = (res.body && res.body.error) || res.error || 'HTTP ' + status
  if (res.error === 'NETWORK') return failure('Mac not reachable from phone', 'link', reason)
  if (status === 401 || status === 403) return failure('Mac: wrong token', 'link', reason)
  return failure('Mac: ' + reason, status ? 'file' : 'link', reason)
}

// Damaged or missing metadata: the start time is in the file name; the timezone is a guess
// (the watch's current one) and marked as such.
function fallbackMeta(rid) {
  const meta = { rid, source: 'bip6', metaLost: true }
  const utcMs = parseInt(rid.slice(3), 10)
  if (utcMs) meta.utcMs = utcMs
  const tz = clock.now().tzMin
  if (tz !== null) { meta.tzMin = tz; meta.tzAssumed = true }
  return Object.assign(meta, readEnd(rid) || {})
}

function resumePoint(rid, size, total) {
  const p = readProgress(rid)
  return p && p.size === size && p.chunk === CHUNK && p.next > 0 && p.next <= total ? p.next : 0
}

const unreadable = () => failure('Cannot read recording', 'file', 'READ_FAILED')

// Reads the whole file once (for the checksum) and sends the chunks from `from` on.
async function sendChunks(request, rid, size, total, from, onProgress) {
  let crc = 0
  let onMac = false // the Mac says it has this recording: only the checksum is still needed
  let fd
  try { fd = openForRead(rid) } catch (e) { throw unreadable() }
  try {
    for (let idx = 0; idx < total; idx++) {
      let buf
      try {
        buf = readAt(fd, idx * CHUNK, Math.min(CHUNK, size - idx * CHUNK))
      } catch (e) {
        throw unreadable()
      }
      crc = crc32Update(crc, buf)
      if (idx < from || onMac) {
        if (idx % 32 === 31) await sleep(1) // let the screen and buttons breathe
        continue
      }
      const r = await call(request, '/v1/chunk', { rid, idx, total }, buf)
      if (r.already_committed) {
        onMac = true
      } else if ((idx + 1) % SAVE_PROGRESS_EVERY === 0) {
        writeProgress(rid, { size, chunk: CHUNK, next: idx + 1 })
      }
      onProgress(Math.floor(((idx + 1) * 100) / total))
    }
  } finally {
    close(fd)
  }
  return crc
}

// The Mac's staged chunks do not add up to this file (cleaned up, or left over from an
// earlier, shorter version of it). Sending everything again fixes these.
const RESEND = ['MISSING_CHUNKS', 'SIZE_MISMATCH', 'CRC_MISMATCH', 'RID_CONFLICT']

async function uploadOne(request, rid, size, onProgress) {
  const total = Math.ceil(size / CHUNK)
  const meta = readMeta(rid) || fallbackMeta(rid)
  let from = resumePoint(rid, size, total)
  for (let pass = 1; ; pass++) {
    const crc = await sendChunks(request, rid, size, total, from, onProgress)
    if (fileSize(rid) !== size) {
      clearProgress(rid)
      throw failure('Still being saved, sync again', 'file', 'CHANGED')
    }
    let res
    try {
      res = await call(request, '/v1/commit', { rid, total, size, crc32: crc, meta })
    } catch (e) {
      if (RESEND.indexOf(e.reason) < 0) throw e
      clearProgress(rid)
      if (pass === 1) {
        from = 0
        continue
      }
      throw e
    }
    if (!(res.ok && res.rid === rid && res.bytes === size)) {
      throw failure('Mac: commit not confirmed', 'file', 'NOT_CONFIRMED')
    }
    if (fileSize(rid) !== size) throw failure('Still being saved, sync again', 'file', 'CHANGED')
    removeRecording(rid)
    return
  }
}

// onStatus(text) updates the screen. Resolves to:
//   sent      confirmed by the Mac and removed from the watch
//   left      still on the watch (not counting empty ones)
//   error     why the sync stopped early (connection trouble), or null
//   rejected  recordings kept because of a problem of their own; `reason` is the first one
//   empty     files without any audio: never sent, never deleted
//   waiting   not sent because the watch may still be writing them; waitMs is how long yet
//   oldPhonePart  the Zepp app is running an older relay than this build expects
export async function syncAll(request, onStatus) {
  const rids = []
  const out = { sent: 0, left: 0, error: null, rejected: 0, reason: null, empty: 0,
    waiting: 0, waitMs: 0, oldPhonePart: false }
  listAll().forEach((rid) => {
    const size = fileSize(rid)
    if (size === 0) { out.empty++; return }
    out.left++
    // Size unknown right now: decided when its turn comes, so it is reported if still unreadable.
    if (size < 0) { rids.push(rid); return }
    const wait = waitLeft(rid)
    if (wait > 0) {
      out.waiting++
      out.waitMs = Math.max(out.waitMs, wait)
    } else {
      rids.push(rid)
    }
  })
  if (!rids.length) return out
  try {
    onStatus('Contacting phone…')
    const pong = await withRetries(() => ping(request))
    out.oldPhonePart = !(pong && pong.side >= EXPECTED_SIDE)
    onStatus('Contacting Mac…')
    await call(request, '/health', {}, null, 'GET')
  } catch (e) {
    out.error = describeError(e)
    return out
  }
  for (let i = 0; i < rids.length; i++) {
    const label = 'Sending ' + (i + 1) + '/' + rids.length
    onStatus(label)
    try {
      const size = fileSize(rids[i])
      if (size <= 0) throw unreadable()
      // Ask again: it may have grown, or been unreadable, since the check above.
      if (waitLeft(rids[i]) > 0) throw failure('Still being saved, sync again', 'file', 'CHANGED')
      await uploadOne(request, rids[i], size, (pct) => onStatus(label + '  ' + pct + '%'))
      out.sent++
      out.left--
    } catch (e) {
      console.log('[tb] upload failed', rids[i], e && e.message)
      if (e && e.scope === 'file') {
        out.rejected++
        if (!out.reason) out.reason = describeError(e)
        continue
      }
      out.error = describeError(e)
      return out
    }
  }
  return out
}
