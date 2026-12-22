# Thought Band

Personal voice journal: record on an Amazfit Bip 6 with one tap, offline. Sync when you choose. Your always-on Mac
stores the audio, transcribes it word for word with Groq Whisper, and keeps a chronological journal for the iPhone
app to read.

Plan, comparison with existing apps, and what is verified vs. still needs the real watch: [docs/PLAN.md](docs/PLAN.md).
Similar products, bipolar early-warning research and FDA notes: [docs/RESEARCH.md](docs/RESEARCH.md).

## Layout

| Path | What |
|---|---|
| `watch-app/` | Zepp OS mini program for the Bip 6 (record page + generic phone relay in `app-side/`) |
| `server/` | Mac server, Python 3 standard library only (`tb.py`) |
| `tools/` | watch simulator, test-recording generator, service installer, watch config writer, JS test harness |

## Using it

On the watch: open **Thought Band**. Recording starts. To stop, tap **STOP**, press the button, or just leave the app;
the recording is kept in every case. Recordings stay on the watch until you tap **Sync** and the Mac confirms each one.
To sync without recording, tap **Discard** first, then **Sync**. Sync before installing a new watch build.

On the Mac, everything is in `~/ThoughtBand/`:
`audio/` (raw + .ogg), `journal/entries/<local date>/<id>.json` (verbatim transcript, timestamps),
`thoughtband.sqlite3`, `logs/`. Timeline: `http://<mac>.local:8787/` (any user name, password = read token).

## Mac commands

```bash
python3 server/tb.py status          # counts + latest recordings
python3 server/tb.py read-token      # password for the timeline / future iPhone app
python3 server/tb.py retry <id>      # re-queue a failed transcription
bash tools/install_service.sh        # (re)install + restart the background service
python3 tools/configure_watch.py --url https://<mac>.<tailnet>.ts.net   # then rebuild the watch app
cd server && python3 -m unittest discover -s tests                       # tests
```

Groq key goes in the Keychain (prompted, so it never lands in shell history):

```bash
security add-generic-password -s thought-band-groq -a groq -w
```

## Building / installing the watch app

```bash
cd watch-app && npm install
python3 ../tools/configure_watch.py     # writes secrets.js (gitignored) with the URLs + upload-only token
zeus login                              # once, Zepp Open Platform account
zeus preview                            # shows a QR code
```

On the iPhone, open the Zepp app and enable Developer Mode (Profile → Settings → About → tap the Zepp icon 7 times). Then
scan the QR code from Developer Mode.

## Credits

The recording/sync approach and the Zepp Opus framing come from
[danielemarsico/amazfit_audio_recorder](https://github.com/danielemarsico/amazfit_audio_recorder) (MIT) and
[lefred/bip6-ideas](https://github.com/lefred/bip6-ideas) (no code reused).
