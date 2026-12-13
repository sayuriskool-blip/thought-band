// Thought Band: opening the app starts recording immediately.
// Stop = tap STOP, or press the watch button, or leave the app (the file is kept in every case).
import { createWidget, widget, align, prop, text_style } from '@zos/ui'
import { create, id, codec } from '@zos/media'
import { queryPermission, requestPermission } from '@zos/app'
import { setPageBrightTime, resetPageBrightTime, pauseDropWristScreenOff } from '@zos/display'
import { onKey, offKey, KEY_EVENT_CLICK } from '@zos/interaction'
import { setInterval, clearInterval } from '@zos/timer'
import { BasePage } from '@zeppos/zml/base-page'
import * as clock from '../lib/clock'
import {
  ensureDir, recorderTarget, writeMeta, removeRecording, listPending, freeBytes,
} from '../lib/storage'
import { syncAll } from '../lib/sync'

const APP_VERSION = '0.1.0'
const MAX_RECORD_MS = 30 * 60 * 1000
const MIN_FREE_BYTES = 2 * 1024 * 1024
const W = 390
const C = { bg: 0x000000, text: 0xffffff, dim: 0x8e8e93, red: 0xff3b30, redDown: 0xb3241c,
  blue: 0x0a84ff, blueDown: 0x0060c0, grey: 0x2c2c2e, greyDown: 0x48484a, green: 0x30d158 }

const s = {
  recorder: null, rid: null, meta: null, recording: false, syncing: false,
  startedAt: 0, ticker: null, ui: {},
}

function fmt(ms) {
  const t = Math.floor(ms / 1000)
  const m = Math.floor(t / 60)
  const sec = t % 60
  return m + ':' + (sec < 10 ? '0' : '') + sec
}

function setText(w, text) { if (w) w.setProperty(prop.TEXT, text) }
function show(w, visible) { if (w) w.setProperty(prop.VISIBLE, visible) }

function pendingLine() {
  const n = listPending().length
  const free = freeBytes()
  const freeTxt = free >= 0 ? '  ·  ' + Math.floor(free / 1048576) + ' MB free' : ''
  return n + ' waiting to sync' + freeTxt
}

function ensureMic() {
  const perm = 'device:os.mic'
  try {
    const r = queryPermission({ permissions: [perm] })
    if (r && r[0] === 2) return Promise.resolve()
  } catch (e) { return Promise.resolve() }
  return new Promise((resolve, reject) => {
    requestPermission({
      permissions: [perm],
      callback: (r) => (r && r[0] === 2 ? resolve() : reject(new Error('Microphone permission denied'))),
    })
  })
}

function startRecording() {
  if (s.recording || s.syncing) return
  const free = freeBytes()
  if (free >= 0 && free < MIN_FREE_BYTES) {
    setText(s.ui.big, 'Full')
    setText(s.ui.status, 'Storage full - sync first')
    showIdle()
    return
  }
  ensureDir()
  const t = clock.now()
  s.rid = 'tb-' + t.utcMs
  s.meta = { v: 1, rid: s.rid, source: 'bip6', app: APP_VERSION,
    utcMs: t.utcMs, local: t.local, tzMin: t.tzMin, dateNow: t.dateNow }
  writeMeta(s.rid, s.meta)
  try {
    s.recorder = create(id.RECORDER)
    s.recorder.setFormat(codec.OPUS, { target_file: recorderTarget(s.rid) })
    s.recorder.start()
  } catch (e) {
    console.log('[tb] recorder start failed', e)
    removeRecording(s.rid)
    s.recorder = null
    setText(s.ui.big, 'Error')
    setText(s.ui.status, 'Mic failed: ' + String(e).slice(0, 40))
    showIdle()
    return
  }
  s.recording = true
  s.startedAt = Date.now()
  try { setPageBrightTime({ brightTime: MAX_RECORD_MS }) } catch (e) { /* optional */ }
  try { pauseDropWristScreenOff({ duration: MAX_RECORD_MS }) } catch (e) { /* optional */ }
  setText(s.ui.big, '0:00')
  setText(s.ui.status, '● Recording')
  showRecording()
  s.ticker = setInterval(() => {
    const el = Date.now() - s.startedAt
    setText(s.ui.big, fmt(el))
    if (el >= MAX_RECORD_MS) stopRecording()
  }, 1000)
}

function stopRecording(discard) {
  if (!s.recording) return
  s.recording = false
  if (s.ticker) { clearInterval(s.ticker); s.ticker = null }
  try { s.recorder.stop() } catch (e) { console.log('[tb] recorder stop failed', e) }
  s.recorder = null
  const t = clock.now()
  if (discard) {
    removeRecording(s.rid)
  } else {
    s.meta.endUtcMs = t.utcMs
    s.meta.durMs = Date.now() - s.startedAt
    writeMeta(s.rid, s.meta)
  }
  try { resetPageBrightTime() } catch (e) { /* optional */ }
  setText(s.ui.big, discard ? 'Discarded' : 'Saved')
  setText(s.ui.status, pendingLine())
  showIdle()
}

function sync(page) {
  if (s.recording || s.syncing) return
  s.syncing = true
  setText(s.ui.big, 'Sync')
  showBusy()
  syncAll(page.request.bind(page), (msg) => setText(s.ui.status, msg))
    .then((r) => {
      if (r.error) {
        setText(s.ui.big, r.sent ? 'Partly' : 'Not sent')
        setText(s.ui.status, r.error + ' (' + r.left + ' kept)')
      } else {
        setText(s.ui.big, r.sent ? 'Synced' : 'Nothing')
        setText(s.ui.status, r.sent ? r.sent + ' sent · all safe on Mac' : 'Nothing to sync')
      }
    })
    .catch((e) => {
      setText(s.ui.big, 'Error')
      setText(s.ui.status, String(e).slice(0, 60))
    })
    .then(() => {
      s.syncing = false
      showIdle()
    })
}

function showRecording() {
  show(s.ui.stop, true); show(s.ui.discard, true); show(s.ui.record, false); show(s.ui.sync, false)
}
function showIdle() {
  show(s.ui.stop, false); show(s.ui.discard, false); show(s.ui.record, true); show(s.ui.sync, true)
  if (s.ui.sync) s.ui.sync.setProperty(prop.TEXT, 'Sync (' + listPending().length + ')')
}
function showBusy() {
  show(s.ui.stop, false); show(s.ui.discard, false); show(s.ui.record, false); show(s.ui.sync, false)
}

function button(x, y, w, h, text, color, down, size, fn) {
  return createWidget(widget.BUTTON, {
    x, y, w, h, radius: Math.floor(h / 2), normal_color: color, press_color: down,
    text, text_size: size, color: C.text, click_func: fn,
  })
}

Page(BasePage({
  build() {
    createWidget(widget.FILL_RECT, { x: 0, y: 0, w: W, h: 450, color: C.bg })
    s.ui.big = createWidget(widget.TEXT, {
      x: 0, y: 70, w: W, h: 110, text: '…', text_size: 84, color: C.text,
      align_h: align.CENTER_H, align_v: align.CENTER_V,
    })
    s.ui.status = createWidget(widget.TEXT, {
      x: 20, y: 185, w: W - 40, h: 60, text: '', text_size: 22, color: C.dim,
      align_h: align.CENTER_H, align_v: align.CENTER_V, text_style: text_style.WRAP,
    })
    s.ui.stop = button(45, 265, 300, 110, 'STOP', C.red, C.redDown, 40, () => stopRecording(false))
    s.ui.discard = button(120, 385, 150, 44, 'Discard', C.grey, C.greyDown, 20, () => stopRecording(true))
    s.ui.record = button(45, 265, 140, 110, 'Record', C.red, C.redDown, 28, () => startRecording())
    s.ui.sync = button(205, 265, 140, 110, 'Sync', C.blue, C.blueDown, 28, () => sync(this))
    showBusy()

    // Physical button stops (and keeps) a recording instead of leaving the app.
    try {
      onKey({
        callback: (key, keyEvent) => {
          if (s.recording && keyEvent === KEY_EVENT_CLICK) {
            stopRecording(false)
            return true
          }
          return false
        },
      })
    } catch (e) { console.log('[tb] onKey unavailable', e) }

    ensureMic().then(startRecording).catch((e) => {
      setText(s.ui.big, 'No mic')
      setText(s.ui.status, String(e.message || e))
      showIdle()
    })
  },

  onDestroy() {
    // Leaving the app (button, swipe, screen timeout) still saves the recording.
    if (s.recording) stopRecording(false)
    try { offKey() } catch (e) { /* ignore */ }
  },
}))
