// Recordings live in the app's private data folder until the Mac confirms them.
//   tb/<rid>.opus   raw Zepp OS recorder output
//   tb/<rid>.json   metadata (start/end time, timezone) written at start and at stop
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
export const recorderTarget = (rid) => 'data://' + audioPath(rid)

export function listPending() {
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

export function fileSize(rid) {
  try {
    const st = statSync({ path: audioPath(rid) })
    return st && st.size ? st.size : 0
  } catch (e) {
    return 0
  }
}

export function writeMeta(rid, meta) {
  try {
    writeFileSync({ path: metaPath(rid), data: JSON.stringify(meta), options: { encoding: 'utf8' } })
  } catch (e) {
    console.log('[tb] writeMeta failed', e)
  }
}

export function readMeta(rid) {
  try {
    const s = readFileSync({ path: metaPath(rid), options: { encoding: 'utf8' } })
    return s ? JSON.parse(s) : null
  } catch (e) {
    return null
  }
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

export function removeRecording(rid) {
  try { rmSync({ path: audioPath(rid) }) } catch (e) { console.log('[tb] rm audio failed', e) }
  try { rmSync({ path: metaPath(rid) }) } catch (e) { /* no sidecar */ }
}

export function freeBytes() {
  try { return getDiskInfo().free } catch (e) { return -1 }
}
