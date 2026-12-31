import { knobs } from './knobs.mjs'
export const getDiskInfo = () => ({ total: 128e6, free: knobs.free })
