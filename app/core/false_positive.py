"""Optional, local-only collection of user-labelled wake-word false positives."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import uuid
import wave


class FalsePositiveCollector:
    def __init__(self, directory: Path, sample_rate: int = 16000, seconds: float = 3.0,
                 mark_window: float = 30.0, clock=time.monotonic):
        self.directory = Path(directory)
        self.sample_rate = sample_rate
        self.max_bytes = int(sample_rate * 2 * seconds)
        self.mark_window = mark_window
        self.clock = clock
        self._chunks = deque()
        self._size = 0
        self._candidate = None

    def feed(self, pcm: bytes) -> None:
        if self._candidate and self.clock() - self._candidate["at"] > self.mark_window:
            self._candidate = None
        if not pcm:
            return
        self._chunks.append(pcm)
        self._size += len(pcm)
        while self._size > self.max_bytes:
            excess = self._size - self.max_bytes
            first = self._chunks.popleft()
            if len(first) > excess:
                self._chunks.appendleft(first[excess:])
                self._size -= excess
                break
            self._size -= len(first)

    def wake(self, keyword: str, score=None, threshold=None) -> None:
        self._candidate = {
            "pcm": b"".join(self._chunks), "at": self.clock(),
            "detected_at": datetime.now(timezone.utc).isoformat(),
            "keyword": keyword, "score": score, "threshold": threshold,
        }

    def save_last(self) -> Path | None:
        candidate = self._candidate
        if not candidate or not candidate["pcm"] or self.clock() - candidate["at"] > self.mark_window:
            self._candidate = None
            return None
        self.directory.mkdir(parents=True, exist_ok=True)
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ_") + uuid.uuid4().hex[:8]
        wav_path = self.directory / (name + ".wav")
        metadata_path = self.directory / (name + ".json")
        try:
            with wave.open(str(wav_path), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(self.sample_rate)
                output.writeframes(candidate["pcm"])
            metadata = {k: candidate[k] for k in ("detected_at", "keyword", "score", "threshold")}
            metadata.update({"label": "false_positive", "sample_rate": self.sample_rate,
                             "duration_seconds": len(candidate["pcm"]) / (self.sample_rate * 2)})
            metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            wav_path.unlink(missing_ok=True)
            metadata_path.unlink(missing_ok=True)
            raise
        self._candidate = None
        return wav_path

    def clear(self) -> None:
        self._chunks.clear()
        self._size = 0
        self._candidate = None
