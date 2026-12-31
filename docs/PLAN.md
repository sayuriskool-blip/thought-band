# Thought Band — implementation plan and verification status

Last updated 2026-12-31.

## Architecture (chosen)

```
Amazfit Bip 6 (custom Zepp OS app)          iPhone (Zepp app)                  Always-on computer (Windows PC or Mac)
 open app -> records immediately             Side Service = dumb relay          tb.py serve (background service)
 stop -> tb/<rid>.opus + <rid>.json  --BLE-->  frame -> HTTPS/HTTP JSON  -------> stage chunks, verify size+CRC
 tap Sync -> 12 KB chunks, oldest first                                           commit (on disk) -> ACK
 delete only after ACK(rid, bytes)   <--------------------------------------------  worker: Zepp Opus -> Ogg
                                                                                    -> Whisper, on its own GPU or Groq
                                                                                    -> journal/entries/<day>/<rid>.json
                                                                                    -> optional git push (GitHub)
                                                                                    -> /v1/entries API + web timeline
                                                                                           |
                                                                    future iPhone journaling app reads here
```

**Home: a Windows PC that is always on, with an NVIDIA GPU.** The MacBook sleeps when its lid is closed, so it cannot
receive or transcribe then. The server still supports macOS. Transcribing on the PC keeps health audio off third-party
servers; Groq remains the default for setups without such a GPU.

Why a custom watch app instead of the two existing ones:

| | Voice Ideas (lefred/bip6-ideas) | DuDu (danielemarsico/amazfit_audio_recorder) | Thought Band (this repo) |
|---|---|---|---|
| License | none in repo, so code can't be reused | MIT | MIT, borrows DuDu's approach |
| Starts recording on open | no (tap Record) | yes | yes |
| Max length | until stop | 5–60 s setting | 30 min cap, until stop |
| Offline queue | kept only if upload fails; resend hidden behind a double-tap on the logo | yes, list + SYNC | yes, Sync button, oldest first |
| Delete only after server confirms | yes | yes (after HTTP 2xx) | yes, and only if the server echoes the same id and byte count, and the file has not changed since |
| Timestamp | UTC ms in the filename | local time, no timezone | UTC ms + local time + timezone offset, start and end |
| Transfer | 2 KB base64 JSON chunks | whole file in one message | 12 KB binary chunks, resumes where it stopped, CRC32 checked |
| Duplicate protection | none | none | idempotent commit by recording id; same-audio detection |
| Server | email via whisper.cpp | Cloudflare Worker + Todoist | your own computer, local or Groq Whisper, JSON journal |
| Phone code that has to change when the server changes | yes (URL in settings) | yes | no: generic relay (see iOS risk 2) |

The server also accepts DuDu's upload format at `POST /upload`. If the custom app ever can't be installed, DuDu (if
you can get it onto the watch) can point its Upload URL at `<server>/upload` with the upload token as its key. The internet-facing port does not serve this path. That's a
fallback with its 60-second limit.

## Verification status

### Verified without the watch

On a Mac, with the first version (2026-12-13, not repeated since):

- Bip 6 platform facts from Zepp's device list: Zepp OS 5.0, API_LEVEL 4.2, 390×450 square screen.
- The watch app compiled with Zepp's official toolchain (zeus 1.10.3, QJSC bytecode for all three Bip 6 variants).
- Zepp recorder format → Ogg Opus: decodes in CoreAudio, with correct durations.
- The server ran as a LaunchAgent and accepted a simulated upload over the LAN name.

On Windows 11, with the current version, by automated tests:

- Storing: ids and times cannot lead outside the data folder; nothing is confirmed unless its audio is on disk and
  intact; empty files are refused; crashes at each step, a lost database, damaged files and a full disk are recovered from.
- Transcribing: temporary problems are retried without end, a bad key pauses the queue, one bad recording never blocks
  the others, and new recordings go in order of arrival.
- Upload-only port: 404 for the journal with any token, limits on size, length, daily and total use, unfinished uploads,
  connections, threads and requests without the token. Real uploads get through floods of idle connections and wrong tokens.
- The watch's real page, recorder, sync and relay code in Node, with Zepp's device APIs mocked, the real ZML messaging
  library, and the real server: lost acknowledgements, resume, files still being written, slow or silent recorder
  events, double taps, denied microphone, full storage, unreachable server.

On Windows 11, by hand, with computer-generated speech:

- End to end over HTTP with the simulator, killing the server during an upload and during a transcription.
- Local transcription on an RTX 4090: 28 to 30 minutes of audio in 2 to 3 minutes, about 4 to 5 GB of GPU memory, given back
  after a minute of rest. Differences from the script were number formatting ("40" for "forty"), and in one long recording a
  sentence spoken twice in a row was written once; `speech_without_text` pointed to it. A sentence 35 dB or more quieter
  than its neighbours is left out of the text, and reported. Silence and noise gave no invented words. Real speech from the
  watch microphone will be harder.
- The background service, under a test name: starts without administrator rights or a window, and came back 51 seconds
  after being killed.

### Reported by others but not verified by me

- Recording to a file with `@zos/media` RECORDER + OPUS on a Bip 6: both open-source apps do it and report that it works.
- Watch → Side Service → HTTP POST: both apps do it. Voice Ideas reports that `TransferFile` was unreliable on the Bip 6, so
  this app uses ZML messaging, as DuDu does. It carries repairs for confirmed bugs in ZML 0.0.43
  (`watch-app/lib/messaging-fixes.js`), one of which would have made every sync fail.
- Groq Whisper accepts Ogg/Opus; Groq's docs list `ogg`, 25 MB per file, and 1,800 seconds of audio per hour on the free tier. The pricing is about $0.111 per audio hour (large-v3) or
  $0.04 per audio hour (turbo), pay as you go, and there's a free tier with daily limits. There is no subscription.

### Needs the physical watch and phone

| # | Test | What to look for |
|---|---|---|
| 1 | Install with `zeus preview --local` + QR in Zepp Developer Mode | The app appears and opens on the watch |
| 2 | Open the app | It records at once; the mic permission prompt (if any) works; "● Recording" appears |
| 3 | Stop | "Saved" within seconds. "Sync in 2 min" every time means this firmware does not send the STOP event |
| 4 | Record for 3+ minutes, with the wrist down / a palm on the screen | The timer keeps going, and the duration on the computer matches |
| 5 | Record for the full 30 minutes | It stops by itself, saves, and syncs |
| 6 | Press the physical button while recording; a call or alarm during one | The recording is kept |
| 7 | Check the timestamps | `recorded_at_local` and `tz_offset_min` match the watch clock |
| 8 | Watch storage | "MB free" on screen; bytes per minute → hours of capacity |
| 9 | Sync with iPhone unlocked, Zepp in the foreground | Everything arrives, and the watch says "all safe on Mac"; note the time per MB |
| 10 | Interrupt a sync (walk away, leave the app), then sync again | It continues, and there are no duplicates |
| 11 | Sync with iPhone **locked**, Zepp in the background | **Unknown — the key iOS question** |
| 12 | Sync after Zepp was force-quit | Expected: "Close and reopen the Zepp app on your phone"; files kept |
| 13 | Sync through the public HTTPS address, at home and away | Works from Zepp on iOS |
| 14 | Install a second build | Whether "old phone part" appears (iOS may keep the first phone code) |
| 15 | Preview install lifetime | Still opens after 3+ days (one report mentions a 48 h `expiredTime`) |
| 16 | Transcripts of normal, quiet and whispered speech | How many words are right; whether quiet parts are missing or reported |
| 17 | Battery over a normal day, sleep tracking | No change expected: the app runs only while open |
| 18 | Quick launch | Shortcut card / button assignment for the app, if Bip 6 allows |

### Not verified, and does not need the watch

- The current version on macOS: tests, service restart, Keychain, full disk sync, opening data made by the first version.
- Real Groq requests with the current version. The tests use a stand-in.
- The Windows service across a real sign-out or restart, and a real power cut.
- A public address (Tailscale Funnel) in front of the upload-only port.

## Known iOS / Zepp risks and how the design handles them

1. **Side Service in the background (iOS).** Zepp doesn't document when the phone-side code runs. If iOS suspends it,
   sync fails cleanly: the watch says why and keeps everything. Worst case, you open the Zepp app before tapping Sync.
2. **Stale Side Service on iOS** ([zeppos-samples#91](https://github.com/zepp-health/zeppos-samples/issues/91)):
   reinstalling a preview build may keep running the *first* side service until the Zepp app is reinstalled. So the
   relay is generic: the watch sends the URLs, the path and the token with each request, and the relay never needs to change.
3. **Data wiped on reinstall** ([zeppos-samples#92](https://github.com/zepp-health/zeppos-samples/issues/92)): always
   **Sync before installing a new watch build**. The app keeps nothing in localStorage.
4. **Plain HTTP from iOS.** If Zepp's fetch refuses `http://…local`, put the server behind HTTPS with Tailscale Funnel
   (free), exposing only `upload_port`, and rebuild with `--url`. That also allows syncing away from home.
5. **Privacy of `zeus preview`.** It uploads the package, which contains the server URL and token, to Zepp's
   servers. `zeus preview --local` (zeus 1.10.3) serves it from the computer over the home network instead. The watch only carries an upload-only token. Reading the journal needs a separate read token that stays on
   the computer, and is not possible at all through the upload-only port.

## Phases

- **Phase 0 — pipeline (done, pending device tests):** watch app, phone relay, server for Windows and macOS, local or Groq transcription,
  verbatim JSON entries, web timeline at `/` for checking from the phone.
- **Phase 1 — device validation:** run the table above and fix what breaks. Turn on the public address
  only after a security re-check of the upload-only port.
- **Phase 2 — organization layer on the server:** a separate AI pass that *annotates* entries without touching the
  verbatim text: which day(s) each passage is about (handles midnight spill-over and "two days ago"), categories
  (journal / food / medication / mood / symptoms; an entry can have several), out-of-order passages with a suggested
  position, and references to earlier entries. Stored as `annotations` next to `text`. Choose a model that won't refuse
  sensitive mental-health content. Its job is classification, and the original words are always kept.
- **Phase 3 — iPhone journaling app (SwiftUI):** reads `/v1/entries?changed_after=N` with the read token (in Keychain), caches
  locally, vertical day timeline with spacing proportional to the time between entries, parallel streams (journal /
  food+meds / mood), expandable dots, "moved because I spoke out of order" notes with the original position kept.
  Signing decision for you: a free Apple ID needs re-installing every 7 days; the paid Apple Developer Program
  ($99/yr) avoids that.
- **Phase 4 (optional) — GitHub mirror:** `~/ThoughtBand/journal` is already laid out as a repo. Add a private
  remote and the server commits + pushes entries (not audio) after each batch.

## Later: early warning (idea, not started)

Research and reasoning: [RESEARCH.md](RESEARCH.md). None of this is built or tested. What it would need from this repo:

- **Sleep import (suggested next):** no phase above brings in sleep data. Options are the Zepp OS `Sleep` sensor API in the
  watch app, or Apple Health in the Phase 3 iPhone app. Resting heart rate and steps could come the same way.
- **Daily rating and medication log:** mood, energy and sleep need, plus doses, missed doses and changes, all timestamped.
- **Keep the raw audio.** The server already stores it in `audio/`. Later voice analysis and personal models depend on it.
  Check that the watch's Opus recordings are good enough for pitch and pause analysis.
- **Baseline alerts first, silently:** compare each day with the person's own normal on the same medication. A personal
  model comes later, only if it beats the baseline.
- **Jitteriness is limited:** Zepp's docs say background services can't use the accelerometer. A short stillness test
  while recording is the likely substitute.
- **Privacy:** use `"transcriber": "local"`, so audio is not sent to Groq, before anyone else tests this.
