// Watch clock: UTC-8, months 1-12 like Zepp's Time sensor.
export class Time {
  constructor() { this.d = new Date(Date.now() - 8 * 3600e3) }
  getTime() { return this.d.getTime() + 8 * 3600e3 }
  getFullYear() { return this.d.getUTCFullYear() }
  getMonth() { return this.d.getUTCMonth() + 1 }
  getDate() { return this.d.getUTCDate() }
  getHours() { return this.d.getUTCHours() }
  getMinutes() { return this.d.getUTCMinutes() }
  getSeconds() { return this.d.getUTCSeconds() }
}
