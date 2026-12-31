export const KEY_EVENT_CLICK = 1
export const keys = { callback: null }
export const onKey = ({ callback }) => { keys.callback = callback }
export const offKey = () => { keys.callback = null }
