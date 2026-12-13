export const setTimeout = (fn, ms) => globalThis.setTimeout(fn, Math.min(ms, 20))
export const clearTimeout = (t) => globalThis.clearTimeout(t)
