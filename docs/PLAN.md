# Thought Band — implementation plan and verification status

Last updated 2026-12-13.

## Architecture (chosen)

```
Amazfit Bip 6 (custom Zepp OS app)          iPhone 14 Pro (Zepp app)           Always-on Mac
 open app -> records immediately             Side Service = dumb relay          tb.py serve (LaunchAgent)
 stop -> tb/<rid>.opus + <rid>.json  --BLE-->  frame -> HTTPS/HTTP JSON  -------> stage chunks, verify size+CRC
 tap Sync -> 12 KB chunks, oldest first                                           commit (fsync) -> ACK
 delete only after ACK(rid, bytes)   <--------------------------------------------  worker: Zepp Opus -> Ogg
                                                                                    -> Groq Whisper (verbatim)
                                                                                    -> journal/entries/<day>/<rid>.json
                                                                                    -> optional git push (GitHub)
                                                                                    -> /v1/entries API + web timeline
                                                                                           |
                                                                    future iPhone journaling app reads here
```

Why a custom watch app instead of the two existing ones:

| | Voice Ideas (lefred/bip6-ideas) | DuDu (danielemarsico/amazfit_audio_recorder) | Thought Band (this repo) |
|---|---|---|---|
| License | none in repo, so code can't be reused | MIT | MIT, borrows DuDu's approach |
| Starts recording on open | no (tap Record) | yes | yes |
| Max length | until stop | 5–60 s setting | 30 min cap, until stop |
| Offline queue | kept only if upload fails; resend hidden behind a double-tap on the logo | yes, list + SYNC | yes, Sync button, oldest first |
| Delete only after server confirms | yes | yes (after HTTP 2xx) | yes, and only if the Mac echoes the same id and byte count |
| Timestamp | UTC ms in the filename | local time, no timezone | UTC ms + local time + timezone offset, start and end |
| Transfer | 2 KB base64 JSON chunks | whole file in one message | 12 KB binary chunks, resumable, CRC32 checked |
| Duplicate protection | none | none | idempotent commit by recording id; same-audio detection |
| Server | email via whisper.cpp | Cloudflare Worker + Todoist | your Mac, Groq Whisper, JSON journal |
| Phone code that has to change when the server changes | yes (URL in settings) | yes | no: generic relay (see iOS risk 2) |

The Mac server also accepts DuDu's upload format at `POST /upload`. If the custom app ever can't be installed, DuDu (if
you can get it onto the watch) can point its Upload URL at `<mac>/upload` with the upload token as its key. That's a
fallback with its 60-second limit.

## Verification status

### Verified here (on the Mac, without the watch)

- Bip 6 platform facts from Zepp's device list: Zepp OS 5.0, API_LEVEL 4.2, 390×450 square screen.
- The watch app compiles with Zepp's official toolchain (zeus 1.10.3, QJSC bytecode for all three Bip 6 variants).
- Zepp recorder format → Ogg Opus converter: decodes in macOS CoreAudio, and durations are correct (tested with
  synthesized speech in Zepp's packet framing).
- Mac server: chunk staging with fsync, size + CRC32 checks, idempotent commit, duplicate audio detection,
  transcription retry with backoff, verbatim JSON export, scoped tokens. 16 automated tests.
- The watch's real sync code and the phone relay code, run in Node with Zepp APIs mocked, against the real server:
  - a lost acknowledgement (3 retries) leaves the file on the watch, and the Mac keeps one copy;
  - the next sync is recognized, with no duplicate, and the watch empties;
  - Mac unreachable: files are kept, and the watch shows "Mac not reachable from phone";
  - the relay falls back to the second URL when the first is dead.
- The live server runs as a LaunchAgent on this Mac and accepted a simulated upload over the LAN name.

### Reported by others but not verified by me

- Recording to a file with `@zos/media` RECORDER + OPUS on a Bip 6: both open-source apps do it and report that it works.
- Watch → Side Service → HTTP POST: both apps do it. Voice Ideas reports that `TransferFile` was unreliable on the Bip 6, so
  this app uses ZML messaging, as DuDu does.
- Groq Whisper accepts Ogg/Opus; Groq's docs list `ogg`. The pricing is about $0.111 per audio hour (large-v3) or
  $0.04 per audio hour (turbo), pay as you go, and there's a free tier with daily limits. There is no subscription.

### Needs the physical watch and phone

| # | Test | What to look for |
|---|---|---|
| 1 | Install with `zeus preview` + QR in Zepp Developer Mode | The app appears and opens on the watch |
| 2 | Open the app | It records at once; the mic permission prompt (if any) works |
| 3 | Record for 3+ minutes, with the wrist down / screen dimming | The timer keeps going, and the file duration on the Mac matches |
| 4 | Press the physical button while recording | Stops and keeps the recording (or exits; it's kept either way) |
| 5 | Check the timestamps on the Mac | `recorded_at_local` and `tz_offset_min` match the watch clock |
| 6 | Watch storage | "MB free" on screen; bytes per minute → hours of capacity |
| 7 | Sync with iPhone unlocked, Zepp in the foreground | Everything arrives, and the watch says "all safe on Mac" |
| 8 | Sync with iPhone **locked**, Zepp in the background | **Unknown — the key iOS question** |
| 9 | Sync after Zepp was force-quit | Expected: "Open the Zepp app on your phone"; files kept |
| 10 | LAN URL `http://<mac>.local:8787` from Zepp on iOS | May be blocked by iOS security rules → then use HTTPS (Tailscale) |
| 11 | Preview install lifetime | Still opens after 3+ days (one report mentions a 48 h `expiredTime`) |
| 12 | Battery over a normal day, sleep tracking | No change expected: the app runs only while open |
| 13 | Quick launch | Shortcut card / button assignment for the app, if Bip 6 allows |

## Known iOS / Zepp risks and how the design handles them

1. **Side Service in the background (iOS).** Zepp doesn't document when the phone-side code runs. If iOS suspends it,
   sync fails cleanly: the watch says why and keeps everything. Worst case, you open the Zepp app before tapping Sync.
2. **Stale Side Service on iOS** ([zeppos-samples#91](https://github.com/zepp-health/zeppos-samples/issues/91)):
   reinstalling a preview build may keep running the *first* side service until the Zepp app is reinstalled. So the
   relay is generic: the watch sends the URLs, the path and the token with each request, and the relay never needs to change.
3. **Data wiped on reinstall** ([zeppos-samples#92](https://github.com/zepp-health/zeppos-samples/issues/92)): always
   **Sync before installing a new watch build**. The app keeps nothing in localStorage.
4. **Plain HTTP from iOS.** If Zepp's fetch refuses `http://…local`, put the Mac behind HTTPS with Tailscale Funnel
   (free) and rebuild with `--url`. That also allows syncing away from home.
5. **Privacy of `zeus preview`.** Preview uploads the package, which contains the server URL and token, to Zepp's
   servers. The watch only carries an upload-only token. Reading the journal needs a separate read token that stays on the Mac.

## Phases

- **Phase 0 — pipeline (done, pending device tests):** watch app, phone relay, Mac server, Groq transcription,
  verbatim JSON entries, web timeline at `/` for checking from the phone.
- **Phase 1 — device validation:** run the table above and fix what breaks. Decide LAN-only or Tailscale.
- **Phase 2 — organization layer on the Mac:** a separate AI pass that *annotates* entries without touching the
  verbatim text: which day(s) each passage is about (handles midnight spill-over and "two days ago"), categories
  (journal / food / medication / mood / symptoms; an entry can have several), out-of-order passages with a suggested
  position, and references to earlier entries. Stored as `annotations` next to `text`. Choose a model that won't refuse
  sensitive mental-health content. Its job is classification, and the original words are always kept.
- **Phase 3 — iPhone journaling app (SwiftUI):** reads `/v1/entries` with the read token (in Keychain), caches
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
- **Privacy:** audio currently goes to Groq for transcription. Move that to a local model before anyone else tests this.
