// Phone-side relay, runs inside the Zepp app. Kept minimal and generic on purpose:
// the watch sends the target URLs, path, token and fields with every request, so this
// file should never need to change (see lib/relay.js for why).
import { BaseSideService } from '@zeppos/zml/base-side'

const SIDE_VERSION = 1

function parseFrame(req) {
  const buf = Buffer.from(req)
  const hlen = buf.readUInt32LE(0)
  const header = JSON.parse(buf.slice(4, 4 + hlen).toString('utf-8'))
  return { header, payload: buf.slice(4 + hlen) }
}

function parseBody(body) {
  if (typeof body === 'string') {
    try { return JSON.parse(body) } catch (e) { return { raw: body.slice(0, 200) } }
  }
  return body || {}
}

async function forward(header, payload) {
  const urls = Array.isArray(header.u) ? header.u : [header.u]
  const method = header.m || 'POST'
  const init = {
    method,
    headers: { Authorization: 'Bearer ' + header.t, 'Content-Type': 'application/json' },
    timeout: 30000,
  }
  if (method !== 'GET') {
    const body = Object.assign({}, header.f || {})
    if (payload && payload.length) body.data = payload.toString('base64')
    init.body = JSON.stringify(body)
  }
  let lastError = 'no url'
  for (let i = 0; i < urls.length; i++) {
    try {
      const r = await fetch(Object.assign({ url: urls[i].replace(/\/+$/, '') + header.p }, init))
      const status = r.status || r.statusCode || 0
      const body = parseBody(r.body)
      return { ok: status >= 200 && status < 300 && body.ok !== false, status, body, url: i }
    } catch (e) {
      lastError = (e && e.message) || String(e)
      console.log('[tb-side] fetch failed', urls[i], lastError)
    }
  }
  return { ok: false, error: 'NETWORK', detail: lastError }
}

AppSideService(
  BaseSideService({
    onInit() {
      console.log('[tb-side] relay v' + SIDE_VERSION + ' started')
    },
    onRequest(req, res) {
      let frame
      try {
        frame = parseFrame(req)
      } catch (e) {
        res(null, { ok: false, error: 'BAD_FRAME', detail: String(e) }, { dataType: 'json' })
        return
      }
      if (frame.header.op === 'ping') {
        res(null, { ok: true, side: SIDE_VERSION }, { dataType: 'json' })
        return
      }
      forward(frame.header, frame.payload)
        .then((r) => res(null, r, { dataType: 'json' }))
        .catch((e) => res(null, { ok: false, error: 'RELAY', detail: String(e) }, { dataType: 'json' }))
    },
    onDestroy() {
      console.log('[tb-side] relay stopped')
    },
  }),
)
