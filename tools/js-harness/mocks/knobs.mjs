// Shared switches: tests change these to make the pretend watch misbehave.
export const knobs = {
  virtualTime: false,
  free: 100e6,
  stat: null, // (path) => size | undefined | throws; null = the real file
  read: null, // (path) => throws to make a file unreadable
  query: [2], request: { returns: 2, callback: null },
  // recorder behaviour
  createThrows: 0, startThrows: 0, startResult: true, startEvents: true, stopEvents: true, stopDelay: 100,
  tail: 0, writesFile: true, status: true,
}
