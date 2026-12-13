// Capture the recording's wall-clock time on the watch, independent of when it syncs.
import { Time } from '@zos/sensor'

const pad = (n) => (n < 10 ? '0' : '') + n

export function now() {
  const t = new Time()
  const utcMs = t.getTime()
  const y = t.getFullYear()
  const mo = t.getMonth() // 1-12
  const d = t.getDate()
  const h = t.getHours()
  const mi = t.getMinutes()
  const s = t.getSeconds()
  const local = y + '-' + pad(mo) + '-' + pad(d) + 'T' + pad(h) + ':' + pad(mi) + ':' + pad(s)
  // Offset = local wall clock minus UTC, rounded to the nearest 15 minutes.
  let tzMin = Math.round((Date.UTC(y, mo - 1, d, h, mi, s) - utcMs) / 60000 / 15) * 15
  if (!(tzMin >= -14 * 60 && tzMin <= 14 * 60)) tzMin = null
  return { utcMs, local, tzMin, dateNow: Date.now() }
}
