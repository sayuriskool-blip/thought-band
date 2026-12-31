"""Runs faster-whisper in its own process, started by local_whisper.py. Not imported by the server.

Needs the separate environment from tools/setup_local_transcriber.ps1. One JSON object per line:
  in:  {"audio": path, "language": "en", "prompt": null}
  out: {"ready": true} once, then per request {"result": {...}} or {"error": text, "oom": bool}

  python whisper_child.py --download DIR     fetch the model once (the only step that uses the internet)
"""

import argparse
import glob
import json
import os
import queue
import sys
import threading

RATE = 16000


def add_cuda_dlls() -> None:
    """Windows: use the CUDA libraries installed as packages in this environment, not a system-wide CUDA."""
    if os.name != "nt":
        return
    for d in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
        os.add_dll_directory(d)
        os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]


def level(audio) -> float:
    """Loudness of the louder parts: 95th percentile of 100 ms RMS values."""
    import numpy as np
    n = max(1, len(audio) // 1600)
    return float(np.percentile([np.sqrt(np.mean(p ** 2)) for p in np.array_split(audio, n)], 95)) if len(audio) else 0.0


def transcribe(model, req: dict) -> dict:
    import numpy as np
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    audio = decode_audio(req["audio"], sampling_rate=RATE)
    duration = len(audio) / RATE
    loud = level(audio)
    # Whispered speech is so quiet that the speech detector misses it, so bring it up to normal level first.
    if 0 < loud < 0.05:
        audio = np.clip(audio * min(0.05 / loud, 100.0), -1.0, 1.0)
    # Low threshold: better to pass a noise to Whisper than to drop a whisper.
    vad = dict(threshold=0.3, min_silence_duration_ms=1000, speech_pad_ms=400)
    speech = get_speech_timestamps(audio, VadOptions(**vad))
    # Say which parts were left out as "no speech", so nothing is dropped silently.
    skipped, at = [], 0
    for s in speech + [{"start": len(audio), "end": len(audio)}]:
        if s["start"] - at >= 2 * RATE:
            skipped.append({"start": round(at / RATE, 2), "end": round(s["start"] / RATE, 2)})
        at = s["end"]
    segments = []
    if speech:
        found, _ = model.transcribe(
            audio, language=req.get("language"), initial_prompt=req.get("prompt"), beam_size=5,
            condition_on_previous_text=False,  # stops one mistake from repeating through a long recording
            vad_filter=True, vad_parameters=vad)
        for s in found:
            segments.append({"id": len(segments), "start": round(s.start, 2), "end": round(s.end, 2), "text": s.text,
                             "avg_logprob": round(s.avg_logprob, 4), "no_speech_prob": round(s.no_speech_prob, 4),
                             "compression_ratio": round(s.compression_ratio, 4)})
    return {"text": "".join(s["text"] for s in segments).strip(), "segments": segments,
            "duration": round(duration, 2), "language": req.get("language"), "level": round(loud, 5),
            "skipped": skipped}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--download")
    p.add_argument("--model")
    p.add_argument("--device", default="cuda")
    p.add_argument("--compute-type", default="float16")
    a = p.parse_args()
    if a.download:
        from faster_whisper import download_model
        print(download_model(a.model or "large-v3", output_dir=a.download))
        return
    # Libraries may print; keep the real stdout for our messages only.
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)

    def say(obj: dict) -> None:
        out.write(json.dumps(obj) + "\n")
        out.flush()

    requests: "queue.Queue[str]" = queue.Queue()

    def read() -> None:
        for line in sys.stdin:
            requests.put(line)
        os._exit(0)  # the server closed the pipe or died: free the GPU at once
    threading.Thread(target=read, daemon=True).start()

    def failed(e: Exception) -> None:
        text = "%s: %s" % (type(e).__name__, e)
        say({"error": text[:500], "oom": "out of memory" in text.lower() or isinstance(e, MemoryError)})

    add_cuda_dlls()
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(a.model, device=a.device, compute_type=a.compute_type, local_files_only=True)
    except Exception as e:
        failed(e)
        sys.exit(1)
    say({"ready": True})
    while True:
        req = json.loads(requests.get())
        try:
            say({"result": transcribe(model, req)})
        except Exception as e:
            failed(e)


if __name__ == "__main__":
    main()
