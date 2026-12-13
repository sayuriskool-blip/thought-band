"""Groq Whisper transcription over plain urllib (no third-party packages)."""

import json
import subprocess
import os
import uuid
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

URL = "https://api.groq.com/openai/v1/audio/transcriptions"
KEYCHAIN_SERVICE = "thought-band-groq"


class TranscriptionError(Exception):
    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


def api_key() -> Optional[str]:
    """GROQ_API_KEY env var, else the macOS Keychain item 'thought-band-groq'."""
    key = os.environ.get("GROQ_API_KEY")
    if key:
        return key.strip()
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
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        # 4xx other than rate limiting means the request itself is wrong.
        retryable = e.code == 429 or e.code >= 500
        raise TranscriptionError("HTTP %d: %s" % (e.code, detail), retryable=retryable)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise TranscriptionError("NETWORK: %s" % e)
