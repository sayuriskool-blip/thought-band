// Watch -> phone (Zepp app Side Service) -> Mac.
// The Side Service is a deliberately dumb relay: every request carries the Mac URLs,
// path, token and fields, so changing the server never requires changing phone-side code
// (on iOS a reinstalled preview build can keep running the first side service it got).
//
// Frame sent over Bluetooth: [uint32 LE header length][ASCII JSON header][raw payload bytes]
import { SERVER_URLS, TOKEN } from '../secrets'

export const PROTOCOL = 1
// Relay version this build was made for (SIDE_VERSION in app-side/index.js).
export const EXPECTED_SIDE = 2
// The phone must answer, even with "all URLs failed", before the watch gives up on it.
export const WATCH_TIMEOUT_MS = 45000
export const PHONE_BUDGET_MS = 36000

function encodeFrame(header, payload) {
  const json = JSON.stringify(header).replace(/[\u0080-\uffff]/g,
    (c) => '\\u' + ('0000' + c.charCodeAt(0).toString(16)).slice(-4))
  const plen = payload ? payload.byteLength : 0
  const out = new Uint8Array(4 + json.length + plen)
  out[0] = json.length & 0xff
  out[1] = (json.length >> 8) & 0xff
  out[2] = (json.length >> 16) & 0xff
  out[3] = (json.length >> 24) & 0xff
  for (let i = 0; i < json.length; i++) out[4 + i] = json.charCodeAt(i)
  if (plen) out.set(new Uint8Array(payload), 4 + json.length)
  // Must be a Buffer: ZML 0.0.43 takes a bare ArrayBuffer for a plain object, wraps it as
  // {jsonrpc: ...} and drops every byte.
  return Buffer.from(out.buffer)
}

// Resolves to {ok, status, body, error}. Never throws for HTTP-level failures;
// throws (with .code from ZML) when the phone itself cannot be reached.
export function relay(request, path, fields, payload, method) {
  const header = { v: PROTOCOL, u: SERVER_URLS, p: path, t: TOKEN, m: method || 'POST',
    b: PHONE_BUDGET_MS, f: fields || {} }
  return request(encodeFrame(header, payload), { timeout: WATCH_TIMEOUT_MS })
}

export function ping(request) {
  return request(encodeFrame({ v: PROTOCOL, op: 'ping' }), { timeout: 15000 })
}

// Human-readable reason for a failed relay call, for the watch screen.
// ZML codes: 1 handshake timeout, 2 Bluetooth disconnected, 3 no side service, 4 request timeout.
export function describeError(e) {
  const code = e && (e.code !== undefined ? e.code : e.errCode)
  const msg = (e && (e.message || e.reason)) || String(e)
  if (code === 2 || /ble disconnect/i.test(msg)) return 'Phone not connected'
  if (code === 1 || code === 3 || code === 4 || /side service|timeout/i.test(msg)) {
    return 'Close and reopen the Zepp app on your phone'
  }
  return msg.slice(0, 60)
}
