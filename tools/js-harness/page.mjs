// The real page against a pretend watch with a hand-driven clock.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { knobs } from './mocks/knobs.mjs'
import { advance } from './mocks/timer.mjs'
import { widgets } from './mocks/ui.mjs'
import { recorders } from './mocks/media.mjs'
import { awake } from './mocks/display.mjs'
import { keys } from './mocks/interaction.mjs'
import { real } from './mocks/fs.mjs'
import { link, wipe } from './stack.mjs'

const defaults = JSON.parse(JSON.stringify({ ...knobs, stat: null, read: null }))
let page = null
globalThis.Page = (o) => { page = o }
await import('../../watch-app/page/index.page.js')

const macLog = []
globalThis.fetch = async (o) => {
  const b = o.body ? JSON.parse(o.body) : {}
  macLog.push({ url: o.url, ...b })
  return { status: 200, body: JSON.stringify({ ok: true, rid: b.rid, bytes: b.size }) }
}
const button = (label) => widgets.filter((w) => w.type === 'BUTTON' && w.label === label).pop()
const [big, status] = [0, 1].map((i) => () => widgets.filter((w) => w.type === 'TEXT').slice(-2)[i].text)
const shown = () => ['STOP', 'Discard', 'Record', 'Sync'].filter((l) => button(l).visible)
const tap = (label) => { if (button(label).visible) button(label).click_func() }
const files = () => (fs.existsSync(real('tb')) ? fs.readdirSync(real('tb')).sort() : [])
const audio = () => files().filter((f) => f.endsWith('.opus'))
const ends = () => files().filter((f) => f.endsWith('.end.json'))

let count = 0
async function test(name, opts, fn) {
  await advance(60000)
  wipe()
  Object.assign(knobs, JSON.parse(JSON.stringify(defaults)), { virtualTime: true }, opts)
  widgets.length = 0; recorders.length = 0; macLog.length = 0; link.up = true
  page.onInit && page.onInit()
  page.build()
  try { await fn(); count++ } catch (e) { e.message = name + ': ' + e.message; throw e }
  page.onDestroy()
}

await test('opens recording, screen kept on in all three ways, STOP saves', {}, async () => {
  assert.equal(recorders.length, 1)
  assert.deepEqual(shown(), ['STOP', 'Discard'])
  assert.equal(status(), '● Recording')
  assert.ok(awake.bright > 1800000 && awake.wrist > 1800000 && awake.palm > 1800000)
  await advance(5000)
  assert.equal(big(), '0:05')
  tap('STOP')
  assert.deepEqual(shown(), [], 'nothing can be tapped while the file is finished')
  await advance(1500)
  assert.equal(big(), 'Saved')
  assert.deepEqual(shown(), ['Record', 'Sync'])
  assert.equal(button('Sync').text, 'Sync (1)')
  assert.deepEqual(awake, { bright: 0, wrist: 0, palm: 0 })
  assert.equal(audio().length + ends().length, 2)
  assert.ok(files().some((f) => f.endsWith('.closed.json')))
})

await test('waits for a slow recorder before allowing Sync', { stopDelay: 4000, tail: 500 }, async () => {
  await advance(3000)
  tap('STOP')
  await advance(3500)
  tap('Sync')
  assert.equal(macLog.length, 0)
  await advance(2000)
  assert.equal(big(), 'Saved')
  assert.equal(fs.statSync(real('tb/' + audio()[0])).size, 1500)
})

await test('no STOP event and no status on this firmware: still settles', { stopEvents: false, status: false }, async () => {
  await advance(3000)
  tap('STOP')
  await advance(2500)
  assert.equal(big(), 'Saved')
})

await test('double tap on STOP does not start anything; double tap on Record does not stop it', {}, async () => {
  await advance(2000)
  tap('STOP')
  await advance(200)
  tap('STOP'); tap('Record'); tap('Sync')
  await advance(2000)
  assert.equal(recorders.length, 1)
  tap('Record')
  await advance(200)
  tap('STOP')
  await advance(3000)
  assert.equal(recorders.length, 2)
  assert.deepEqual(shown(), ['STOP', 'Discard'])
})

const reopen = () => { page.onDestroy(); page.build() }
async function sync() {
  tap('Sync')
  for (let i = 0; i < 100 && big() === 'Sync'; i++) { await advance(100); await new Promise((r) => setTimeout(r, 2)) }
}
const committed = () => macLog.filter((m) => m.url.endsWith('/v1/commit')).map((m) => m.size)

await test('A: recorder still writing after 10 s: sync waits for the real end', { stopDelay: 15000, tail: 500 }, async () => {
  await advance(3000)
  tap('STOP')
  await advance(11000)
  assert.match(status(), /may still be writing/)
  await sync()
  assert.deepEqual(committed(), [])
  assert.equal(big(), 'Not yet')
  assert.match(status(), /may still be writing.*2 min/)
  await advance(5000)
  await sync()
  assert.deepEqual(committed(), [1500])
  assert.deepEqual(files(), [])
})

await test('B: closed and reopened while the recorder is still writing', { stopDelay: 20000, tail: 500 }, async () => {
  await advance(3000)
  reopen()
  await advance(1000)
  knobs.stopDelay = 100
  tap('STOP')
  await advance(3000)
  await sync()
  assert.deepEqual(committed(), [1500], 'only the second one')
  assert.equal(audio().length, 1)
  assert.equal(big(), 'Partly')
  await advance(20000)
  await sync()
  assert.deepEqual(committed(), [1500, 1500])
  assert.deepEqual(files(), [])
})

await test('watch that never sends STOP: waits, says why, survives a reopen, then syncs', { stopEvents: false, tail: 500 }, async () => {
  await advance(3000)
  tap('STOP')
  await advance(3000)
  assert.equal(big(), 'Saved')
  assert.match(status(), /may still be writing. Sync in 2 min/)
  await sync()
  assert.deepEqual(committed(), [])
  await advance(125000)
  await sync()
  assert.deepEqual(committed(), [1500])
  assert.deepEqual(files(), [])
})

await test('late growth of an unmarked file restarts the wait', { stopEvents: false }, async () => {
  await advance(3000)
  tap('STOP')
  await advance(100000)
  fs.appendFileSync(real('tb/' + audio()[0]), Buffer.alloc(10))
  await advance(30000)
  await sync()
  assert.deepEqual(committed(), [])
  await advance(121000)
  await sync()
  assert.deepEqual(committed(), [1010])
})

await test('discarded, but the recorder finishes much later: stays gone', { stopDelay: 15000 }, async () => {
  await advance(2000)
  tap('Discard')
  await advance(11000)
  fs.writeFileSync(recorders[0].file, 'late') // recorder puts the file back
  await advance(10000)
  assert.deepEqual(files(), [])
})

await test('reopened during a sync: the old sync cannot touch the new page', {}, async () => {
  await advance(3000)
  tap('STOP')
  await advance(2000)
  const f = globalThis.fetch
  let release
  globalThis.fetch = (o) => new Promise((r) => { release = () => r(f(o)) })
  tap('Sync')
  for (let i = 0; i < 50 && !release; i++) { await advance(10); await new Promise((r) => setTimeout(r, 2)) }
  reopen()
  await advance(1000)
  globalThis.fetch = f
  release()
  for (let i = 0; i < 100; i++) { await advance(100); await new Promise((r) => setTimeout(r, 2)) }
  assert.equal(recorders.length, 2)
  assert.deepEqual(shown(), ['STOP', 'Discard'])
  assert.equal(status(), '● Recording')
  assert.ok(awake.bright > 1800000, 'screen still kept on')
  assert.deepEqual(committed(), [], 'old sync stopped')
  assert.equal(audio().length, 2)
})

await test('recorder that fails after starting is stopped before the next try', { startThrows: 1 }, async () => {
  await advance(2000)
  assert.equal(recorders.length, 2)
  assert.equal(recorders[0].stops, 1)
  assert.equal(recorders[1].stops, 0)
})

await test('old phone part does not hide the real error', {}, async () => {
  await advance(3000)
  tap('STOP')
  await advance(2000)
  const { request } = page
  page.request = (fr, o) => (Buffer.from(fr).includes('"op":"ping"') ? Promise.resolve({ side: 1 }) : request.call(page, fr, o))
  const f = globalThis.fetch
  globalThis.fetch = async () => { throw new Error('refused') }
  await sync()
  globalThis.fetch = f
  page.request = request
  assert.match(status(), /Mac not reachable from phone \(1 kept\).*old phone part/)
})

await test('Sync label is updated with x, y, w, h and text, as the docs require', {}, async () => {
  await advance(2000)
  tap('STOP')
  await advance(2000)
  const log = button('Sync').log
  assert.deepEqual(log.filter(([k]) => k === 'more').pop()[1], { x: 205, y: 265, w: 140, h: 110, text: 'Sync (1)' })
  assert.deepEqual(log.filter(([k]) => k === 'text').pop()[1], 'Sync (1)')
})

await test('discard waits for the recorder, then removes everything', { stopDelay: 1500, tail: 500 }, async () => {
  await advance(2000)
  tap('Discard')
  await advance(4000)
  assert.equal(big(), 'Discarded')
  assert.deepEqual(files(), [])
})

await test('leaving the app keeps the recording', {}, async () => {
  await advance(2000)
  page.onDestroy()
  await advance(3000)
  assert.equal(recorders[0].stops, 1)
  assert.equal(audio().length, 1)
  assert.equal(ends().length, 1)
})

await test('leaving right after Discard still discards; right after STOP still keeps', {}, async () => {
  await advance(2000)
  tap('Discard')
  page.onDestroy()
  assert.deepEqual(audio(), [])
})

await test('physical button stops and keeps', {}, async () => {
  await advance(2000)
  assert.equal(keys.callback(1, 1), true)
  await advance(2000)
  assert.equal(big(), 'Saved')
  assert.equal(keys.callback(1, 1), false, 'next press leaves the app')
})

await test('recorder not ready at launch: tries again', { createThrows: 2 }, async () => {
  await advance(2000)
  assert.equal(status(), '● Recording')
  assert.equal(files().length, 2, 'no leftovers of failed tries')
})

await test('recorder refuses (START false): says so', { startResult: false, writesFile: false }, async () => {
  await advance(8000)
  assert.equal(big(), 'Error')
  assert.deepEqual(shown(), ['Record', 'Sync'])
  assert.deepEqual(files(), [])
})

await test('nothing confirms the recording: screen does not claim it', { startEvents: false, status: false, writesFile: false }, async () => {
  assert.equal(status(), 'Starting…')
  await advance(11000)
  assert.equal(status(), 'Not sure this is recording')
  tap('STOP')
  await advance(3000)
  assert.equal(big(), 'Not saved')
})

await test('watch ends the recording by itself: saved, and said', {}, async () => {
  await advance(3000)
  recorders[0].end()
  await advance(3000)
  assert.equal(big(), 'Saved')
  assert.equal(status(), 'Watch ended the recording')
})

await test('storage running out while recording: stops and saves', {}, async () => {
  await advance(3000)
  knobs.free = 500000
  await advance(45000)
  assert.equal(big(), 'Saved')
  assert.match(status(), /Storage full/)
})

for (const returns of [1, 2, undefined]) {
  await test('permission answered without a callback (' + returns + ')', { query: [0], request: { returns } }, async () => {
    assert.equal(recorders.length, 1)
  })
}

await test('permission question that never answers: records anyway', { query: [0], request: { returns: 0 } }, async () => {
  assert.equal(recorders.length, 0)
  await advance(4500)
  assert.equal(status(), '● Recording')
  await advance(1000)
  knobs.request.callback([2])
  assert.equal(recorders.length, 1, 'a late yes does not start a second one')
})

await test('permission denied: buttons usable, asks again on Record', { query: [0], request: { returns: 0 } }, async () => {
  knobs.request.callback([0])
  assert.equal(big(), 'No mic')
  assert.deepEqual(shown(), ['Record', 'Sync'])
  await advance(4500)
  assert.equal(recorders.length, 0, 'a no is a no')
  tap('Record')
  knobs.request.callback([2])
  assert.equal(recorders.length, 1)
})

await test('the 30 minute limit still saves', {}, async () => {
  await advance(30 * 60000 + 3000)
  assert.equal(big(), 'Saved')
  assert.equal(recorders.length, 1)
})

await test('sync keeps the screen on and empties the watch', {}, async () => {
  await advance(3000)
  tap('STOP')
  await advance(2000)
  let kept = 0
  const f = globalThis.fetch
  globalThis.fetch = (o) => { kept = Math.min(awake.bright, awake.wrist, awake.palm); return f(o) }
  tap('Sync'); tap('Sync')
  for (let i = 0; i < 200 && big() !== 'Synced'; i++) { await advance(100); await new Promise((r) => setTimeout(r, 5)) }
  globalThis.fetch = f
  assert.equal(big(), 'Synced')
  assert.ok(kept >= 60000)
  assert.equal(awake.bright, 0)
  assert.deepEqual(files(), [])
  assert.equal(button('Sync').text, 'Sync (0)')
  assert.equal(macLog.filter((m) => m.url.endsWith('/v1/commit')).length, 1)
})

console.log(JSON.stringify({ ok: true, tests: count }))
process.exit(0)
