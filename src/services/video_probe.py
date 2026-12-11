"""Probe reference media and adapt source-timed Omni videos before upload."""
import asyncio
import json
import math
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path
from weakref import WeakKeyDictionary


# Bound CPU work across concurrent video requests. Per-loop gates also support
# callers running their own event loops without sharing asyncio primitives.
_retime_slots = WeakKeyDictionary()
RETIME_TIMEOUT_SECONDS = 180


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
        raise ValueError("Omni 1.2 参考视频处理后时长仍与目标不符，请重试或更换参考视频")


async def prepare_omni_source(data, requested_seconds):
    """Keep the full timeline, slowing/speeding video and audio to the target."""
    if (isinstance(requested_seconds, bool)
            or not isinstance(requested_seconds, (int, float))
            or not math.isfinite(requested_seconds)
            or not 4 <= requested_seconds <= 15
            or int(requested_seconds) != requested_seconds):
        raise ValueError("Omni 1.2 目标时长需为 4–15 秒整数")
    original = await asyncio.to_thread(probe_video, data)
    if abs(original["duration"] - requested_seconds) <= 0.15 + 1e-9:
        return data, {**original, "original_duration": original["duration"], "retimed": False, "speed": 1.0}

    speed = original["duration"] / requested_seconds
    tempo = speed
    audio_filters = ["asetpts=PTS-STARTPTS"]
    # Chain within 0.5–2.0 so large changes do not skip audio samples.
    while tempo < 0.5:
        audio_filters.append("atempo=0.5")
        tempo /= 0.5
    while tempo > 2:
        audio_filters.append("atempo=2")
        tempo /= 2
    # apad combined with atempo can stall FFmpeg 8 while accelerating a muxed
    # video/audio input. Preserve its natural retimed audio end; the video and
    # output duration remain bounded independently, including silent inputs.
    audio_filters.extend([f"atempo={tempo:.12g}", f"atrim=duration={requested_seconds}"])
    video_filter = (
        f"setpts=(PTS-STARTPTS)*{requested_seconds / original['duration']:.12g},fps=24,"
        "pad=ceil(iw/2)*2:ceil(ih/2)*2,"
        # Fill only the final fractional-frame gap, then bound the muxed output.
        f"tpad=stop_mode=clone:stop_duration={requested_seconds},trim=duration={requested_seconds}"
    )
    loop = asyncio.get_running_loop()
    slots = _retime_slots.setdefault(loop, asyncio.Semaphore(2))
    async with slots:
        with tempfile.TemporaryDirectory(prefix="flow-video-retime-") as directory:
            input_path = Path(directory) / "source.mp4"
            output_path = Path(directory) / "reference.mp4"
            input_path.write_bytes(data)
            args = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-protocol_whitelist", "file,pipe", "-threads", "2", "-i", str(input_path),
                "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1", "-sn", "-dn",
                "-filter_threads", "1", "-vf", video_filter, "-af", ",".join(audio_filters),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-threads", "2", "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
                "-t", str(requested_seconds), "-movflags", "+faststart", str(output_path),
            ]
            try:
                process = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                )
            except OSError:
                raise RuntimeError("参考视频时长调整无法启动，请检查服务的 FFmpeg 配置") from None
            try:
                await asyncio.wait_for(process.communicate(), timeout=RETIME_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                raise RuntimeError("参考视频时长调整超时，请稍后重试或使用较小的视频") from None
            finally:
                # Cancellation/timeout must not leave an encoder or temp media behind.
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.communicate()
            if process.returncode != 0 or not output_path.is_file() or not output_path.stat().st_size:
                raise RuntimeError("参考视频时长调整失败，请使用有效视频后重试")
            result = output_path.read_bytes()
            try:
                prepared = await asyncio.to_thread(probe_video, result)
                validate_omni_source(prepared["duration"], requested_seconds)
            except ValueError:
                raise RuntimeError("参考视频时长调整后校验失败，请更换视频后重试") from None
    return result, {**prepared, "original_duration": original["duration"], "retimed": True, "speed": speed}
