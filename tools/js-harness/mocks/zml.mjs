// The Bluetooth messaging library. When watch-app/node_modules is installed this is the real
// @zeppos/zml, both ends, joined by a pretend Bluetooth link; otherwise a small stand-in with the
// same treatment of request bodies.
import fs from 'node:fs'
import { fileURLToPath } from 'node:url'

const dist = (f) => fileURLToPath(new URL('../../../watch-app/node_modules/@zeppos/zml/dist/' + f, import.meta.url))
export const isReal = !process.env.HARNESS_SIMPLE_ZML && fs.existsSync(dist('zml-app.js'))

// link.toPhone / link.toWatch: return false to lose that message. sendReturns: what ble.send gives back.
export const link = { up: true, sendReturns: undefined, sidePort: 77, listeners: [], shakes: 0,
  toPhone: () => true, toWatch: () => true,
  deliver: (b) => watchReceive(0, frame(4, b)),
  drop() { link.up = false; link.listeners.forEach((fn) => fn(false)) } }

let watchReceive = null
let phoneReceive = null
const bytes = (ab) => Buffer.from(ab.slice(0))
const frame = (type, payload) => {
  const h = Buffer.alloc(16)
  h[0] = 1; h[1] = 1; h.writeUInt16LE(type, 2); h.writeUInt16LE(20, 4); h.writeUInt16LE(link.sidePort, 6)
  const b = Buffer.concat([h, payload])
  return b.buffer.slice(b.byteOffset, b.byteOffset + b.length)
}
const ble = {
  addListener: (fn) => link.listeners.push(fn),
  createConnect: (fn) => { watchReceive = fn },
  disConnect() {},
  connectStatus: () => link.up,
  send(ab) {
    const b = bytes(ab)
    const type = b.readUInt16LE(2)
    setImmediate(() => {
      if (!link.up) return
      if (type === 1) { link.shakes++; watchReceive(0, frame(1, Buffer.from([0]))) }
      else if (type === 4 && link.toPhone(b)) phoneReceive(b.buffer.slice(b.byteOffset + 16, b.byteOffset + b.length))
    })
    return link.sendReturns
  },
}
const peerSocket = {
  addListener: (_e, fn) => { phoneReceive = fn },
  send(ab) {
    const b = bytes(ab)
    setImmediate(() => { if (link.up && link.toWatch(b)) watchReceive(0, frame(4, b)) })
  },
}

const quiet = { log() {}, info() {}, warn() {}, error() {}, debug() {} }
const Logger = { getLogger: () => ({ ...quiet }) }
class EventBus {
  constructor() { this.map = new Map() }
  on(e, f) { this.map.set(e, [...(this.map.get(e) || []), f]) }
  off(e, f) { if (!e) return; this.map.set(e, f ? (this.map.get(e) || []).filter((x) => x !== f) : []) }
  emit(e, ...a) { (this.map.get(e) || []).forEach((f) => f(...a)) }
}
const bus = new Map()
const watchModules = {
  '@zos/utils': { log: Logger, EventBus, px: (x) => x },
  // ZML's own waits (5 s handshake, 45 s request) run 50 times faster here.
  '@zos/timer': { setTimeout: (f, ms) => setTimeout(f, ms / 50), clearTimeout },
  '@zos/ble': ble,
  '@zos/ble/TransferFile': class { inbox = { on() {}, off() {} }; outbox = {} },
  '@zos/app': { getPackageInfo: () => ({ appId: 1 }), onMessage: (k, f) => bus.set(k, f), offMessage: (k) => bus.delete(k),
    postMessage: (k, v) => { const f = bus.get(k); if (f) f(k, v) } },
}
let theApp = null
export const setApp = (options) => { theApp = { _options: options, port2: link.sidePort } }
const getApp = () => theApp

function loadReal(file, scope) {
  const src = fs.readFileSync(dist(file), 'utf8').replace(/export\s*\{([^}]*)\};?\s*$/,
    (_, names) => 'return {' + names.split(',').map((n) => { const [a, b] = n.trim().split(/\s+as\s+/); return b + ':' + a }).join(',') + '}')
  return new Function(...Object.keys(scope), src)(...Object.values(scope))
}

let BaseApp, BasePage, BaseSideService
if (isReal) {
  const watch = { __$$R$$__: (m) => watchModules[m] || {}, getApp,
    __$$app$$__: { __globals__: { __scopedGlobals__: {} } }, __$$module$$__: { id: 1 } };
  globalThis.getApp = () => ({ port2: link.sidePort });
  ({ BaseApp } = loadReal('zml-app.js', watch));
  ({ BasePage } = loadReal('zml-page.js', watch));
  ({ BaseSideService } = loadReal('zml-side.js', {
    messaging: { peerSocket }, Logger, transferFile: { inbox: { on() {}, off() {} }, outbox: {} },
    sideService: { appInfo: { app: { appName: 'tb' } }, launchReasons: {} },
    settings: { settingsStorage: { addListener() {}, removeListener() {}, getItem() {}, setItem() {} } },
  }))
} else {
  let side = null
  BaseSideService = (o) => (side = o)
  BaseApp = (o) => o
  // Like ZML 0.0.43: a bare ArrayBuffer counts as a plain object and loses its bytes.
  BasePage = (o) => ({ ...o, request: (data) => new Promise((resolve, reject) => {
    if (!link.up) return reject(Object.assign(new Error('ble disconnect'), { code: 2 }))
    if (!Buffer.isBuffer(data)) data = Buffer.from('{"jsonrpc":"hmrpcv1"}')
    side.onRequest(data.buffer.slice(data.byteOffset, data.byteOffset + data.length),
      (e, r) => (e ? reject(e) : resolve(JSON.parse(JSON.stringify(r)))))
  }) })
}
export { BaseApp, BasePage, BaseSideService }
