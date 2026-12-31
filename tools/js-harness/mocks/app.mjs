import { knobs } from './knobs.mjs'
export const queryPermission = () => knobs.query
export const requestPermission = ({ callback }) => { knobs.request.callback = callback; return knobs.request.returns }
