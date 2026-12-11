"""ffmpeg gdigrab screen recorder with timestamped marks (demo video).

    with Recorder("b_run") as rec:
        rec.mark("first_verify", protect=True)

Writes data/demo/video/clips/<name>.mkv (1920x1080, 30 fps, libx264 ultrafast crf 16) and
clips/<name>.marks.json: {"clip", "start_epoch", "marks": [{"label", "t", ...}], "duration"}.
Stops cleanly by sending 'q' on ffmpeg's stdin."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from common import CLIPS, Abort, ffmpeg_bin, log

_TIME = re.compile(r"^frame=.*?time=(\d+):(\d+):(\d+(?:\.\d+)?)")


def ffmpeg_argv(path: Path, fps: int, size: str, *, mouse: bool) -> list[str]:
    """gdigrab desktop capture; setsar=1 writes square pixels (SAR 1:1, DAR 16:9) into the stream."""
    return [
        ffmpeg_bin(), "-hide_banner", "-y", "-f", "gdigrab", "-framerate", str(fps),
        "-offset_x", "0", "-offset_y", "0", "-video_size", size, "-draw_mouse", "1" if mouse else "0",
        "-i", "desktop", "-vf", "setsar=1", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
        "-pix_fmt", "yuv420p", str(path),
    ]  # fmt: skip


class Recorder:
    def __init__(
        self, name: str, size: str = "1920x1080", fps: int = 30, mouse: bool = False
    ) -> None:
        self.name = name
        self.mouse = mouse  # draw the pointer (clips where a person clicks)
        self.size = size
        self.fps = fps
        self.path = CLIPS / f"{name}.mkv"
        self.marks_path = CLIPS / f"{name}.marks.json"
        self.marks: list[dict[str, Any]] = []
        self._proc: subprocess.Popen[bytes] | None = None
        self._t0: float | None = None
        self._started = threading.Event()
        self._stderr_tail: list[str] = []
        self._last_media = 0.0

    def __enter__(self) -> Recorder:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def start(self) -> None:
        CLIPS.mkdir(parents=True, exist_ok=True)
        argv = ffmpeg_argv(self.path, self.fps, self.size, mouse=self.mouse)
        self._proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        self.start_epoch = time.time()
        threading.Thread(target=self._read_stderr, args=(self._proc,), daemon=True).start()
        if not self._started.wait(15):
            self._proc.kill()
            raise Abort(f"recorder {self.name}: ffmpeg did not start: {self._stderr_tail[-5:]}")
        log(f"rec start {self.name}")

    def _read_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        buf = b""
        while True:
            ch = proc.stderr.read(1)
            if not ch:
                break
            if ch in (b"\r", b"\n"):
                line = buf.decode("utf-8", "replace")
                buf = b""
                m = _TIME.match(line)
                if m:
                    # Media time of the frames encoded so far; a stats line can only lag the
                    # grab, so the smallest (wall - media) is the closest estimate of frame 0.
                    media = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    t0 = time.monotonic() - media
                    self._t0 = t0 if self._t0 is None else min(self._t0, t0)
                    self._last_media = media
                    self._started.set()
                self._stderr_tail = (self._stderr_tail + [line])[-20:]
            else:
                buf += ch

    def now(self) -> float:
        if self._t0 is None:
            raise Abort(f"recorder {self.name} not started")
        return time.monotonic() - self._t0

    def mark(self, label: str, at: float | None = None, **extra: Any) -> float:
        """Mark now, or at a past time.monotonic() value `at` (when a watched line arrived)."""
        mono = time.monotonic() if at is None else at
        t = round(mono - (self._t0 or mono), 3)
        self.marks.append({"label": label, "mono": mono, **extra})
        log(f"mark {self.name}:{label} @ {t:.1f}s")
        return t

    def stop(self) -> None:
        if self._proc is None:
            return
        proc, self._proc = self._proc, None
        assert proc.stdin is not None
        try:
            proc.stdin.write(b"q\n")
            proc.stdin.flush()
        except OSError:
            pass  # ffmpeg already exited; the returncode check below reports it
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            raise Abort(f"recorder {self.name}: ffmpeg ignored 'q'") from exc
        t0 = self._t0 or 0.0
        marks = [
            {"label": m["label"], "t": round(m["mono"] - t0, 3),
             **{k: v for k, v in m.items() if k not in ("label", "mono")}}
            for m in self.marks
        ]  # fmt: skip
        duration = round(self._last_media, 3)
        Path(self.marks_path).write_text(
            json.dumps(
                {"clip": self.name, "start_epoch": self.start_epoch, "duration": duration,
                 "marks": marks}, indent=2,
            ),
            encoding="utf-8",
        )  # fmt: skip
        log(f"rec stop {self.name} ({duration:.1f}s, exit {proc.returncode})")
        if proc.returncode not in (0, 255):
            raise Abort(
                f"recorder {self.name}: ffmpeg exit {proc.returncode}: {self._stderr_tail[-3:]}"
            )
