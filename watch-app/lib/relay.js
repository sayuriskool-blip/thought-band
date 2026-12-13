// Watch -> phone (Zepp app Side Service) -> Mac.
// The Side Service is a deliberately dumb relay: every request carries the Mac URLs,
// path, token and fields, so changing the server never requires changing phone-side code
// (on iOS a reinstalled preview build can keep running the first side service it got).
//
// Frame sent over Bluetooth: [uint32 LE header length][ASCII JSON header][raw payload bytes]
import { SERVER_URLS, TOKEN } from '../secrets'

export const PROTOCOL = 1

function encodeFrame(header, payload) {
  const json = JSON.stringify(header)
  const plen = payload ? payload.byteLength : 0
  const out = new Uint8Array(4 + json.length + plen)
  out[0] = json.length & 0xff
  out[1] = (json.length >> 8) & 0xff
  out[2] = (json.length >> 16) & 0xff
  out[3] = (json.length >> 24) & 0xff
  for (let i = 0; i < json.length; i++) {
    const c = json.charCodeAt(i)
    if (c > 127) throw new Error('NON_ASCII_HEADER')
    out[4 + i] = c
  }
  if (plen) out.set(new Uint8Array(payload), 4 + json.length)
  return out.buffer
}

// Returns {ok, status, body, error}. Never throws for HTTP-level failures;
// throws (with .code from ZML) when the phone itself cannot be reached.
export function relay(request, path, fields, payload, method) {
  const header = { v: PROTOCOL, u: SERVER_URLS, p: path, t: TOKEN, m: method || 'POST', f: fields || {} }
  return request(encodeFrame(header, payload), { timeout: 45000 })
}

export function ping(request) {
  return request(encodeFrame({ v: PROTOCOL, op: 'ping' }), { timeout: 15000 })
}

// Human-readable reason for a failed relay call, for the watch screen.
export function describeError(e) {
  const code = e && (e.code !== undefined ? e.code : e.errCode)
  const msg = (e && (e.message || e.reason)) || String(e)
  if (code === 2 || /ble disconnect/i.test(msg)) return 'Phone not connected'
  if (code === 3 || /side service/i.test(msg)) return 'Open the Zepp app on your phone'
  if (code === 1 || /timeout/i.test(msg)) return 'Phone not responding'
  return msg.slice(0, 60)
}
