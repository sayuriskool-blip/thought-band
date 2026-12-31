"""Transcription on this computer's own GPU with faster-whisper; the audio never leaves the machine.

The model runs in a child process (whisper_child.py), for three reasons: ending the process is the only
way to give back all GPU memory, a crash in the GPU libraries cannot take the server down, and only the
child needs the large optional packages. It starts when there is something to transcribe and ends after
local_idle_s without work.

config.json: local_model (folder), local_python, local_device, local_compute_type, local_idle_s,
local_min_free_mb, local_max_memory_mb (ordinary memory; Windows only). The defaults match tools/setup_local_transcriber.ps1.
"""

import json
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Optional

from .groq import TranscriptionError

log = logging.getLogger("thoughtband.local")
HOME = os.path.join(os.path.expanduser("~"), ".thoughtband")
CHILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whisper_child.py")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BUSY_RETRY_S = 120
TIME_LIMIT_S = 1200


def default_python() -> str:
    p = os.path.join(HOME, "venv", *(("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")))
    return p if os.path.exists(p) else sys.executable


def free_gpu_mb() -> Optional[int]:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                           creationflags=NO_WINDOW)
        return int(r.stdout.splitlines()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


class LocalWhisper:
    def __init__(self, config: Dict[str, Any], data_dir: str):
        self.python = config.get("local_python") or default_python()
        self.model = os.path.expanduser(config.get("local_model") or os.path.join(HOME, "models", "large-v3"))
        self.name = "faster-whisper/" + os.path.basename(os.path.normpath(self.model))
        self.device = config.get("local_device") or "cuda"
        self.compute_type = config.get("local_compute_type") or "float16"
        self.idle_s = float(config.get("local_idle_s", 60))
        self.max_memory_mb = int(config.get("local_max_memory_mb", 12000))
        self.min_free_mb = int(config.get("local_min_free_mb", 6000))
        self.log_dir = os.path.join(data_dir, "logs")
        self.tmp_dir = os.path.join(data_dir, "tmp")  # private, unlike the system's temporary folder
        self._child: Optional[subprocess.Popen] = None
        self._answers: "queue.Queue[Optional[str]]" = queue.Queue()
        self._last_used = 0.0

    def clean(self) -> None:
        """Remove audio copies left by a crash. Only for the one running server."""
        if os.path.isdir(self.tmp_dir):
            for n in os.listdir(self.tmp_dir):
                try:
                    os.remove(os.path.join(self.tmp_dir, n))
                except OSError as e:
                    log.warning("could not remove the temporary file %s: %s", n, e)

    def transcribe(self, ogg: bytes, language: Optional[str] = None, prompt: Optional[str] = None) -> Dict[str, Any]:
        self._start()
        os.makedirs(self.tmp_dir, exist_ok=True)
        fd, path = tempfile.mkstemp(suffix=".ogg", dir=self.tmp_dir)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(ogg)
            try:
                self._child.stdin.write(json.dumps({"audio": path, "language": language, "prompt": prompt}) + "\n")
                self._child.stdin.flush()
            except (OSError, ValueError, AttributeError):
                self.close()
                raise TranscriptionError("LOCAL: the transcriber stopped")
            # 28 minutes of speech takes two to three minutes on a free RTX 4090; allow for a busy one.
            result = self._answer(TIME_LIMIT_S).get("result")
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        self._last_used = time.time()
        if not isinstance(result, dict) or not isinstance(result.get("text"), str):
            self.close()
            raise TranscriptionError("LOCAL: unexpected answer")
        return result

    def _start(self) -> None:
        if self._child and self._child.poll() is None:
            return
        self.close()
        if not os.path.isdir(self.model):
            raise TranscriptionError("LOCAL: no model in %s; run tools/setup_local_transcriber.ps1" % self.model,
                                     pause=600, count_attempt=False)
        if self.device == "cuda":
            # Windows does not refuse when the GPU is full, it swaps, slowing every program that uses it.
            free = free_gpu_mb()
            if free is not None and free < self.min_free_mb:
                raise TranscriptionError("LOCAL: GPU busy, %d MB free and %d needed; waiting"
                                         % (free, self.min_free_mb), pause=BUSY_RETRY_S, count_attempt=False)
        os.makedirs(self.log_dir, exist_ok=True)
        env = dict(os.environ, HF_HUB_OFFLINE="1", PYTHONIOENCODING="utf-8")
        started = time.time()
        try:
            with open(os.path.join(self.log_dir, "local-transcriber.log"), "wb") as err:  # latest run only
                self._child = subprocess.Popen(
                    [self.python, CHILD, "--model", self.model, "--device", self.device,
                     "--compute-type", self.compute_type, "--memory-mb", str(self.max_memory_mb)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, encoding="utf-8", env=env,
                    creationflags=NO_WINDOW)
        except OSError as e:
            raise TranscriptionError("LOCAL: cannot start %s: %s" % (self.python, e), pause=600, count_attempt=False)
        self._answers = queue.Queue()
        threading.Thread(target=_pump, args=(self._child.stdout, self._answers), daemon=True).start()
        self._answer(300)
        self._last_used = time.time()
        log.info("local model loaded in %.1fs", time.time() - started)

    def _answer(self, timeout: float) -> Dict[str, Any]:
        try:
            line = self._answers.get(timeout=timeout)
        except queue.Empty:
            line = None
        try:
            obj = json.loads(line) if line else {}
        except ValueError:
            obj = {}
        if obj.get("ready") or "result" in obj:
            return obj
        self.close()  # also frees whatever it had allocated
        if obj.get("oom"):
            raise TranscriptionError("LOCAL: GPU out of memory; waiting", pause=BUSY_RETRY_S, count_attempt=False)
        # Possibly this recording's fault, so with growing pauses, up to 6 hours.
        raise TranscriptionError("LOCAL: %s" % (obj.get("error") or "the transcriber stopped or took too long, "
                                                "see logs/local-transcriber.log"), retryable=False)

    def close_if_idle(self) -> None:
        if self._child and time.time() - self._last_used >= self.idle_s:
            self.close()
            log.info("local model unloaded, GPU memory freed")

    def close(self) -> None:
        child, self._child = self._child, None
        if not child:
            return
        try:
            child.stdin.close()  # it exits on end of input
        except OSError:
            pass
        try:
            child.wait(5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(10)


def _pump(stream, answers: "queue.Queue[Optional[str]]") -> None:
    with stream:
        for line in stream:
            answers.put(line)
    answers.put(None)
