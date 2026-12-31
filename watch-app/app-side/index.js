// Phone-side relay, runs inside the Zepp app. Kept minimal and generic on purpose:
// the watch sends the target URLs, path, token, time limit and fields with every request, so
// this file should never need to change. That matters because on iOS the Zepp app can keep
// running the first version it ever got, even after a new build is installed
// (https://github.com/zepp-health/zeppos-samples/issues/91). If it does change, raise
// SIDE_VERSION and EXPECTED_SIDE in lib/relay.js so the watch can tell.
import { BaseSideService } from '@zeppos/zml/base-side'

const SIDE_VERSION = 2
const DEFAULT_BUDGET_MS = 36000

let lastGoodUrl = null // tried first, so a dead address costs its waiting time only once

function parseFrame(req) {
  const buf = Buffer.from(req)
  const hlen = buf.readUInt32LE(0)
  const header = JSON.parse(buf.slice(4, 4 + hlen).toString('utf-8'))
  return { header, payload: buf.slice(4 + hlen) }
}

// Zepp documents res.body as a JSON string on some phones and an object on others.
function parseBody(body) {
  if (typeof body === 'string') {
    try { return JSON.parse(body) } catch (e) { return { raw: body.slice(0, 200) } }
  }
  return body || {}
}

// Zepp's fetch documents no timeout option and ignores it (zeppos-samples#88).
function withTimeout(promise, ms) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('no answer in ' + ms + ' ms')), ms)
    promise.then(
      (v) => { clearTimeout(timer); resolve(v) },
      (e) => { clearTimeout(timer); reject(e) },
    )
  })
}

async function fetchOne(url, header, init, ms) {
  const base = String(url).replace(/\/+$/, '')
  const r = await withTimeout(Promise.resolve(fetch(Object.assign({ url: base + header.p }, init))), ms)
  const status = (r && (r.status || r.statusCode)) || 0
  const body = parseBody(r && r.body)
  // Every answer of our server has a true/false "ok". Anything else came from something in
  // between (a proxy error page, a Wi-Fi login page) and says nothing about the recording.
  if (typeof body.ok !== 'boolean') throw new Error('not our server, HTTP ' + status)
  return { ok: status >= 200 && status < 300 && body.ok, status, body }
}

async function forward(header, payload) {
  const urls = (Array.isArray(header.u) ? header.u : [header.u]).slice()
  const at = urls.indexOf(lastGoodUrl)
  if (at > 0) urls.unshift(urls.splice(at, 1)[0])
  const method = header.m || 'POST'
  const init = {
    method,
    headers: { Authorization: 'Bearer ' + header.t, 'Content-Type': 'application/json' },
  }
  if (method !== 'GET') {
    const body = Object.assign({}, header.f || {})
    if (payload && payload.length) body.data = payload.toString('base64')
    init.body = JSON.stringify(body)
  }
  // All tries together must end before the watch stops waiting: share what is left.
  const deadline = Date.now() + (header.b || DEFAULT_BUDGET_MS)
  let lastError = 'no url'
  for (let i = 0; i < urls.length; i++) {
    try {
      const share = Math.max(1, Math.floor((deadline - Date.now()) / (urls.length - i)))
      const res = await fetchOne(urls[i], header, init, share)
      lastGoodUrl = urls[i]
      return res
    } catch (e) {
      lastError = (e && e.message) || String(e)
      console.log('[tb-side] fetch failed', urls[i], lastError)
    }
  }
  lastGoodUrl = null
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
