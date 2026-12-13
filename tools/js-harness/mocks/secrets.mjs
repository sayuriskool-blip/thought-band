// First URL is dead on purpose: proves the phone relay falls back to the next one.
export const SERVER_URLS = ['http://127.0.0.1:9', process.env.HARNESS_URL]
export const TOKEN = process.env.HARNESS_TOKEN
