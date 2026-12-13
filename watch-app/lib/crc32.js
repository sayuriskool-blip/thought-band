// Incremental CRC-32 (IEEE, same as Python zlib.crc32) so the Mac can verify the bytes.
let TABLE = null

function table() {
  if (TABLE) return TABLE
  TABLE = new Uint32Array(256)
  for (let n = 0; n < 256; n++) {
    let c = n
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
    TABLE[n] = c >>> 0
  }
  return TABLE
}

export function crc32Update(crc, arrayBuffer) {
  const t = table()
  const bytes = new Uint8Array(arrayBuffer)
  let c = (crc ^ 0xffffffff) >>> 0
  for (let i = 0; i < bytes.length; i++) c = t[(c ^ bytes[i]) & 0xff] ^ (c >>> 8)
  return (c ^ 0xffffffff) >>> 0
}
