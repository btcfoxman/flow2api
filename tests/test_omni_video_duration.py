import asyncio
import array
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from src.api.routes import _normalize_video_create_payload
from src.services.generation_handler import GenerationHandler, MODEL_CONFIG
from src.services import video_probe


@pytest.fixture(autouse=True)
def bound_test_encode_time(monkeypatch):
    # These 64x48 fixtures encode in well under a second. A stalled encoder
    # should report its own failure before the complete CI suite is killed.
    monkeypatch.setattr(video_probe, "RETIME_TIMEOUT_SECONDS", 15)


@pytest.fixture
def source_clip(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are required for media integration tests")

    def create(seconds, audio=True):
        path = tmp_path / f"source-{seconds}-{audio}.mp4"
        args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"color=red:s=64x48:r=24:d={seconds}"]
        if audio:
            args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}"]
        # Red first half, blue second half: verifies the whole timeline is retimed.
        args += ["-vf", f"drawbox=color=blue:t=fill:enable='gte(t,{seconds / 2})'",
                 "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p"]
        if audio:
            args += ["-c:a", "aac"]
        subprocess.run([*args, "-t", str(seconds), str(path)], check=True, capture_output=True, timeout=30)
        return path.read_bytes()

    return create


@pytest.mark.asyncio
@pytest.mark.parametrize("source_seconds,target,audio", [(6, 8, True), (8, 4, True), (2, 15, True), (18, 4, True), (6, 8, False)])
async def test_retime_preserves_timeline_and_audio(source_clip, tmp_path, source_seconds, target, audio):
    original = source_clip(source_seconds, audio)
    result, metadata = await video_probe.prepare_omni_source(original, target)
    assert result != original
    assert metadata["retimed"] is True
    assert metadata["original_duration"] == pytest.approx(source_seconds, abs=0.05)
    assert metadata["duration"] == pytest.approx(target, abs=0.05)
    assert metadata["speed"] == pytest.approx(source_seconds / target, abs=0.01)
    path = tmp_path / "retimed.mp4"
    path.write_bytes(result)
    info = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, timeout=20,
    ).stdout)
    streams = {stream["codec_type"]: stream for stream in info["streams"]}
    assert (streams["video"]["width"], streams["video"]["height"]) == (64, 48)
    assert float(info["format"]["duration"]) == pytest.approx(target, abs=0.15)
    assert ("audio" in streams) is audio
    if audio:
        assert float(streams["audio"]["duration"]) == pytest.approx(target, abs=0.15)
        # atempo must preserve pitch, not lower/raise it with the playback rate.
        pcm = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", "0.5", "-i", str(path), "-t", "1", "-vn",
             "-ac", "1", "-ar", "48000", "-f", "s16le", "pipe:1"],
            check=True, capture_output=True, timeout=20,
        ).stdout
        samples = array.array("h", pcm)
        crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
        assert crossings == pytest.approx(440, abs=12)
    for position, expected in [(0.25, "red"), (0.65, "blue"), (0.95, "blue")]:
        frame = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(target * position), "-i", str(path),
             "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
            check=True, capture_output=True, timeout=20,
        ).stdout
        assert len(frame) == 64 * 48 * 3
        r, g, b = frame[:3]
        assert (r > 200 and b < 30) if expected == "red" else (b > 200 and r < 30)


@pytest.mark.asyncio
async def test_matching_duration_preserves_original_bytes_without_transcoding(source_clip):
    original = source_clip(5.1)
    with patch.object(asyncio, "create_subprocess_exec") as launch:
        result, metadata = await video_probe.prepare_omni_source(original, 5)
    assert result is original
    assert metadata["retimed"] is False
    launch.assert_not_called()


@pytest.mark.asyncio
async def test_mismatched_duration_is_accepted_without_transcoding_in_api(source_clip):
    original = source_clip(6)
    with patch("src.api.routes._load_video_bytes_from_uri", AsyncMock(return_value=(original, "video/mp4", "original.mp4"))), \
         patch.object(asyncio, "create_subprocess_exec") as launch:
        normalized = await _normalize_video_create_payload({
            "model": "omni-flash-1.2", "prompt": "A blue sphere", "duration": 8,
            "video_url": "https://example.test/reference.mp4",
        })
    assert normalized.model == "omni12_edit_8s"
    assert normalized.video_bytes == original
    launch.assert_not_called()


@pytest.mark.asyncio
async def test_corrupt_video_is_still_rejected_before_queueing():
    with patch("src.api.routes._load_video_bytes_from_uri", AsyncMock(return_value=(b"invalid", "video/mp4", "bad.mp4"))):
        with pytest.raises(HTTPException) as exc:
            await _normalize_video_create_payload({
                "model": "omni-flash-1.2", "prompt": "A blue sphere", "duration": 8,
                "video_url": "https://example.test/reference.mp4",
            })
    assert exc.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "encoder_missing", "upstream_duration_mismatch"])
async def test_generation_uses_only_verified_retimed_media(source_clip, failure):
    original = source_clip(6)
    handler = GenerationHandler.__new__(GenerationHandler)
    handler._update_request_log_progress = AsyncMock()
    uploaded = {}

    async def upload(**kwargs):
        uploaded.update(kwargs)
        return {"mediaServerId": "retimed-media", "transport": "angular"}

    async def uploaded_duration(*args):
        if failure == "upstream_duration_mismatch":
            return 6 * 10**9
        return round(video_probe.probe_video(uploaded["video_bytes"])["duration"] * 10**9)

    handler.flow_client = SimpleNamespace(
        upload_video_with_metadata=upload,
        wait_uploaded_video_ready=AsyncMock(),
        get_source_video_duration_ns=uploaded_duration,
        generate_video_edit_video=AsyncMock(return_value={"operations": []}),
    )
    trace = {}

    async def generate():
        async for _ in handler._handle_video_generation(
            token=SimpleNamespace(id=1, at="test", st="test", user_paygate_tier="PAYGATE_TIER_ONE", video_concurrency=1),
            project_id="project", model_config=dict(MODEL_CONFIG["omni12_edit_8s"]),
            prompt="A blue sphere", images=[], stream=False, video_bytes=original,
            video_mime_type="video/webm", video_file_name="original.webm", perf_trace=trace,
        ):
            pass

    if failure == "encoder_missing":
        with patch.object(asyncio, "create_subprocess_exec", side_effect=FileNotFoundError("ffmpeg")):
            with pytest.raises(RuntimeError, match="FFmpeg"):
                await generate()
        assert not uploaded
        handler.flow_client.generate_video_edit_video.assert_not_awaited()
        return
    if failure == "upstream_duration_mismatch":
        with pytest.raises(ValueError, match="Omni 1.2"):
            await generate()
        handler.flow_client.generate_video_edit_video.assert_not_awaited()
        return
    await generate()
    assert uploaded["video_bytes"] != original
    assert uploaded["mime_type"] == "video/mp4"
    assert uploaded["file_name"].endswith(".mp4")
    submitted = handler.flow_client.generate_video_edit_video.await_args.kwargs
    assert submitted["video_media_id"] == "retimed-media"
    assert submitted["source_duration_ns"] == pytest.approx(8 * 10**9, abs=50_000_000)
    assert submitted["video_end_frame_index"] == 8 * 24
    adjustment = trace["video_generation"]["reference_video_processing"]
    assert adjustment["original_duration"] == pytest.approx(6)
    assert adjustment["duration"] == pytest.approx(8)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "cancelled", "encoder_failed"])
async def test_failed_or_cancelled_encoder_is_reaped_and_temp_files_removed(failure):
    created = []
    process = SimpleNamespace(returncode=None)

    async def communicate():
        if process.returncode is not None:
            return b"", b""
        if failure == "timeout":
            raise asyncio.TimeoutError()
        if failure == "cancelled":
            raise asyncio.CancelledError()
        process.returncode = 1
        return b"", b"private media path or decoder details must not escape"

    process.communicate = AsyncMock(side_effect=communicate)
    process.kill = Mock(side_effect=lambda: setattr(process, "returncode", -9))

    async def launch(*args, **kwargs):
        created.append(Path(args[-1]).parent)
        return process

    expected = asyncio.CancelledError if failure == "cancelled" else RuntimeError
    with patch.object(video_probe, "probe_video", return_value={"duration": 6.0, "fps": 24.0}), \
         patch.object(asyncio, "create_subprocess_exec", side_effect=launch):
        with pytest.raises(expected) as exc:
            await video_probe.prepare_omni_source(b"video bytes", 8)
    assert created and all(not path.exists() for path in created)
    assert "private media path" not in str(exc.value)
    if failure != "encoder_failed":
        process.kill.assert_called_once()
        assert process.communicate.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [3, 16, True, float("nan"), 4.5])
async def test_invalid_target_is_rejected_before_processing(target):
    with patch.object(video_probe, "probe_video") as probe:
        with pytest.raises(ValueError):
            await video_probe.prepare_omni_source(b"video bytes", target)
    probe.assert_not_called()
