// Recorder that behaves as Zepp documents it: start/stop return nothing, results come as events,
// and the file is finished some time after stop().
import fs from 'node:fs'
import { knobs } from './knobs.mjs'
import { setTimeout } from './timer.mjs'
import { real } from './fs.mjs'
export const id = { RECORDER: 1 }
export const codec = { OPUS: 1 }
export const recorders = []
export function create() {
  if (knobs.createThrows > 0) { knobs.createThrows--; throw new Error('media not ready') }
  const on = {}
  const r = {
    event: { START: 1, STOP: 2 }, state: { IDLE: 0, PREPARING: 1, STARTING: 2, RECORDING: 3 },
    status: 0, stops: 0,
    addEventListener(e, fn) { on[e] = fn },
    setFormat(_c, o) { r.file = real(o.target_file) },
    start() {
      if (knobs.startResult && knobs.writesFile) fs.writeFileSync(r.file, Buffer.alloc(1000, 7))
      if (knobs.startResult && knobs.status) r.status = 3
      if (knobs.startThrows > 0) { knobs.startThrows--; throw new Error('late failure') }
      if (knobs.startEvents) setTimeout(() => on[1] && on[1](knobs.startResult), 50)
    },
    getStatus: () => r.status,
    end() { // the file is completed, then the STOP event
      if (knobs.writesFile && knobs.tail && fs.existsSync(r.file)) fs.appendFileSync(r.file, Buffer.alloc(knobs.tail, 9))
      r.status = 0
      if (knobs.stopEvents && on[2]) on[2]()
    },
    stop() { r.stops++; if (r.stops === 1) setTimeout(r.end, knobs.stopDelay) },
  }
  recorders.push(r)
  return r
}
