"""Background worker: Zepp Opus -> Ogg -> Groq Whisper -> JSON entry -> optional git push."""

import logging
import os
import subprocess
import threading
import time
from typing import Any, Dict

from . import groq, zepp_opus
from .store import Store

log = logging.getLogger("thoughtband.worker")


class Worker(threading.Thread):
    def __init__(self, store: Store, config: Dict[str, Any], interval: float = 5.0):
        super().__init__(daemon=True, name="transcriber")
        self.store = store
        self.config = config
        self.interval = interval
        self.wake = threading.Event()
        self._stop = threading.Event()
        self._warned_no_key = False
        self._dirty_since = None

    def stop(self) -> None:
        self._stop.set()
        self.wake.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # keep the loop alive no matter what
                log.exception("worker cycle failed")
            self.wake.wait(self.interval)
            self.wake.clear()

    def run_once(self) -> int:
        done = 0
        key = groq.api_key()
        if not key:
            if not self._warned_no_key:
                log.warning("No Groq key (env GROQ_API_KEY or Keychain 'thought-band-groq'); "
                            "recordings are stored and will be transcribed once a key exists.")
                self._warned_no_key = True
            return 0
        self._warned_no_key = False
        for row in self.store.due_for_transcription():
            if self._stop.is_set():
                break
            self.process(row, key)
            done += 1
        self.maybe_publish()
        return done

    def process(self, row: Dict[str, Any], key: str) -> None:
        rid = row["rid"]
        try:
            ogg, duration, _ = zepp_opus.convert(self.store.raw_bytes(row))
            ogg_path = os.path.join(self.store.audio, row["raw_path"].rsplit(".", 1)[0] + ".ogg")
            if not os.path.exists(ogg_path):
                with open(ogg_path, "wb") as f:
                    f.write(ogg)
            model = self.config.get("groq_model", "whisper-large-v3")
            result = groq.transcribe(ogg, model=model, language=self.config.get("language") or None,
                                     prompt=self.config.get("prompt") or None, key=key)
            text = (result.get("text") or "").strip()
            self.store.mark_transcribed(rid, text, result, model)
            self.store.export_entry(self.store.get(rid))
            self._dirty_since = self._dirty_since or time.time()
            log.info("transcribed %s (%.1fs): %s", rid, duration, text[:80])
        except groq.TranscriptionError as e:
            log.warning("transcription failed for %s: %s", rid, e)
            self.store.mark_failed(rid, str(e), count_attempt=e.retryable)
        except zepp_opus.ZeppOpusError as e:
            self.store.mark_failed(rid, "AUDIO: %s" % e)

    def maybe_publish(self, force: bool = False) -> None:
        """Commit and push journal/ when it is a git repo with a remote (batched)."""
        if not self._dirty_since and not force:
            return
        if not force and time.time() - self._dirty_since < self.config.get("publish_delay_s", 20):
            return
        journal = self.store.journal
        if not os.path.isdir(os.path.join(journal, ".git")):
            self._dirty_since = None
            return
        try:
            def git(*args):
                return subprocess.run(["git", "-C", journal] + list(args),
                                      capture_output=True, text=True, timeout=120)
            git("add", "-A", "entries")
            if git("diff", "--cached", "--quiet").returncode != 0:
                git("commit", "-q", "-m", "Add journal entries")
            if git("remote").stdout.strip():
                r = git("push", "-q")
                if r.returncode != 0:
                    log.warning("git push failed (will retry): %s", r.stderr.strip()[:300])
                    return
            self._dirty_since = None
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("publish failed: %s", e)
