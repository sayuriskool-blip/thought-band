export const awake = { bright: 0, wrist: 0, palm: 0 }
export const setPageBrightTime = ({ brightTime }) => { awake.bright = brightTime; return 0 }
export const resetPageBrightTime = () => { awake.bright = 0; return 0 }
export const pauseDropWristScreenOff = ({ duration }) => { awake.wrist = duration; return 0 }
export const resetDropWristScreenOff = () => { awake.wrist = 0; return 0 }
export const pausePalmScreenOff = ({ duration }) => { awake.palm = duration; return 0 }
export const resetPalmScreenOff = () => { awake.palm = 0; return 0 }
