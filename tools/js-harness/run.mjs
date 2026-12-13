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
let side = null
globalThis.AppSideService = (svc) => { side = svc }
await import('../../watch-app/app-side/index.js')
side.onInit()

// --- Bluetooth stand-in: hands the frame to the side service like ZML does.
let dropCommitReplies = 0
const request = (frame) => new Promise((resolve, reject) => {
  side.onRequest(frame, (err, data) => {
    if (err) return reject(err)
    const isCommit = Buffer.from(frame).toString('latin1').includes('"p":"/v1/commit"')
    if (isCommit && dropCommitReplies > 0) {
      dropCommitReplies--
      return reject({ code: 1, message: 'request timeout' }) // Mac stored it, watch never hears back
    }
    resolve(data)
  })
})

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
const saved = process.env.HARNESS_URL
const mod = await import('./mocks/secrets.mjs')
mod.SERVER_URLS.splice(1, 1, 'http://127.0.0.1:9')
r = await syncAll(request, status)
mod.SERVER_URLS.splice(1, 1, saved)
assert.equal(r.sent, 0)
assert.match(r.error, /Mac not reachable/)
assert.equal(listPending().length, 1)

console.log(JSON.stringify({ ok: true, samples: samples.length, statusLines: log.length, lastErrors: r.error }))
