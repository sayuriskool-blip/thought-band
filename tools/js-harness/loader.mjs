// Node module hooks: map Zepp OS imports to mocks and treat watch-app .js files as ESM.
import { pathToFileURL, fileURLToPath } from 'node:url'
import { existsSync } from 'node:fs'
import path from 'node:path'

const here = path.dirname(fileURLToPath(import.meta.url))
const MOCKS = {
  '@zos/fs': 'fs.mjs', '@zos/device': 'device.mjs', '@zos/timer': 'timer.mjs',
  '@zos/sensor': 'sensor.mjs', '@zos/media': 'media.mjs', '@zos/ui': 'ui.mjs', '@zos/app': 'app.mjs',
  '@zos/display': 'display.mjs', '@zos/interaction': 'interaction.mjs',
  '@zeppos/zml/base-side': 'zml.mjs', '@zeppos/zml/base-app': 'zml.mjs', '@zeppos/zml/base-page': 'zml.mjs',
}

export async function resolve(spec, ctx, next) {
  if (MOCKS[spec]) return { url: pathToFileURL(path.join(here, 'mocks', MOCKS[spec])).href, shortCircuit: true }
  if (spec.endsWith('/secrets') || spec === '../secrets') {
    return { url: pathToFileURL(path.join(here, 'mocks', 'secrets.mjs')).href, shortCircuit: true }
  }
  if ((spec.startsWith('./') || spec.startsWith('../')) && ctx.parentURL && !path.extname(spec)) {
    const p = path.join(path.dirname(fileURLToPath(ctx.parentURL)), spec + '.js')
    if (existsSync(p)) return { url: pathToFileURL(p).href, shortCircuit: true }
  }
  return next(spec, ctx)
}

export async function load(url, ctx, next) {
  if (url.includes('/watch-app/') && url.endsWith('.js')) return next(url, { ...ctx, format: 'module' })
  return next(url, ctx)
}
