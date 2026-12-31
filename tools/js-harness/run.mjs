// Runs the real watch-side sync code and the real phone relay against a running Mac server.
// Env: HARNESS_DATA (watch /data folder), HARNESS_URL, HARNESS_TOKEN, HARNESS_READ, HARNESS_SAMPLES (dir of .opus)
import fs from 'node:fs'
import path from 'node:path'
import assert from 'node:assert/strict'

// --- phone side: Zepp-style fetch({url, method, headers, body, timeout}) -> {status, body}
globalThis.fetch = ((nodeFetch) => async (opts) => {
  const r = await nodeFetch(opts.url, { method: opts.method, headers: opts.headers, body: opts.body,
    signal: AbortSignal.timeout(opts.timeout || 10000) })
  return { status: r.status, body: await r.text() }
})(globalThis.fetch)
const { request: send, zml } = await import('./stack.mjs')

// --- lose the answers to the first commits: the Mac stored it, the watch never hears back
let dropCommitReplies = 0
let commits = 0
let chunks = 0
const request = async (frame, opts) => {
  const data = await send(frame, opts)
  const text = Buffer.from(frame).toString('latin1')
  if (text.includes('"p":"/v1/chunk"')) chunks++
  if (text.includes('"p":"/v1/commit"')) {
    commits++
    if (dropCommitReplies > 0) {
      dropCommitReplies--
      throw Object.assign(new Error('request timeout'), { code: 4 })
    }
  }
  return data
}

const { syncAll } = await import('../../watch-app/lib/sync.js')
const { listPending } = await import('../../watch-app/lib/storage.js')

const data = process.env.HARNESS_DATA
fs.mkdirSync(path.join(data, 'tb'), { recursive: true })
const samples = fs.readdirSync(process.env.HARNESS_SAMPLES).filter((f) => f.endsWith('.opus')).sort()
let t = Date.UTC(2026, 11, 12, 23, 5, 0)
for (const f of samples) {
  const rid = 'tb-' + t
  fs.copyFileSync(path.join(process.env.HARNESS_SAMPLES, f), path.join(data, 'tb', rid + '.opus'))
  fs.writeFileSync(path.join(data, 'tb', rid + '.json'), JSON.stringify(
    { v: 1, rid, source: 'bip6', utcMs: t, local: '2026-12-12T15:05:00', tzMin: -480, endUtcMs: t + 5000 }))
  t += 3 * 3600 * 1000
}
// The recorder's STOP event leaves this mark.
const close = (rid) => fs.writeFileSync(path.join(data, 'tb', rid + '.closed.json'),
  JSON.stringify({ size: fs.statSync(path.join(data, 'tb', rid + '.opus')).size }))
listPending().forEach(close)
const log = []
const status = (m) => log.push(m)

async function entries() {
  const r = await (globalThis.fetch)({ url: process.env.HARNESS_URL + '/v1/entries', method: 'GET',
    headers: { Authorization: 'Bearer ' + process.env.HARNESS_READ } })
  return JSON.parse(r.body).entries
}

// 1) Every acknowledgement of the first commit is lost (3 tries): watch must keep the file,
//    and the Mac must still hold exactly one copy.
dropCommitReplies = 3
let r = await syncAll(request, status)
assert.equal(r.sent, 0)
assert.ok(r.error, 'first sync should report an error')
assert.equal(listPending().length, samples.length, 'nothing deleted after a lost ack')
assert.equal((await entries()).length, 1, 'Mac stored the first recording once')

// 2) Retry: the stored one is recognised (no duplicate), the rest upload, watch empties.
r = await syncAll(request, status)
assert.equal(r.error, null, 'second sync clean: ' + r.error)
assert.equal(r.sent, samples.length)
assert.equal(listPending().length, 0, 'watch emptied only after confirmation')
const e = await entries()
assert.equal(e.length, samples.length, 'one entry per recording, no duplicates')
assert.ok(e.every((x) => x.recorded_at_local === '2026-12-12T15:05:00'))
assert.ok(e.every((x) => x.tz_offset_min === -480))

// 3) Mac unreachable: watch keeps new recordings and says why.
fs.copyFileSync(path.join(process.env.HARNESS_SAMPLES, samples[0]), path.join(data, 'tb', 'tb-1.opus'))
close('tb-1')
const saved = process.env.HARNESS_URL
const mod = await import('./mocks/secrets.mjs')
mod.SERVER_URLS.splice(1, 1, 'http://127.0.0.1:9')
r = await syncAll(request, status)
mod.SERVER_URLS.splice(1, 1, saved)
assert.equal(r.sent, 0)
assert.match(r.error, /Mac not reachable/)
assert.equal(listPending().length, 1)

// 4) A long recording cut off mid-sync continues where it stopped, on the real server.
fs.rmSync(path.join(data, 'tb'), { recursive: true })
fs.mkdirSync(path.join(data, 'tb'))
const packet = Buffer.concat([Buffer.from([0, 0, 0, 42, 0, 0, 0, 0, 0x48, 9]), Buffer.alloc(40, 3)])
const long = Buffer.concat(Array(5000).fill(packet)) // about 21 chunks
fs.writeFileSync(path.join(data, 'tb', 'tb-1790000000000.opus'), long)
close('tb-1790000000000')
const flaky = (frame, opts) => (Buffer.from(frame).toString('latin1').includes('"idx":18,')
  ? Promise.reject(Object.assign(new Error('ble disconnect'), { code: 2 })) : request(frame, opts))
r = await syncAll(flaky, status)
assert.equal(r.error, 'Phone not connected')
chunks = 0
r = await syncAll(request, status)
assert.deepEqual([r.sent, r.error, r.reason], [1, null, null])
assert.equal(chunks, Math.ceil(long.length / 12288) - 16, 'only the missing chunks were sent again')

console.log(JSON.stringify({ ok: true, zml, commits, samples: samples.length, statusLines: log.length }))
process.exit(0)
