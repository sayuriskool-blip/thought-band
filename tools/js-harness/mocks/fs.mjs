// @zos/fs backed by a real folder (HARNESS_DATA) standing in for the app's /data.
import fs from 'node:fs'
import path from 'node:path'
import { knobs } from './knobs.mjs'
const root = () => process.env.HARNESS_DATA
export const real = (x) => path.join(root(), x.replace(/^data:\/\//, ''))
const p = real
export const O_RDONLY = 0
export const mkdirSync = ({ path: x }) => fs.mkdirSync(p(x), { recursive: true })
export const readdirSync = ({ path: x }) => (fs.existsSync(p(x)) ? fs.readdirSync(p(x)) : undefined)
export const rmSync = ({ path: x }) => fs.rmSync(p(x))
export const statSync = ({ path: x }) => {
  const size = knobs.stat ? knobs.stat(x) : null
  if (typeof size === 'number') return { size }
  if (size === undefined) return undefined
  return fs.existsSync(p(x)) ? { size: fs.statSync(p(x)).size } : undefined
}
export const writeFileSync = ({ path: x, data }) => fs.writeFileSync(p(x), data)
export const readFileSync = ({ path: x, options }) => {
  if (!fs.existsSync(p(x))) return undefined
  const b = fs.readFileSync(p(x))
  return options && options.encoding ? b.toString('utf8') : b.buffer.slice(b.byteOffset, b.byteOffset + b.length)
}
export const openSync = ({ path: x }) => { if (knobs.read) knobs.read(x); return fs.openSync(p(x), 'r') }
export const readSync = ({ fd, buffer, options }) =>
  fs.readSync(fd, new Uint8Array(buffer), options.offset || 0, options.length, options.position)
export const closeSync = ({ fd }) => fs.closeSync(fd)
