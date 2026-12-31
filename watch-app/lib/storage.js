// Recordings live in the app's private data folder until the Mac confirms them.
//   tb/<rid>.opus       raw Zepp OS recorder output
//   tb/<rid>.json       metadata written at start (start time, timezone); never rewritten,
//                       so being killed while stopping cannot damage it
//   tb/<rid>.end.json   end time, written at stop (missing after a crash, which is fine)
//   tb/<rid>.up.json    how many chunks the Mac already has, so an interrupted sync resumes
//   tb/<rid>.closed.json  size when the recorder said it was finished (its STOP event)
//   tb/<rid>.seen.json  without that: the size last seen, and since when it has not changed
// rid = 'tb-<UTC ms at start>' so names sort chronologically and are unique.
import {
  mkdirSync, readdirSync, rmSync, statSync, writeFileSync, readFileSync,
  openSync, readSync, closeSync, O_RDONLY,
} from '@zos/fs'
import { getDiskInfo } from '@zos/device'

export const DIR = 'tb'

export function ensureDir() {
  try { mkdirSync({ path: DIR }) } catch (e) { /* exists */ }
}

export const audioPath = (rid) => DIR + '/' + rid + '.opus'
export const metaPath = (rid) => DIR + '/' + rid + '.json'
const endPath = (rid) => DIR + '/' + rid + '.end.json'
const closedPath = (rid) => DIR + '/' + rid + '.closed.json'
const seenPath = (rid) => DIR + '/' + rid + '.seen.json'
const progressPath = (rid) => DIR + '/' + rid + '.up.json'
export const recorderTarget = (rid) => 'data://' + audioPath(rid)

// Every recording on the watch, oldest first, including empty and unreadable ones.
export function listAll() {
  let names = []
  try { names = readdirSync({ path: DIR }) || [] } catch (e) { return [] }
  const rids = []
  for (let i = 0; i < names.length; i++) {
    const n = names[i]
    if (typeof n === 'string' && n.length > 5 && n.slice(-5) === '.opus') rids.push(n.slice(0, -5))
  }
  rids.sort()
  return rids
}

// Recordings that can still be synced: everything except files known to hold no audio.
export function listPending() {
  return listAll().filter((rid) => fileSize(rid) !== 0)
}

// Bytes on disk, or -1 when the size is unknown (missing file or failed read).
// Unknown is never reported as 0: "empty" and "could not look" must not be mixed up.
export function fileSize(rid) {
  try {
    const st = statSync({ path: audioPath(rid) })
    return st && typeof st.size === 'number' && st.size >= 0 ? st.size : -1
  } catch (e) {
    return -1
  }
}

function writeJson(path, value) {
  try {
    writeFileSync({ path, data: JSON.stringify(value), options: { encoding: 'utf8' } })
  } catch (e) {
    console.log('[tb] write failed', path, e)
  }
}

function readJson(path) {
  try {
    const s = readFileSync({ path, options: { encoding: 'utf8' } })
    const v = s ? JSON.parse(s) : null
    return v && typeof v === 'object' && !Array.isArray(v) ? v : null
  } catch (e) {
    return null
  }
}

export const writeMeta = (rid, meta) => writeJson(metaPath(rid), meta)
export const writeEnd = (rid, end) => writeJson(endPath(rid), end)

// Start metadata merged with the end time; null when the start metadata is missing or damaged.
export function readMeta(rid) {
  const meta = readJson(metaPath(rid))
  return meta ? Object.assign(meta, readJson(endPath(rid)) || {}) : null
}

export const readEnd = (rid) => readJson(endPath(rid))
export const readProgress = (rid) => readJson(progressPath(rid))
export const writeProgress = (rid, p) => writeJson(progressPath(rid), p)
export const clearProgress = (rid) => remove(progressPath(rid))

// --- Is the file finished? Only then may it be sent and deleted. ---
// Normally the recorder's STOP event says so. After a crash, or if this watch never sends the
// event, a file counts as finished once its size has not changed for QUIET_MS.
export const QUIET_MS = 2 * 60 * 1000

const memory = {} // used too, in case storage is too full to write the small files

function remember(path, value) {
  memory[path] = value
  writeJson(path, value)
}
const recall = (path) => memory[path] || readJson(path)

// Call only when the recorder has reported STOP.
export function markClosed(rid) {
  const size = fileSize(rid)
  if (size > 0) remember(closedPath(rid), { size })
}

// Milliseconds until this recording may be synced; 0 = now. Looking also starts the wait.
export function waitLeft(rid) {
  const size = fileSize(rid)
  if (size === 0) return 0 // empty: nothing to wait for, and never sent
  if (size < 0) return QUIET_MS // unknown is never ready
  const closed = recall(closedPath(rid))
  if (closed && closed.size === size) return 0
  const now = Date.now()
  const seen = recall(seenPath(rid))
  if (!seen || seen.size !== size || !(seen.at <= now)) {
    remember(seenPath(rid), { size, at: now })
    return QUIET_MS
  }
  return Math.max(0, QUIET_MS - (now - seen.at))
}

export function openForRead(rid) {
  return openSync({ path: audioPath(rid), flag: O_RDONLY })
}

export function readAt(fd, position, length) {
  const buf = new ArrayBuffer(length)
  const n = readSync({ fd, buffer: buf, options: { offset: 0, length, position } })
  if (n !== length) throw new Error('SHORT_READ ' + n + '/' + length)
  return buf
}

export function close(fd) {
  try { closeSync({ fd }) } catch (e) { /* ignore */ }
}

function remove(path) {
  delete memory[path]
  try { rmSync({ path }) } catch (e) { /* not there */ }
}

export function removeRecording(rid) {
  remove(audioPath(rid)) // first: audio without metadata still syncs, the reverse is just litter
  removeSidecars(rid)
}

export function removeSidecars(rid) {
  remove(metaPath(rid))
  remove(endPath(rid))
  remove(closedPath(rid))
  remove(seenPath(rid))
  remove(progressPath(rid))
}

export function freeBytes() {
  try {
    const free = getDiskInfo().free
    return typeof free === 'number' ? free : -1
  } catch (e) {
    return -1
  }
}
