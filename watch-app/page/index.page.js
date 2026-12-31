// Thought Band: opening the app starts recording immediately.
// Stop = tap STOP, or press the watch button, or leave the app (the file is kept in every case).
import { createWidget, widget, align, prop, text_style } from '@zos/ui'
import { queryPermission, requestPermission } from '@zos/app'
import {
  setPageBrightTime, resetPageBrightTime, pauseDropWristScreenOff, resetDropWristScreenOff,
  pausePalmScreenOff, resetPalmScreenOff,
} from '@zos/display'
import { onKey, offKey, KEY_EVENT_CLICK } from '@zos/interaction'
import { setInterval, clearInterval, setTimeout } from '@zos/timer'
import { BasePage } from '@zeppos/zml/base-page'
import * as clock from '../lib/clock'
import { openRecorder } from '../lib/recorder'
import {
  ensureDir, recorderTarget, writeMeta, writeEnd, removeRecording, removeSidecars, listPending,
  freeBytes, fileSize, listAll, markClosed, waitLeft,
} from '../lib/storage'
import { syncAll } from '../lib/sync'

const APP_VERSION = '0.1.0'
const MIC = 'device:os.mic'
const MAX_RECORD_MS = 30 * 60 * 1000
const MIN_FREE_BYTES = 2 * 1024 * 1024 // do not start below this
const STOP_FREE_BYTES = 1024 * 1024 // stop and save below this
const START_TRIES = 4
const UNCONFIRMED_MS = 10000
const DOUBLE_TAP_MS = 700
const SYNC_AWAKE_MS = 5 * 60 * 1000 // renewed on every progress update
const W = 390
const C = { bg: 0x000000, text: 0xffffff, dim: 0x8e8e93, red: 0xff3b30, redDown: 0xb3241c,
  blue: 0x0a84ff, blueDown: 0x0060c0, grey: 0x2c2c2e, greyDown: 0x48484a, green: 0x30d158 }

// mode: 'idle' | 'starting' | 'recording' | 'finishing' | 'syncing'
const s = { mode: 'idle', alive: false, take: null, ticker: null, permission: 0, startError: false, session: 0, ui: {} }

function fmt(ms) {
  const t = Math.max(0, Math.floor(ms / 1000))
  const m = Math.floor(t / 60)
  const sec = t % 60
  return m + ':' + (sec < 10 ? '0' : '') + sec
}

// The screen is never allowed to break recording or saving.
function set(w, key, value) {
  if (!w || !s.alive) return
  try { w.setProperty(key, value) } catch (e) { console.log('[tb] setProperty failed', e) }
}
const setText = (w, text) => set(w, prop.TEXT, text)
const show = (w, visible) => set(w, prop.VISIBLE, visible)
function say(big, status) { setText(s.ui.big, big); setText(s.ui.status, status) }

// Zepp OS closes an app about 10 s after its screen goes off. The timeout, a lowered wrist
// and a palm on the screen can each turn it off.
function keepAwake(ms) {
  try { setPageBrightTime({ brightTime: ms }) } catch (e) { /* optional */ }
  try { pauseDropWristScreenOff({ duration: ms }) } catch (e) { /* optional */ }
  try { pausePalmScreenOff({ duration: ms }) } catch (e) { /* optional */ }
}
function allowSleep() {
  try { resetPageBrightTime() } catch (e) { /* optional */ }
  try { resetDropWristScreenOff() } catch (e) { /* optional */ }
  try { resetPalmScreenOff() } catch (e) { /* optional */ }
}

function pendingLine() {
  const n = listPending().length
  const free = freeBytes()
  const freeTxt = free >= 0 ? '  ·  ' + Math.floor(free / 1048576) + ' MB free' : ''
  return n + ' waiting to sync' + freeTxt
}

function begin() {
  if (s.mode !== 'idle') return
  const ticket = ++s.permission
  const current = () => ticket === s.permission && s.mode === 'idle'
  let tried = false
  const go = () => { if (current()) { tried = true; startRecording(1) } }
  let asked
  try {
    const have = queryPermission({ permissions: [MIC] })
    if (have && have[0] === 2) { go(); return }
    asked = requestPermission({
      permissions: [MIC],
      callback: (r) => {
        if (!current() || (tried && !s.startError)) return
        if (r && r[0] === 0) {
          s.permission++ // also cancels the "no answer" timer below
          say('No mic', 'Microphone permission denied')
          showIdle()
        } else {
          go()
        }
      },
    })
  } catch (e) { go(); return }
  // Documented results: 0 = asking the user, the callback follows; 1 = nothing to ask for;
  // 2 = already allowed. For 1 and 2 no callback is promised, and Zepp's guide says released
  // firmware may not ask at all, so never wait forever: the recorder itself has the last word.
  if (asked !== 0) { go(); return }
  setText(s.ui.status, 'Allow the microphone to record')
  setTimeout(() => { if (!tried) go() }, 4000)
}

function startRecording(attempt) {
  if (!s.alive || (s.mode !== 'idle' && !(s.mode === 'starting' && attempt > 1))) return
  const free = freeBytes()
  if (free >= 0 && free < MIN_FREE_BYTES) {
    s.mode = 'idle'
    say('Full', 'Storage full - sync first')
    showIdle()
    return
  }
  ensureDir()
  const t = clock.now()
  const rid = 'tb-' + t.utcMs
  const take = { rid, attempt, startedAt: Date.now(), confirmed: false, checkAt: UNCONFIRMED_MS, rec: null }
  writeMeta(rid, { v: 1, rid, source: 'bip6', app: APP_VERSION,
    utcMs: t.utcMs, local: t.local, tzMin: t.tzMin, dateNow: t.dateNow })
  s.take = take
  s.mode = 'recording'
  s.startError = false
  say('0:00', 'Starting…')
  showRecording()
  keepAwake(MAX_RECORD_MS + 60000)
  try {
    take.rec = openRecorder(recorderTarget(rid), {
      onStarted: () => confirm(take),
      onFailed: () => startFailed(take, 'recorder refused'),
      onStopped: () => recorderStopped(take),
    })
  } catch (e) {
    startFailed(take, e)
    return
  }
  if (take.rec.isRecording()) confirm(take)
  s.ticker = setInterval(() => tick(take), 1000)
}

function confirm(take) {
  if (take.confirmed || s.take !== take || s.mode !== 'recording') return
  take.confirmed = true
  setText(s.ui.status, '● Recording')
}

// STOP event. Can arrive long after the page has moved on, even to another recording.
function recorderStopped(take) {
  if (take.discard) { removeRecording(take.rid); return }
  if (take.rec.ended()) markClosed(take.rid)
  checkEnded(take)
}

// The watch itself ended the recording (a call, an alarm, storage...).
function checkEnded(take) {
  if (s.take === take && s.mode === 'recording' && take.rec.ended()) {
    stopRecording(false, 'Watch ended the recording')
  }
}

function stopTicker() {
  if (s.ticker !== null) { clearInterval(s.ticker); s.ticker = null }
}

function startFailed(take, why) {
  if (s.take !== take || s.mode !== 'recording') return
  console.log('[tb] recorder start failed', take.attempt, why)
  stopTicker()
  if (take.rec) take.rec.stop()
  // Audio is only ever deleted here when it is known to be empty.
  const size = fileSize(take.rid)
  if (size === 0) removeRecording(take.rid)
  else if (size < 0) removeSidecars(take.rid)
  s.take = null
  if (take.attempt < START_TRIES) {
    // Right after launch the media service may not be ready yet.
    s.mode = 'starting'
    showBusy()
    const session = s.session
    setTimeout(() => { if (session === s.session) startRecording(take.attempt + 1) }, 400 * take.attempt)
    return
  }
  s.mode = 'idle'
  s.startError = true
  allowSleep()
  say('Error', 'Mic failed: ' + String(why).slice(0, 40))
  showIdle()
}

function tick(take) {
  if (s.take !== take || s.mode !== 'recording') return
  const el = Date.now() - take.startedAt
  setText(s.ui.big, fmt(el))
  checkEnded(take)
  if (s.mode !== 'recording') return
  if (!take.confirmed) {
    if (take.rec.isRecording() || fileSize(take.rid) > 0) confirm(take)
    else if (el >= UNCONFIRMED_MS) setText(s.ui.status, 'Not sure this is recording')
  }
  if (el >= MAX_RECORD_MS) { stopRecording(false); return }
  if (el >= take.checkAt) {
    take.checkAt = el + 30000
    const free = freeBytes()
    if (free >= 0 && free < STOP_FREE_BYTES) stopRecording(false, 'Storage full - sync first')
  }
}

function stopRecording(discard, note) {
  if (s.mode !== 'recording') return
  const take = s.take
  s.mode = 'finishing'
  stopTicker()
  take.discard = discard
  take.rec.stop()
  if (!discard) writeEnd(take.rid, { endUtcMs: clock.now().utcMs, durMs: Date.now() - take.startedAt })
  if (!s.alive) return
  showBusy()
  setText(s.ui.big, discard ? '…' : 'Saving')
  // The recorder finishes its file in the background. Until then the size is still moving, so
  // nothing may read or delete it. The wait also swallows a double tap on STOP, which would
  // otherwise land on Record or Sync.
  take.rec.whenClosed(() => fileSize(take.rid), (closed) => finished(take, closed, note))
}

function finished(take, closed, note) {
  if (s.take !== take || s.mode !== 'finishing') return
  s.take = null
  s.mode = 'idle'
  allowSleep()
  const size = fileSize(take.rid)
  if (take.discard) {
    removeRecording(take.rid)
    say('Discarded', pendingLine())
  } else if (size > 0) {
    if (closed && take.rec.ended()) markClosed(take.rid) // the last bytes can follow the event
    const wait = waitLeft(take.rid)
    say('Saved', wait ? 'Watch may still be writing. Sync in ' + minutes(wait) : note || pendingLine())
  } else {
    say('Not saved', size === 0 ? 'The recording is empty' : 'No recording file found')
  }
  showIdle()
}

function sync(page) {
  if (s.mode !== 'idle') return
  s.mode = 'syncing'
  s.permission++ // a late microphone answer must not start a recording now
  setText(s.ui.big, 'Sync')
  showBusy()
  keepAwake(SYNC_AWAKE_MS)
  const session = s.session
  const current = () => s.alive && session === s.session
  const request = (frame, opts) => {
    if (current()) return page.request(frame, opts)
    return Promise.reject(Object.assign(new Error('App was closed'), { final: true }))
  }
  syncAll(request, (msg) => {
    if (!current()) return
    keepAwake(SYNC_AWAKE_MS)
    setText(s.ui.status, msg)
  })
    .then((r) => { if (current()) showSyncResult(r) })
    .catch((e) => { if (current()) say('Error', String(e).slice(0, 60)) })
    .then(() => {
      if (!current()) return // a newer page owns the screen now
      s.mode = 'idle'
      allowSleep()
      showIdle()
    })
}

const minutes = (ms) => Math.max(1, Math.ceil(ms / 60000)) + ' min'

function showSyncResult(r) {
  const problem = r.error || r.reason
  const extra = (r.empty ? ' · ' + r.empty + ' empty' : '') + (r.oldPhonePart ? ' · old phone part' : '')
  if (problem) say(r.sent ? 'Partly' : 'Not sent', problem + ' (' + r.left + ' kept)' + extra)
  else if (r.waiting) {
    say(r.sent ? 'Partly' : 'Not yet', r.waiting + ' may still be writing. Sync in ' + minutes(r.waitMs) + extra)
  } else if (r.oldPhonePart) say('Synced', r.sent + ' sent · reinstall Zepp app (old phone part)')
  else if (r.sent) say('Synced', r.sent + ' sent · all safe on Mac' + extra)
  else say('Nothing', 'Nothing to sync' + extra)
}

function showRecording() {
  show(s.ui.stop, true); show(s.ui.discard, true); show(s.ui.record, false); show(s.ui.sync, false)
}
function showIdle() {
  const label = 'Sync (' + listPending().length + ')'
  setText(s.ui.sync, label)
  // Zepp's docs require x, y, w and h whenever a button is updated.
  set(s.ui.sync, prop.MORE, Object.assign({ text: label }, SYNC_BOX))
  show(s.ui.stop, false); show(s.ui.discard, false); show(s.ui.record, true); show(s.ui.sync, true)
}
function showBusy() {
  show(s.ui.stop, false); show(s.ui.discard, false); show(s.ui.record, false); show(s.ui.sync, false)
}

const SYNC_BOX = { x: 205, y: 265, w: 140, h: 110 }

function tapStop() {
  // Record sits where STOP appears: ignore the second half of a double tap on Record.
  if (s.take && Date.now() - s.take.startedAt < DOUBLE_TAP_MS) return
  stopRecording(false)
}

function button(x, y, w, h, text, color, down, size, fn) {
  return createWidget(widget.BUTTON, {
    x, y, w, h, radius: Math.floor(h / 2), normal_color: color, press_color: down,
    text, text_size: size, color: C.text, click_func: fn,
  })
}

function buildScreen(page) {
  createWidget(widget.FILL_RECT, { x: 0, y: 0, w: W, h: 450, color: C.bg })
  s.ui.big = createWidget(widget.TEXT, {
    x: 0, y: 70, w: W, h: 110, text: '…', text_size: 84, color: C.text,
    align_h: align.CENTER_H, align_v: align.CENTER_V,
  })
  s.ui.status = createWidget(widget.TEXT, {
    x: 20, y: 185, w: W - 40, h: 60, text: '', text_size: 22, color: C.dim,
    align_h: align.CENTER_H, align_v: align.CENTER_V, text_style: text_style.WRAP,
  })
  s.ui.stop = button(45, 265, 300, 110, 'STOP', C.red, C.redDown, 40, tapStop)
  s.ui.discard = button(120, 385, 150, 44, 'Discard', C.grey, C.greyDown, 20, () => stopRecording(true))
  s.ui.record = button(45, 265, 140, 110, 'Record', C.red, C.redDown, 28, begin)
  s.ui.sync = button(SYNC_BOX.x, SYNC_BOX.y, SYNC_BOX.w, SYNC_BOX.h, 'Sync', C.blue, C.blueDown, 28, () => sync(page))
  showBusy()
}

// Leaving the app (button, swipe, screen timeout) still saves the recording.
function leave() {
  s.alive = false
  s.permission++
  if (s.mode === 'recording') stopRecording(false)
  // Left while a discard was waiting for the recorder: there may be no later chance.
  else if (s.mode === 'finishing' && s.take && s.take.discard) removeRecording(s.take.rid)
}

Page(BasePage({
  build() {
    leave()
    s.session++
    Object.assign(s, { mode: 'idle', alive: true, take: null, ticker: null, ui: {} })
    try { buildScreen(this) } catch (e) { console.log('[tb] screen failed', e) }

    // Physical button stops (and keeps) a recording instead of leaving the app.
    try {
      onKey({
        callback: (key, keyEvent) => {
          if (s.mode === 'recording' && keyEvent === KEY_EVENT_CLICK) {
            stopRecording(false)
            return true
          }
          return false
        },
      })
    } catch (e) { console.log('[tb] onKey unavailable', e) }

    listAll().forEach(waitLeft) // starts the wait for recordings a crash left behind
    begin()
  },

  onDestroy() {
    leave()
    allowSleep()
    try { offKey() } catch (e) { /* ignore */ }
  },
}))
