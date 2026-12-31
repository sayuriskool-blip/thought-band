// Repairs for confirmed bugs in @zeppos/zml 0.0.43. Newer versions are not a way out yet:
// 0.0.50 does not compile with the current Zepp build tool (zml issue 15).
// Details: https://github.com/zepp-health/zml/issues/13
//   1. ble.send() is documented to return nothing, but ZML treats "nothing" as a failure.
//   2. When Bluetooth drops, waiting requests are forgotten instead of failed, so a sync would
//      sit still until its timeout.
//   3. An answer arriving after its timeout throws inside the Bluetooth callback.
//   4. A failed handshake is also raised a second time as an unhandled error.
export function fixMessaging(messaging) {
  const t = messaging && messaging.transport
  if (!t || !t.ble || !t.handlers) return false

  t.sendMsg = (buf) => {
    const r = t.ble.send(buf.buffer, buf.byteLength)
    if (r === false || r < 0) throw new Error('send message error')
  }

  const waiting = t.handlers
  const clear = waiting.clear.bind(waiting)
  const failAll = () => {
    const tasks = []
    waiting.forEach((h) => tasks.push(h.task))
    clear()
    tasks.forEach((task) => {
      const e = new Error('ble disconnect')
      e.code = 2
      task.reject(e)
    })
  }
  // Not enumerable: ZML walks Object.entries() of this Map and would trip over it.
  Object.defineProperty(waiting, 'clear', { value: failAll })

  const fork = t.fork.bind(t)
  t.fork = (ms) => {
    const shaking = fork(ms)
    if (shaking) shaking.catch(() => {})
    return shaking
  }

  const onResponse = t.onResponse.bind(t)
  t.onResponse = (res) => { if (waiting.has(res.traceId)) onResponse(res) }
  return true
}
