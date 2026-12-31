// Ways to lose or strand a recording, against a pretend Mac. No server needed.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import zlib from 'node:zlib'
import { request, link, zml, phone, put, close, has, sample, wipe, file } from './stack.mjs'
import { knobs } from './mocks/knobs.mjs'
import * as secrets from './mocks/secrets.mjs'

const { syncAll } = await import('../../watch-app/lib/sync.js')
const { listPending, readMeta, writeEnd, QUIET_MS, waitLeft } = await import('../../watch-app/lib/storage.js')
const { describeError, WATCH_TIMEOUT_MS, PHONE_BUDGET_MS } = await import('../../watch-app/lib/relay.js')

// --- pretend Mac with the rules of server/thoughtband/store.py
const mac = { stored: {}, staged: {}, chunks: [], commits: [], hook: null }
const say = (status, body) => ({ status, body: JSON.stringify(body) })
function answer(p, b) {
  if (p === '/health') return say(200, { ok: true })
  const special = mac.hook && mac.hook(p, b)
  if (special) return special
  if (p === '/v1/chunk') {
    mac.chunks.push(b.rid + '#' + b.idx)
    if (mac.stored[b.rid]) return say(200, { ok: true, already_committed: true })
    ;(mac.staged[b.rid] ||= {})[b.idx] = Buffer.from(b.data, 'base64')
    return say(200, { ok: true })
  }
  mac.commits.push(b)
  if (b.size === 0) return say(400, { ok: false, error: 'EMPTY_AUDIO' })
  const have = mac.stored[b.rid]
  if (have) {
    return have.length === b.size ? say(200, { ok: true, rid: b.rid, bytes: b.size })
      : say(409, { ok: false, error: 'RID_CONFLICT' })
  }
  const parts = []
  for (let i = 0; i < b.total; i++) {
    const c = (mac.staged[b.rid] || {})[i]
    if (!c) return say(400, { ok: false, error: 'MISSING_CHUNKS' })
    parts.push(c)
  }
  const data = Buffer.concat(parts)
  if (data.length !== b.size) return say(400, { ok: false, error: 'SIZE_MISMATCH' })
  if (zlib.crc32(data) !== b.crc32) return say(400, { ok: false, error: 'CRC_MISMATCH' })
  mac.stored[b.rid] = data
  return say(200, { ok: true, rid: b.rid, bytes: data.length })
}
const net = { down: false, calls: [], special: null }
globalThis.fetch = async (o) => {
  net.calls.push(o.url)
  const s = net.special && net.special(o)
  if (s) return s
  if (net.down || o.url.startsWith('http://127.0.0.1:9')) throw new Error('refused')
  return answer(new URL(o.url).pathname, o.body ? JSON.parse(o.body) : null)
}
secrets.SERVER_URLS.splice(0, 9, 'http://mac')

const run = () => syncAll(request, () => {})
let count = 0
async function test(name, fn) {
  wipe()
  Object.assign(mac, { stored: {}, staged: {}, chunks: [], commits: [], hook: null })
  Object.assign(net, { down: false, calls: [], special: null })
  Object.assign(knobs, { stat: null, read: null })
  Object.assign(link, { up: true, sendReturns: undefined, toPhone: () => true, toWatch: () => true })
  try { await fn(); count++ } catch (e) { e.message = name + ': ' + e.message; throw e }
}
const meta = (rid) => ({ v: 1, rid, source: 'bip6', utcMs: +rid.slice(3), local: 'x', tzMin: -480 })

await test('audio bytes survive the messaging library', async () => {
  const d = sample(40000)
  put('tb-1000', d, meta('tb-1000'))
  const r = await run()
  assert.equal(r.error, null)
  assert.equal(r.sent, 1)
  assert.deepEqual(mac.stored['tb-1000'], d)
  assert.equal(has('tb-1000.opus') || has('tb-1000.json'), false)
})

await test('size cannot be read: nothing committed, nothing deleted', async () => {
  for (const stat of [() => undefined, () => { throw new Error('io') }]) {
    put('tb-1000', sample(5000), meta('tb-1000'))
    put('tb-2000', sample(5000, 2), meta('tb-2000'))
    knobs.stat = (p) => (p.includes('tb-1000') ? stat() : null)
    const r = await run()
    assert.equal(r.sent, 1, 'the healthy one still goes')
    assert.equal(r.left, 1)
    assert.match(r.reason, /Cannot read/)
    assert.ok(has('tb-1000.opus') && has('tb-1000.json'))
    assert.ok(mac.commits.every((c) => c.rid !== 'tb-1000'))
    knobs.stat = null
    delete mac.stored['tb-2000']
  }
})

await test('unreadable audio is kept and does not block newer recordings', async () => {
  put('tb-1000', sample(5000), meta('tb-1000'))
  put('tb-2000', sample(5000, 2), meta('tb-2000'))
  knobs.read = (p) => { if (p.includes('tb-1000')) throw new Error('io') }
  const r = await run()
  assert.deepEqual([r.sent, r.left, r.rejected, r.error], [1, 1, 1, null])
  assert.ok(has('tb-1000.opus'))
})

await test('empty file: not sent, not deleted, not counted as waiting, does not block', async () => {
  put('tb-1000', Buffer.alloc(0), meta('tb-1000'))
  put('tb-2000', sample(5000), meta('tb-2000'))
  assert.deepEqual(listPending(), ['tb-2000'])
  const r = await run()
  assert.deepEqual([r.sent, r.left, r.empty, r.error, r.reason], [1, 0, 1, null, null])
  assert.ok(has('tb-1000.opus'))
  assert.equal(mac.commits.length, 1)
})

await test('one rejected recording does not block the others', async () => {
  for (const status of [400, 500]) {
    put('tb-1000', sample(5000), meta('tb-1000'))
    put('tb-2000', sample(5000, 2), meta('tb-2000'))
    mac.hook = (p, b) => b.rid === 'tb-1000' && say(status, { ok: false, error: 'NOPE' })
    const r = await run()
    assert.deepEqual([r.sent, r.left, r.rejected, r.error, r.reason], [1, 1, 1, null, 'Mac: NOPE'])
    assert.ok(has('tb-1000.opus') && !has('tb-2000.opus'))
    delete mac.stored['tb-2000']
  }
})

await test('wrong token or dead network stops at once and keeps everything', async () => {
  put('tb-1000', sample(5000)); put('tb-2000', sample(5000, 2))
  mac.hook = () => say(401, { ok: false, error: 'UNAUTHORIZED' })
  let r = await run()
  assert.deepEqual([r.sent, r.left, r.error], [0, 2, 'Mac: wrong token'])
  net.down = true
  r = await run()
  assert.deepEqual([r.sent, r.left, r.error], [0, 2, 'Mac not reachable from phone'])
  assert.ok(has('tb-1000.opus') && has('tb-2000.opus'))
})

await test('interrupted sync resumes instead of starting over', async () => {
  const d = sample(12288 * 20 + 5)
  put('tb-1000', d, meta('tb-1000'))
  mac.hook = (p, b) => { if (p === '/v1/chunk' && b.idx === 17) net.down = true; return null }
  let r = await run()
  assert.equal(r.error, 'Mac not reachable from phone')
  mac.chunks = []; mac.hook = null; net.down = false
  r = await run()
  assert.equal(r.sent, 1)
  assert.equal(mac.chunks[0], 'tb-1000#16')
  assert.deepEqual(mac.stored['tb-1000'], d)
  assert.equal(has('tb-1000.up.json'), false)
})

await test('resume falls back to a full send when the Mac lost its chunks', async () => {
  const d = sample(12288 * 9)
  put('tb-1000', d, meta('tb-1000'))
  fs.writeFileSync(file('tb-1000.up.json'), JSON.stringify({ size: d.length, chunk: 12288, next: 8 }))
  const r = await run()
  assert.equal(r.sent, 1)
  assert.deepEqual(mac.stored['tb-1000'], d)
})

await test('file that grows while being sent is not committed; next sync sends all of it', async () => {
  put('tb-1000', sample(20000), meta('tb-1000'))
  mac.hook = (p, b) => { if (b.idx === 1) fs.appendFileSync(file('tb-1000.opus'), sample(300, 5)); return null }
  let r = await run()
  assert.deepEqual([r.sent, r.left, mac.commits.length], [0, 1, 0])
  mac.hook = null
  r = await run()
  assert.deepEqual([r.sent, r.waiting, r.error], [0, 1, null], 'grew after the STOP mark: wait again')
  close('tb-1000')
  r = await run()
  assert.equal(r.sent, 1)
  assert.equal(mac.stored['tb-1000'].length, 20300)
})

await test('file that grows during the commit is not deleted', async () => {
  put('tb-1000', sample(20000), meta('tb-1000'))
  mac.hook = (p) => { if (p === '/v1/commit') fs.appendFileSync(file('tb-1000.opus'), sample(300, 5)); return null }
  const r = await run()
  assert.equal(r.sent, 0)
  assert.equal(fs.statSync(file('tb-1000.opus')).size, 20300)
  mac.hook = null
  close('tb-1000')
  // The Mac now holds a shorter version under the same name and says so: still nothing is lost.
  assert.match((await run()).reason, /RID_CONFLICT/)
  assert.ok(has('tb-1000.opus'))
})

await test('damaged start metadata: time from the name, zone marked as assumed', async () => {
  put('tb-1700000000000', sample(100), '{"v":1,"ri')
  writeEnd('tb-1700000000000', { endUtcMs: 1700000005000 })
  await run()
  const m = mac.commits[0].meta
  assert.deepEqual([m.utcMs, m.tzMin, m.tzAssumed, m.metaLost, m.endUtcMs],
    [1700000000000, -480, true, true, 1700000005000])
})

await test('crash before stop: start metadata alone is enough; letters outside ASCII are fine', async () => {
  put('tb-1000', sample(100), { ...meta('tb-1000'), note: 'é 日' })
  assert.equal(readMeta('tb-1000').endUtcMs, undefined)
  assert.equal((await run()).sent, 1)
  assert.equal(mac.commits[0].meta.note, 'é 日')
})

await test('every confirmation of one recording is lost: kept, then recognised', async () => {
  put('tb-1000', sample(100), meta('tb-1000'))
  mac.hook = null
  net.special = (o) => { if (o.url.endsWith('/v1/commit')) { answer('/v1/commit', JSON.parse(o.body)); throw new Error('lost') } }
  let r = await run()
  assert.equal(r.sent, 0)
  assert.ok(has('tb-1000.opus') && mac.stored['tb-1000'])
  net.special = null
  r = await run()
  assert.equal(r.sent, 1)
})

await test('deleted only if the answer names this recording and this many bytes', async () => {
  const size = 5000
  const wrong = [
    { ok: true }, { ok: true, bytes: size }, { ok: true, rid: 'tb-1000' },
    { ok: true, rid: 'tb-9999', bytes: size }, { ok: true, rid: 'tb-1000', bytes: size - 1 },
    { ok: true, rid: 'tb-1000', bytes: String(size) }, { ok: true, rid: 'tb-1000', bytes: 0 },
  ]
  for (const reply of wrong) {
    put('tb-1000', sample(size), meta('tb-1000'))
    mac.hook = (p) => (p === '/v1/commit' ? say(200, reply) : null)
    const r = await run()
    assert.deepEqual([r.sent, r.left, r.reason], [0, 1, 'Mac: commit not confirmed'], JSON.stringify(reply))
    assert.ok(has('tb-1000.opus') && has('tb-1000.json'), JSON.stringify(reply))
  }
})

await test('unmarked recording waits, does not block others, then goes', async () => {
  put('tb-1000', sample(5000), meta('tb-1000'), false)
  put('tb-2000', sample(5000, 2), meta('tb-2000'))
  const r = await run()
  assert.deepEqual([r.sent, r.left, r.waiting, r.waitMs, r.error], [1, 1, 1, QUIET_MS, null])
  assert.ok(has('tb-1000.opus'))
})

await test('one size read fails, whichever it is: an unfinished file is still not sent', async () => {
  for (let bad = 1; bad <= 5; bad++) {
    put('tb-1000', sample(5000), meta('tb-1000'), false)
    let looks = 0
    knobs.stat = () => (++looks === bad ? undefined : null)
    const r = await run()
    assert.deepEqual([r.sent, r.left, mac.commits.length], [0, 1, 0], 'read ' + bad)
    assert.ok(has('tb-1000.opus'))
  }
  knobs.stat = () => undefined
  assert.equal(waitLeft('tb-1000'), QUIET_MS, 'unknown is never ready')
  knobs.stat = null
  close('tb-1000')
  assert.equal((await run()).sent, 1, 'not stranded')
})

await test('grows while an earlier recording uploads: waits again, later ones still go', async () => {
  for (const [i, rid] of ['tb-1000', 'tb-2000', 'tb-3000'].entries()) put(rid, sample(5000, i + 1), meta(rid))
  mac.hook = (p, b) => { if (p === '/v1/commit' && b.rid === 'tb-1000') fs.appendFileSync(file('tb-2000.opus'), sample(300)); return null }
  const r = await run()
  assert.deepEqual([r.sent, r.left, r.reason], [2, 1, 'Still being saved, sync again'])
  assert.equal(fs.statSync(file('tb-2000.opus')).size, 5300)
  assert.ok(mac.commits.every((c) => c.rid !== 'tb-2000'))
})

await test('watch clock set back: the wait starts over instead of lasting for hours', async () => {
  put('tb-4000', sample(100), meta('tb-4000'), false)
  fs.writeFileSync(file('tb-4000.seen.json'), JSON.stringify({ size: 100, at: Date.now() + 3600000 }))
  assert.equal(waitLeft('tb-4000'), QUIET_MS)
  assert.ok(JSON.parse(fs.readFileSync(file('tb-4000.seen.json'))).at <= Date.now())
})

await test('commit answer without a clear ok never deletes', async () => {
  for (const ok of [undefined, false]) {
    put('tb-1000', sample(5000), meta('tb-1000'))
    const odd = (f, o) => (Buffer.from(f).includes('"p":"/v1/commit"') // e.g. an older phone relay
      ? Promise.resolve({ ok: true, status: 200, body: { ok, rid: 'tb-1000', bytes: 5000 } }) : request(f, o))
    const r = await syncAll(odd, () => {})
    assert.deepEqual([r.sent, r.reason], [0, 'Mac: commit not confirmed'])
    assert.ok(has('tb-1000.opus'))
  }
})

await test('login pages and proxy errors are not taken for the Mac', async () => {
  secrets.SERVER_URLS.splice(0, 9, 'http://cafe', 'http://mac')
  net.special = (o) => (o.url.startsWith('http://cafe') ? { status: 200, body: '<html>log in</html>' } : null)
  put('tb-1000', sample(100), meta('tb-1000'))
  assert.equal((await run()).sent, 1)
  net.special = () => ({ status: 502, body: 'Bad gateway' })
  put('tb-2000', sample(100), meta('tb-2000'))
  const r = await run()
  assert.equal(r.error, 'Mac not reachable from phone')
  assert.ok(has('tb-2000.opus'))
  secrets.SERVER_URLS.splice(0, 9, 'http://mac')
})

const ask = (header) => new Promise((resolve) => {
  const j = Buffer.from(JSON.stringify(header))
  const b = Buffer.concat([Buffer.alloc(4), j]); b.writeUInt32LE(j.length)
  phone.onRequest(b.buffer.slice(b.byteOffset, b.byteOffset + b.length), (_e, r) => resolve(r))
})

await test('a silent first address leaves time for the second, then is not tried first again', async () => {
  assert.ok(PHONE_BUDGET_MS + 5000 < WATCH_TIMEOUT_MS)
  net.special = (o) => (o.url.startsWith('http://silent') ? new Promise(() => {}) : null)
  const h = { u: ['http://silent', 'http://mac'], p: '/health', m: 'GET', t: 'x', b: 400 }
  let t = Date.now()
  assert.equal((await ask(h)).ok, true)
  assert.ok(Date.now() - t < 390)
  t = Date.now()
  assert.equal((await ask(h)).ok, true)
  assert.ok(Date.now() - t < 100)
  t = Date.now()
  const r = await ask({ ...h, u: ['http://silent', 'http://silent/2'] })
  assert.equal(r.error, 'NETWORK')
  assert.ok(Date.now() - t < 600, 'answers within its time limit')
})

await test('phone messages', async () => {
  for (const code of [1, 3, 4]) assert.match(describeError({ code, message: 'x' }), /reopen the Zepp app/)
  assert.equal(describeError({ code: 2 }), 'Phone not connected')
  put('tb-1000', sample(100), meta('tb-1000'))
  link.up = false
  const r = await run()
  assert.deepEqual([r.error, r.left], ['Phone not connected', 1])
  assert.ok(has('tb-1000.opus'))
})

await test('old phone relay is noticed', async () => {
  const { syncAll: sync2 } = { syncAll }
  put('tb-1000', sample(100), meta('tb-1000'))
  const old = (f, o) => (Buffer.from(f).includes('"op":"ping"') ? Promise.resolve({ ok: true, side: 1 }) : request(f, o))
  const r = await sync2(old, () => {})
  assert.deepEqual([r.oldPhonePart, r.sent], [true, 1])
})

if (zml === 'real') {
  await test('real ZML: ble.send returning nothing, true or a byte count all work', async () => {
    for (const v of [undefined, true, 12]) {
      link.sendReturns = v
      put('tb-1000', sample(100), meta('tb-1000'))
      assert.equal((await run()).sent, 1)
      delete mac.stored['tb-1000']
    }
  })
  await test('real ZML: Bluetooth lost mid-request fails right away', async () => {
    put('tb-1000', sample(100), meta('tb-1000'))
    link.toPhone = (b) => { if (b.includes('/v1/commit')) { link.drop(); return false } return true }
    const t = Date.now()
    const r = await run()
    assert.equal(r.error, 'Phone not connected')
    assert.ok(Date.now() - t < 500, 'waited ' + (Date.now() - t))
    assert.ok(has('tb-1000.opus'))
  })
  await test('real ZML: an answer after its time limit is ignored', async () => {
    put('tb-1000', sample(100), meta('tb-1000'))
    const held = []
    link.toWatch = (b) => { if (held.length) return true; held.push(b); return false }
    assert.equal((await run()).sent, 1)
    link.deliver(held[0]) // would throw inside the Bluetooth callback
  })
  await test('real ZML: a Bluetooth packet lost on the way is retried', async () => {
    let lost = 0
    const d = sample(30000)
    put('tb-1000', d, meta('tb-1000'))
    link.toPhone = (b) => !(b.length > 3000 && lost++ === 2)
    assert.equal((await run()).sent, 1)
    assert.deepEqual(mac.stored['tb-1000'], d)
  })
}
console.log(JSON.stringify({ ok: true, tests: count, zml }))
process.exit(0)
