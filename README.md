# Thought Band

Personal voice journal: record on an Amazfit Bip 6 with one tap, offline. Sync when you choose. Your own computer
(Windows PC or Mac) stores the audio, transcribes it word for word, and keeps a chronological journal for the iPhone
app to read. Transcription runs on the computer's own NVIDIA GPU, or with Groq Whisper.

Plan, comparison with existing apps, and what is verified vs. still needs the real watch: [docs/PLAN.md](docs/PLAN.md).
Similar products, bipolar early-warning research and FDA notes: [docs/RESEARCH.md](docs/RESEARCH.md).

## Layout

| Path | What |
|---|---|
| `watch-app/` | Zepp OS mini program for the Bip 6 (record page + generic phone relay in `app-side/`) |
| `server/` | The server, Python 3 standard library only (`tb.py`), for Windows and macOS |
| `tools/` | service installers, local transcription setup, watch config writer, watch simulator, test tools |

## Using it

On the watch: open **Thought Band**. Recording starts. To stop, tap **STOP**, press the button, or just leave the app;
the recording is meant to be kept in every case, up to 30 minutes each (not yet proven on a real watch, see
[docs/PLAN.md](docs/PLAN.md)). Recordings stay on the watch until you tap **Sync** and the
computer confirms each one. To sync without recording, tap **Discard** first, then **Sync**. An interrupted sync
continues where it stopped. Sync before installing a new watch build.

What the watch says ("Mac" means your computer, whichever it is):

| Message | Meaning |
|---|---|
| Synced · all safe on Mac | Everything arrived and was removed from the watch |
| Watch may still be writing. Sync in 2 min | The watch has not finished the file; nothing is wrong |
| Partly / Not sent … (N kept) | The reason is shown, and those N recordings are still on the watch |
| Close and reopen the Zepp app on your phone | The phone part did not answer |
| Mac not reachable from phone | The computer is off, asleep or not reachable from where you are |
| Mac: wrong token | The upload token was replaced; rebuild the watch app |
| Mac: DAILY_LIMIT, STORAGE_LIMIT, STAGING_FULL or DISK_FULL | The computer refused more data; recordings stay on the watch |
| old phone part | The Zepp app still runs an earlier build's phone code; reinstall the Zepp app after syncing |
| Not sure this is recording | The watch has not confirmed the microphone; stop and check |
| N empty | Files without any audio; never sent |

On the computer, everything is in `~/ThoughtBand/` (on Windows `%USERPROFILE%\ThoughtBand\`): `audio/` (raw + .ogg +
details), `journal/entries/<local date>/<id>.json` (verbatim transcript, timestamps), `thoughtband.sqlite3`, `logs/`.
Timeline: `http://127.0.0.1:8787/` on that computer (any user name, password = read token).

An entry can say how far to trust its text: `no_speech_detected`, `maybe_not_speech` (Whisper can invent words on
silence), `skipped_spans` (no voice found there) and `speech_without_text` (a voice was found but no words came out).
The last two exist only with local transcription. The audio is always kept.

## Setting up on Windows

In a normal PowerShell window, not as administrator, with [uv](https://docs.astral.sh/uv/) installed, in the folder
where the project will stay:

```powershell
powershell -ExecutionPolicy Bypass -File tools\setup_local_transcriber.ps1   # optional: local GPU transcription, 6 GB
powershell -ExecutionPolicy Bypass -File tools\install_service.ps1 install   # start now and whenever you are signed in
powershell -ExecutionPolicy Bypass -File tools\install_service.ps1 status    # or: uninstall
```

The server runs without a window while you are signed in and restarts within a minute if it stops. After a restart
of the PC it runs only once someone has signed in. A new setup listens only on the PC itself.

The first install creates `%USERPROFILE%\ThoughtBand\config.json`. In it, set `"transcriber": "local"` to use the GPU, and
`"upload_port"` (for example `8788`) if the phone will send recordings, then run the `install` line again. Until then the
server stores recordings but waits for a Groq key before it transcribes them.

## Setting up on a Mac

```bash
bash tools/install_service.sh        # (re)install + restart the background service
security add-generic-password -s thought-band-groq -a groq -w    # Groq key, prompted
```

A MacBook that sleeps with its lid closed cannot receive or transcribe.

## Commands

On Windows use `%USERPROFILE%\.thoughtband\venv\Scripts\python.exe` instead of `python3`.

```bash
python3 server/tb.py status            # counts + latest recordings
python3 server/tb.py read-token        # password for the timeline / future iPhone app
python3 server/tb.py retry <id>        # transcribe again
python3 server/tb.py set-key           # Windows: store the Groq key, encrypted
python3 server/tb.py new-upload-token  # replace the token in the watch app, e.g. if someone may have it
python3 tools/configure_watch.py --url https://<computer>.<tailnet>.ts.net   # then rebuild the watch app
```

Settings are in `config.json` in the data folder; restart the server after a change (install the service again).

| Setting | Default | |
|---|---|---|
| `transcriber` | `groq` | `local` = on this computer's NVIDIA GPU with faster-whisper large-v3; no audio leaves it |
| `host`, `port` | `127.0.0.1` on Windows, `0.0.0.0` on a Mac; 8787 | the full server, with the journal |
| `upload_port` | 0 (off) | a second port that only accepts uploads, see below |
| `upload_daily_mb`, `upload_daily_hours`, `upload_total_mb` | 1024, 12, 51200 | limits of that port |
| `local_idle_s`, `local_min_free_mb` | 60, 6000 | when to free the GPU, and how much must be free to start |

## Reaching the computer from the phone

If the address must be public (for example Tailscale Funnel), expose **only** `upload_port`, never `port`. It serves
`/health`, `/v1/chunk` and `/v1/commit`, accepts only the upload token, and answers 404 to everything else, so the
journal cannot be read there even with the read token. The upload token is inside the watch build. Whoever has it can
add recordings up to the daily limit, and learn whether an exact recording id exists, but cannot read anything. If it
leaks, run `new-upload-token`, then `configure_watch.py`, and rebuild; the old token stops working within seconds.

## Building / installing the watch app

```bash
cd watch-app && npm ci
python3 ../tools/configure_watch.py --url https://...   # writes secrets.js (gitignored) with the URLs + upload-only token
zeus login                              # once, Zepp Open Platform account
zeus preview --local                    # shows a QR code
```

`--local` serves the build from this computer over the home network while the command runs. Plain `zeus preview` uploads
it, token included, to Zepp. The phone must be able to reach the computer for `--local`; a firewall can prevent that.

On the iPhone, open the Zepp app and enable Developer Mode (Profile → Settings → About → tap the Zepp icon 7 times). Then
scan the QR code from Developer Mode.

## Tests

```bash
cd watch-app && npm ci && cd ../server && python3 -m unittest discover -s tests
```

With `npm ci` done, and Node installed, the watch code is tested through the real Zepp messaging library; without it a
stand-in is used. No GPU, key or watch is needed. For a try-out by hand: `tools/make_test_recording.py` (needs `ffmpeg` on
Windows) and `tools/simulate_watch.py`.

## Credits

The recording/sync approach and the Zepp Opus framing come from
[danielemarsico/amazfit_audio_recorder](https://github.com/danielemarsico/amazfit_audio_recorder) (MIT) and
[lefred/bip6-ideas](https://github.com/lefred/bip6-ideas) (no code reused).
