"""Background worker: Zepp Opus -> Ogg -> Whisper (Groq or local) -> JSON entry -> optional git push."""

import logging
import os
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import groq, zepp_opus
from .store import MAX_RECORDING_SECONDS, Store, _fsync_write

log = logging.getLogger("thoughtband.worker")
PUBLISH_RETRY_S = 300


class Worker(threading.Thread):
    def __init__(self, store: Store, config: Dict[str, Any], interval: float = 5.0):
        super().__init__(daemon=True, name="transcriber")
        self.store = store
        self.config = config
        self.interval = interval
        self.wake = threading.Event()
        self._stopping = threading.Event()  # not "_stop": Thread has a method of that name
        self._warned_no_key = False
        # Publish once at startup too: a push may have been pending when the server last stopped.
        self._dirty_since: Optional[float] = time.time()
        self._publish_after = 0.0
        self._paused_until = 0.0
        self._paused_key: Optional[str] = None
        self._pieces: Dict[Tuple[str, int], Dict[str, Any]] = {}
        self._local = None
        if config.get("transcriber", "groq") == "local":
            from .local_whisper import LocalWhisper
            self._local = LocalWhisper(config, store.data_dir)
        elif config.get("transcriber", "groq") != "groq":
            raise ValueError('config "transcriber" must be "groq" or "local"')

    def stop(self) -> None:
        self._stopping.set()
        self.wake.set()
        if self._local:
            self._local.close()

    def run(self) -> None:
        if self._local:
            self._local.clean()
        while not self._stopping.is_set():
            wait = self.interval
            try:
                self.run_once()
            except Exception:  # keep the loop alive no matter what
                log.exception("worker cycle failed")
                wait = 60  # e.g. disk full: do not pay for the same transcription every few seconds
                self._stopping.wait(wait)
                continue
            self.wake.wait(wait)
            self.wake.clear()

    def run_once(self) -> int:
        self.export_pending()
        self.store.expire_staging()
        done = self._transcribe_due()
        if self._local:
            self._local.close_if_idle()
        self.maybe_publish()
        return done

    def _transcribe_due(self) -> int:
        due = self.store.due_for_transcription()
        if not due:
            return 0
        key = None
        if not self._local:
            key = groq.api_key()
            if not key:
                if not self._warned_no_key:
                    log.warning("No Groq key (env GROQ_API_KEY, macOS Keychain 'thought-band-groq', or on Windows "
                                "tb.py set-key); recordings are stored and will be transcribed once a key exists.")
                    self._warned_no_key = True
                return 0
            self._warned_no_key = False
        if time.time() < self._paused_until and key == self._paused_key:
            return 0
        done = 0
        for row in due:
            if self._stopping.is_set():
                break
            pause = self.process(row, key)
            done += 1
            if pause:
                self._paused_until, self._paused_key = time.time() + pause, key
                break
        return done

    def process(self, row: Dict[str, Any], key: Optional[str]) -> float:
        """Transcribe one recording. Returns seconds to wait before trying any other (usually 0)."""
        rid = row["rid"]
        try:
            raw = self.store.raw_bytes(row)
            if zepp_opus.measure(raw, MAX_RECORDING_SECONDS)[2]:  # stored by an older version, or tb.py retry
                self.store.mark_too_long(rid)
                return 0
            packets, _ = zepp_opus.parse_packets(raw)
            duration = zepp_opus.duration_seconds(packets)
            started = time.time()
            result, model = self._transcribe(row, packets, key)
        except groq.TranscriptionError as e:
            if self._stopping.is_set():
                return 0  # we are shutting down, which is not the recording's fault
            log.warning("transcription failed for %s: %s", rid, e)
            # Temporary trouble: at most 15 minutes apart. A refused request: up to 6 hours apart, in case
            # the configuration gets fixed. Neither ever gives up.
            self.store.mark_failed(rid, str(e), count_attempt=e.count_attempt, delay=e.pause or None,
                                   max_delay=900 if e.retryable else 6 * 3600)
            return e.pause
        except zepp_opus.ZeppOpusError as e:
            self.store.mark_failed(rid, "AUDIO: %s" % e)
            return 0
        except Exception as e:  # e.g. the audio file is missing: the others must still get their turn
            log.exception("could not process %s", rid)
            self.store.mark_failed(rid, "%s: %s" % (type(e).__name__, e))
            return 0
        text = (result.get("text") or "").strip()
        self.store.mark_transcribed(rid, text, result, model)
        for k in [k for k in self._pieces if k[0] == rid]:
            del self._pieces[k]
        # Never the words themselves: this is a health journal and logs get shared.
        log.info("transcribed %s: %.1fs of audio, %d words, took %.1fs", rid, duration, len(text.split()),
                 time.time() - started)
        self._export(self.store.get(rid))
        return 0

    def _transcribe(self, row: Dict[str, Any], packets: List[bytes], key: Optional[str]):
        rid = row["rid"]
        ogg = zepp_opus.to_ogg(packets)
        ogg_path = os.path.join(self.store.audio, row["raw_path"].replace("\\", "/").rsplit(".", 1)[0] + ".ogg")
        try:
            if not os.path.exists(ogg_path) or os.path.getsize(ogg_path) != len(ogg):
                _fsync_write(ogg_path, ogg)
        except OSError as e:  # only a convenience copy
            log.warning("could not write %s: %s", ogg_path, e)
        language, prompt = self.config.get("language") or None, self.config.get("prompt") or None
        if self._local:
            return self._local.transcribe(ogg, language=language, prompt=prompt), self._local.name
        model = self.config.get("groq_model", "whisper-large-v3")
        pieces = zepp_opus.split(packets, groq.MAX_SECONDS, groq.MAX_BYTES)
        results, offset = [], 0.0
        for i, piece in enumerate(pieces):
            if (rid, i) not in self._pieces:  # kept, so a rate limit in the middle does not start over
                self._pieces[(rid, i)] = groq.transcribe(
                    ogg if len(pieces) == 1 else zepp_opus.to_ogg(piece),
                    model=model, language=language, prompt=prompt, key=key)
            results.append((offset, self._pieces[(rid, i)]))
            offset += zepp_opus.duration_seconds(piece)
        return (results[0][1] if len(results) == 1 else _join(results)), model

    # ---------- journal files and git ----------

    def export_pending(self) -> None:
        for row in self.store.pending_exports():
            if not self._export(row):
                break

    def _export(self, row: Dict[str, Any]) -> bool:
        try:
            self.store.export_entry(row)
        except Exception as e:
            log.error("could not write the journal entry of %s (will retry): %s", row["rid"], e)
            return False
        self._dirty_since = self._dirty_since or time.time()
        return True

    def maybe_publish(self, force: bool = False) -> None:
        """Commit and push journal/ when it is a git repo with a remote (batched)."""
        if not force:
            if not self._dirty_since or time.time() < self._publish_after:
                return
            if time.time() - self._dirty_since < self.config.get("publish_delay_s", 20):
                return
        journal = self.store.journal
        if not os.path.isdir(os.path.join(journal, ".git")):
            self._dirty_since = None
            return
        # Nobody is there to answer a password prompt.
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")

        def git(*args, ok=(0,)):
            r = subprocess.run(["git", "-C", journal] + list(args), capture_output=True, encoding="utf-8",
                               errors="replace", timeout=120, stdin=subprocess.DEVNULL, env=env,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode not in ok:
                raise OSError("git %s: %s" % (args[0], r.stderr.strip()[:300]))
            return r
        try:
            git("add", "-A", "entries")
            if git("diff", "--cached", "--quiet", ok=(0, 1)).returncode:
                git("commit", "-q", "-m", "Add journal entries")
            if git("remote").stdout.strip():
                git("push", "-q")
            self._dirty_since = None
        except (OSError, subprocess.SubprocessError) as e:
            self._publish_after = time.time() + PUBLISH_RETRY_S
            log.warning("publish failed (will retry): %s", e)


def _join(results: List[Tuple[float, Dict[str, Any]]]) -> Dict[str, Any]:
    """One result from the pieces of a long recording, with times counted from its start."""
    segments = []
    for offset, r in results:
        for s in r.get("segments") or []:
            segments.append(dict(s, id=len(segments), start=(s.get("start") or 0) + offset,
                                 end=(s.get("end") or 0) + offset))
    return dict(results[0][1], text=" ".join((r.get("text") or "").strip() for _, r in results).strip(),
                segments=segments, duration=sum(r.get("duration") or 0 for _, r in results), pieces=len(results))
