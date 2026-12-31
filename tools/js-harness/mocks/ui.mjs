export const widget = { TEXT: 'TEXT', BUTTON: 'BUTTON', FILL_RECT: 'FILL_RECT' }
export const align = { CENTER_H: 1, CENTER_V: 2 }
export const text_style = { WRAP: 1 }
export const prop = { TEXT: 'text', VISIBLE: 'visible', MORE: 'more' }
export const widgets = []
export let updates = 0
export function createWidget(type, opts) {
  const w = { type, ...opts, visible: true, label: opts.text, log: [] }
  w.setProperty = (k, v) => {
    updates++
    w.log.push([k, v])
    if (k === 'more') {
      if (type === 'BUTTON') for (const n of ['x', 'y', 'w', 'h']) if (typeof v[n] !== 'number') throw new Error('BUTTON needs ' + n)
      Object.assign(w, v)
    } else w[k] = v
  }
  widgets.push(w)
  return w
}
