// One recording with the Zepp OS media recorder.
// start() and stop() return nothing: whether they worked is only reported through the START
// and STOP events and getStatus(), and the file is finished in the background after stop().
import { create, id, codec } from '@zos/media'
import { setTimeout } from '@zos/timer'

const POLL_MS = 250
const MIN_WAIT_MS = 750
const NO_EVENT_WAIT_MS = 2000 // if this watch never sends STOP
const MAX_WAIT_MS = 10000

// Holding on to unfinished recorders keeps their STOP event coming after the page has moved on.
const unfinished = []

export function openRecorder(target, { onStarted, onFailed, onStopped }) {
  const rec = create(id.RECORDER)
  let stopped = false
  let live = false // events are passed on only once the caller has the recorder in hand
  let refused = false

  const listen = (name, fn) => {
    try { rec.addEventListener(rec.event[name], fn) } catch (e) { console.log('[tb] no event', name, e) }
  }

  const isRecording = () => {
    try { return rec.state !== undefined && rec.getStatus() === rec.state.RECORDING } catch (e) { return false }
  }

  listen('START', (ok) => {
    const bad = ok === false && !isRecording()
    if (!live) refused = bad
    else if (bad) onFailed()
    else if (ok) onStarted()
  })
  listen('STOP', () => {
    stopped = true
    const at = unfinished.indexOf(rec)
    if (at >= 0) unfinished.splice(at, 1)
    if (live) onStopped()
  })

  const stop = () => {
    for (let i = 0; i < 2; i++) {
      try { rec.stop(); return } catch (e) { console.log('[tb] recorder stop failed', e) }
    }
  }

  try {
    rec.setFormat(codec.OPUS, { target_file: target })
    rec.start()
    if (refused) throw new Error('recorder refused')
  } catch (e) {
    stop() // it may have started all the same, and nobody else could stop it
    throw e
  }
  unfinished.push(rec)
  live = true

  return {
    isRecording,
    stop,
    ended: () => stopped && !isRecording(),

    // Calls done(closed) once the file has stopped growing. closed is false when the recorder
    // still looks busy after MAX_WAIT_MS.
    whenClosed(sizeNow, done) {
      let waited = 0
      let last = sizeNow()
      const poll = () => {
        waited += POLL_MS
        const size = sizeNow()
        const steady = size === last && !isRecording()
        last = size
        if (steady && waited >= (stopped ? MIN_WAIT_MS : NO_EVENT_WAIT_MS)) done(true)
        else if (waited >= MAX_WAIT_MS) done(false)
        else setTimeout(poll, POLL_MS)
      }
      setTimeout(poll, POLL_MS)
    },
  }
}
