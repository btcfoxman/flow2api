"""Read duration and frame rate from downloaded media, never caller estimates."""
import json
import math
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path


def probe_video(data):
    with tempfile.TemporaryDirectory(prefix="flow-video-probe-") as directory:
        path = Path(directory) / "reference.mp4"
        path.write_bytes(data)
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
                 "-select_streams", "v:0", "-show_entries",
                 "stream=duration,avg_frame_rate,r_frame_rate:format=duration", "-of", "json", str(path)],
                capture_output=True, timeout=20, check=True,
            )
            metadata = json.loads(result.stdout)
            stream = metadata["streams"][0]
            duration_text = stream.get("duration")
            if duration_text in (None, "N/A", "0"):
                duration_text = metadata.get("format", {}).get("duration")
            duration = float(duration_text)
            rate = stream.get("avg_frame_rate")
            if rate in (None, "0/0", "0", "N/A"):
                rate = stream.get("r_frame_rate")
            fps = float(Fraction(rate))
            if not math.isfinite(duration) or not math.isfinite(fps) or duration <= 0 or not 1 <= fps <= 240:
                raise ValueError
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError, ZeroDivisionError):
            raise ValueError("无法读取参考视频的真实时长或帧率，请使用有效的 MP4 视频") from None
    return {"duration": duration, "fps": fps}


def validate_omni_source(duration, requested_seconds):
    # Flow displays integer seconds while containers frequently have a short
    # final frame/audio tail (the captured 5s selection is 5.1s on the wire).
    if not 3.85 <= duration <= 15.15 or abs(duration - requested_seconds) > 0.15 + 1e-9:
        raise ValueError("Omni 1.2 参考视频生成需与源视频同长（4–15 秒）；请调整 duration 或参考视频，服务不会自动截取")
