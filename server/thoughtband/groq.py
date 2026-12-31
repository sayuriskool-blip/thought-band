"""Groq Whisper transcription over plain urllib (no third-party packages)."""

import http.client
import json
import os
import subprocess
import sys
import uuid
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

URL = "https://api.groq.com/openai/v1/audio/transcriptions"
KEYCHAIN_SERVICE = "thought-band-groq"
# Limits from console.groq.com/docs/speech-to-text and /docs/rate-limits, checked 2026-12-31:
# 25 MB per upload, and 1800 seconds of audio per hour on the free tier.
MAX_BYTES = 24 * 1024 * 1024
MAX_SECONDS = 1700


class TranscriptionError(Exception):
    """retryable: the same request may work later, so check often.
    pause: seconds during which no other recording is worth trying either."""

    def __init__(self, message: str, retryable: bool = True, pause: float = 0, count_attempt: bool = True):
        super().__init__(message)
        self.retryable = retryable
        self.pause = pause
        self.count_attempt = count_attempt


def api_key() -> Optional[str]:
    """GROQ_API_KEY env var, else the macOS Keychain, else (Windows) the encrypted file from tb.py set-key."""
    key = os.environ.get("GROQ_API_KEY")
    if key and key.strip():
        return key.strip()
    if sys.platform == "win32":
        from . import winkey
        return winkey.load()
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _multipart(fields: Dict[str, str], file_field: str, filename: str, data: bytes, ctype: str):
    boundary = "tb-" + uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, k, v)).encode("utf-8"))
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                  "Content-Type: %s\r\n\r\n" % (boundary, file_field, filename, ctype)).encode("utf-8"))
    parts.append(data)
    parts.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def transcribe(ogg: bytes, model: str, language: Optional[str] = None,
               prompt: Optional[str] = None, key: Optional[str] = None,
               timeout: int = 300) -> Dict[str, Any]:
    key = key or api_key()
    if not key:
        raise TranscriptionError("NO_GROQ_KEY", retryable=False)
    if not key.isascii() or not key.isprintable() or " " in key:
        # urllib would put the whole header, key included, into its error message
        raise TranscriptionError("BAD_GROQ_KEY: the saved key has invalid characters", retryable=False, pause=600)
    fields = {"model": model, "response_format": "verbose_json", "temperature": "0"}
    if language:
        fields["language"] = language
    if prompt:
        fields["prompt"] = prompt
    body, ctype = _multipart(fields, "file", "recording.ogg", ogg, "audio/ogg")
    req = urllib.request.Request(URL, data=body, method="POST", headers={
        "Authorization": "Bearer " + key,
        "Content-Type": ctype,
        "User-Agent": "thought-band/0.1",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            result = json.loads(r.read().decode("utf-8"))
        if not isinstance(result, dict) or not isinstance(result.get("text"), str):
            raise ValueError("answer without a transcript")
        return result
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:500]
        except (OSError, http.client.HTTPException):
            detail = ""
        message = "HTTP %d: %s" % (e.code, detail)
        if e.code == 429:
            raise TranscriptionError(message, pause=_retry_after(e.headers), count_attempt=False)
        if e.code in (401, 403):  # the key, not the recording
            raise TranscriptionError(message, retryable=False, pause=600)
        # Other 4xx mean the request itself is wrong. 498 is Groq's "at capacity".
        raise TranscriptionError(message, retryable=e.code >= 498 or e.code in (408, 409, 424))
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        raise TranscriptionError("NETWORK: %s" % e, pause=60)


def _retry_after(headers: Any) -> float:
    try:
        return min(6 * 3600.0, max(5.0, float(headers.get("retry-after"))))
    except (TypeError, ValueError, AttributeError):
        return 60.0
