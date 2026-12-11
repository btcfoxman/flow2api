import json
from unittest.mock import patch

import pytest

from src.core.omni12 import plan_request
from src.core.account_tiers import supports_model_for_tier
from src.core.models import Task
from src.services.flow_angular import build_video_rpc
from src.services.generation_handler import GenerationHandler, MODEL_CONFIG
from src.services.video_probe import probe_video, validate_omni_source


def plan(**kwargs):
    return plan_request({"model": "omni-flash-1.2", "prompt": "A blue sphere moves", **kwargs})


@pytest.mark.parametrize("params,key", [
    ({"duration": 15}, "macaron_cookie_t2v_15s"),
    ({"input_reference": "https://example.test/a.png"}, "macaron_cookie_i2v_4s"),
    ({"first_frame_url": "https://example.test/a.png", "last_frame_url": "https://example.test/b.png"}, "macaron_cookie_i2v_fl_4s"),
    ({"content": [{"type": "image_url", "image_url": {"url": "https://example.test/a.png"}, "role": "first_frame"},
                 {"type": "image_url", "image_url": {"url": "https://example.test/b.png"}, "role": "last_frame"}]}, "macaron_cookie_i2v_fl_4s"),
    ({"images": ["https://example.test/a.png"]}, "macaron_cookie_r2v_4s"),
    ({"video_url": "https://example.test/v.mp4", "duration": 5}, "omni12_edit_5s"),
])
def test_public_modes(params, key):
    assert plan(**params)["model"] == key


@pytest.mark.parametrize("params", [
    {"duration": 3}, {"duration": 16}, {"duration": float("nan")}, {"duration": True},
    {"resolution": "1080p"}, {"ratio": "1:1"},
    {"mode": "t2v", "images": ["a"]}, {"last_frame_url": "b"},
    {"mode": "i2v", "images": ["a", "b"], "duration": 11},
    {"video_urls": ["a", "b"]}, {"video": "v", "images": list("abcdef")},
    {"images": list("abcdefghijk")},
])
def test_unsupported_inputs_are_not_silently_dropped(params):
    with pytest.raises(ValueError):
        plan(**params)


@pytest.mark.parametrize("duration,seconds", [(5.1, 5), (4, 4), (15, 15)])
def test_source_duration_tolerance(duration, seconds):
    validate_omni_source(duration, seconds)


@pytest.mark.parametrize("duration,seconds", [(2, 4), (5.3, 5), (16, 15), (float("nan"), 5)])
def test_prepared_source_must_match_requested_duration(duration, seconds):
    with pytest.raises(ValueError):
        validate_omni_source(duration, seconds)


def test_probe_uses_actual_duration_and_fps():
    with patch("src.services.video_probe.subprocess.run") as run:
        run.return_value.stdout = json.dumps({"streams": [{"duration": "5.100", "avg_frame_rate": "0/0", "r_frame_rate": "30/1"}]}).encode()
        assert probe_video(b"mock bytes") == {"duration": 5.1, "fps": 30}
        assert run.call_args.kwargs["timeout"] == 20
        assert "file,pipe" in run.call_args.args[0]


@pytest.mark.parametrize("variant,rpc,count", [("t2v", "YhhmEf", 5), ("i2v", "eb1hJf", 6), ("i2v_fl", "nprQif", 7)])
def test_wire_shape_matches_successful_browser_captures(variant, rpc, count):
    request = {"videoModelKey": f"macaron_cookie_{variant}_4s", "aspectRatio": "VIDEO_ASPECT_RATIO_PORTRAIT", "textInput": {"prompt": "p"}}
    if variant.startswith("i2v"):
        request["startImage"] = {"mediaId": "start"}
    if variant == "i2v_fl":
        request["endImage"] = {"mediaId": "end"}
    actual, payload = build_video_rpc({"clientContext": {"projectId": "project", "recaptchaContext": {"token": "test"}}, "requests": [request]})
    assert actual == rpc
    assert len(payload[0][0]) == count
    assert payload[0][0][2] == 1


def test_source_video_wire_duration_and_mentions():
    request = {"videoModelKey": "macaron_cookie_edit", "aspectRatio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
               "textInput": {"prompt": "参考@视频1 和 @图片1"}, "referenceImages": [{"mediaId": "img"}],
               "videoInput": {"mediaId": "source", "startFrameIndex": 0, "endFrameIndex": round(5.1 * 30), "sourceDurationNanos": 5100000000}}
    rpc, payload = build_video_rpc({"clientContext": {"projectId": "project", "recaptchaContext": {"token": "test"}}, "requests": [request]})
    assert rpc == "jIps6"
    assert payload[0][0][0] == [None, "source", 0, 153, None, [], [5, 100000000]]
    assert [None, [["source", "@视频1"]]] in payload[0][0][1][2][0]


def test_duration_tiers_and_credit_reservation():
    for seconds in range(4, 16):
        key = f"omni12_edit_{seconds}s"
        assert not supports_model_for_tier(key, "PAYGATE_TIER_NOT_PAID")
        assert supports_model_for_tier(key, "PAYGATE_TIER_ONE")
        assert supports_model_for_tier(f"macaron_cookie_t2v_{seconds}s", "PAYGATE_TIER_NOT_PAID") == (seconds <= 10)
    assert MODEL_CONFIG["macaron_cookie_t2v_15s"]["credit_cost"] == 60


def test_completed_receipt_survives_task_serialization_and_is_not_premature():
    handler = GenerationHandler.__new__(GenerationHandler)
    task = Task(task_id="op-test", token_id=1, model="omni12_edit_5s", prompt="p", status="completed", progress=100,
                result_urls=["https://example.test/result.mp4"], operations=[{"operation": {"name": "op-test"},
                    "billing_usage": {"version": 1, "input_video_seconds": 5.1, "input_video_seconds_source": "upstream"}, "output_seconds": 5}])
    restored = Task.model_validate_json(task.model_dump_json())
    result = handler._task_to_video_payload(restored)
    assert result["billing_usage"]["input_video_seconds"] == 5.1
    assert result["seconds"] == "5"
    restored.status = "processing"
    assert "billing_usage" not in handler._task_to_video_payload(restored)
