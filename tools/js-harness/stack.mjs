// Puts the whole chain together: watch app.js + page messaging <-> Bluetooth <-> phone relay.
import fs from 'node:fs'
import path from 'node:path'
import { setApp, link, isReal, BasePage } from './mocks/zml.mjs'
import { real } from './mocks/fs.mjs'

export { link, isReal }
export const zml = isReal ? 'real' : 'stand-in'

let side = null
globalThis.AppSideService = (svc) => { side = svc }
await import('../../watch-app/app-side/index.js')
side.onInit()
export const phone = side

globalThis.App = (options) => { setApp(options); options.onCreate() }
await import('../../watch-app/app.js')
const page = BasePage({})
page.onInit && page.onInit()
export const request = page.request.bind(page)

// Marked as finished by the recorder unless closed is false.
export function put(rid, data, meta, closed = true) {
  fs.mkdirSync(real('tb'), { recursive: true })
  fs.writeFileSync(real('tb/' + rid + '.opus'), data)
  if (meta) fs.writeFileSync(real('tb/' + rid + '.json'), typeof meta === 'string' ? meta : JSON.stringify(meta))
  if (closed) close(rid)
}
export const close = (rid) => fs.writeFileSync(real('tb/' + rid + '.closed.json'),
  JSON.stringify({ size: fs.statSync(real('tb/' + rid + '.opus')).size }))
export const has = (name) => fs.existsSync(real('tb/' + name))
export const sample = (n, seed = 1) => {
  const b = Buffer.alloc(n)
  let x = seed
  for (let i = 0; i < n; i++) { x = (x * 1103515245 + 12345) >>> 0; b[i] = x >>> 16 }
  return b
}
export const wipe = () => fs.rmSync(real('tb'), { recursive: true, force: true })
export const file = (name) => path.join(real('tb'), name)
