// Real timers with waits cut short, or a hand-driven clock when knobs.virtualTime is on.
import { knobs } from './knobs.mjs'
let clock = Date.UTC(2026, 11, 12, 23, 5, 0)
let seq = 1
const jobs = new Map()
const realNow = Date.now
Date.now = () => (knobs.virtualTime ? clock : realNow())

export const setTimeout = (fn, ms) => {
  if (!knobs.virtualTime) return globalThis.setTimeout(fn, Math.min(ms, 20))
  jobs.set(++seq, { at: clock + ms, fn }); return seq
}
export const clearTimeout = (t) => { if (!jobs.delete(t)) globalThis.clearTimeout(t) }
export const setInterval = (fn, ms) => { jobs.set(++seq, { at: clock + ms, fn, every: ms }); return seq }
export const clearInterval = (t) => { jobs.delete(t) }

const settle = () => new Promise((r) => globalThis.setImmediate(r))
export async function advance(ms) {
  const end = clock + ms
  await settle()
  for (;;) {
    let next = null
    for (const [id, j] of jobs) if (j.at <= end && (!next || j.at < next.j.at)) next = { id, j }
    if (!next) break
    clock = Math.max(clock, next.j.at)
    if (next.j.every) next.j.at += next.j.every
    else jobs.delete(next.id)
    next.j.fn()
    await settle()
  }
  clock = end
  await settle()
}
