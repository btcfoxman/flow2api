"""Generation handler for Flow2API"""
import asyncio
import base64
import json
import math
import time
from pathlib import Path
from typing import Optional, AsyncGenerator, List, Dict, Any, Set
from ..core.logger import debug_logger
from ..core.generation_errors import NativeSessionError, is_native_session_error, is_upstream_authentication_error
from ..core.config import config
from ..core.flow_image_models import flow_image_model_configs
from ..core.async_queue import (
    AsyncQueueDeferred, AsyncQueueExpired, QUEUE_TIMEOUT_MESSAGE,
    can_defer_queued_submission, queued_task_id,
)
from .flow_angular import AngularProtocolError, AngularRpcRejected, AngularSubmissionUncertain, video_frame_crop
from .flow_async_image import AngularImageTaskFailed, requires_authenticated_image_download
from .flow_video_download import requires_flow_video_download
from .image_preparation import upload_ordered
from ..core.credits import (
    is_quota_exhausted_error,
    quota_exhausted_message,
)
from ..core.media_errors import (
    is_media_invalid_argument_error,
    is_media_policy_error,
    is_media_traffic_error,
    is_media_transport_error,
    is_project_image_upload_error,
    is_project_image_upload_invalid_argument_error,
    media_generation_failure_reason,
    media_generation_failure_response,
    media_service_unavailable_message,
    project_image_upload_failure_response,
    sanitize_public_error_message,
)
from ..core.monitoring import record_generation_result
from ..core.models import Task, RequestLog
from ..core.account_tiers import (
    PAYGATE_TIER_NOT_PAID,
    get_paygate_tier_label,
    get_required_paygate_tier_for_model,
    normalize_user_paygate_tier,
    supports_model_for_tier,
)
from .file_cache import FileCache
from .watermark_processor import WatermarkProcessor
from .image_watermark_processor import ImageWatermarkProcessor
from .result_storage import ResultStorage
from .s3_center import ResultStorageError
from ..core.result_urls import rewrite_result_url


MAX_QUOTA_ACCOUNT_SWITCHES = 2


# Model configuration
MODEL_CONFIG = {
    # 图片生成 - GEM_PIX_2 (Gemini 3.0 Pro)
    "gemini-3.0-pro-image-landscape": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE"
    },
    "gemini-3.0-pro-image-portrait": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT"
    },
    "gemini-3.0-pro-image-square": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE"
    },
    "gemini-3.0-pro-image-four-three": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE"
    },
    "gemini-3.0-pro-image-three-four": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR"
    },

    # 图片生成 - GEM_PIX_2 (Gemini 3.0 Pro) 2K 放大版
    "gemini-3.0-pro-image-landscape-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.0-pro-image-portrait-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.0-pro-image-square-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.0-pro-image-four-three-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.0-pro-image-three-four-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },

    # 图片生成 - GEM_PIX_2 (Gemini 3.0 Pro) 4K 放大版
    "gemini-3.0-pro-image-landscape-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },
    "gemini-3.0-pro-image-portrait-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },
    "gemini-3.0-pro-image-square-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },
    "gemini-3.0-pro-image-four-three-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },
    "gemini-3.0-pro-image-three-four-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },

    # 图片生成 - IMAGEN_3_5 (Imagen 4.0)
    "imagen-4.0-generate-preview-landscape": {
        "type": "image",
        "model_name": "IMAGEN_3_5",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE"
    },
    "imagen-4.0-generate-preview-portrait": {
        "type": "image",
        "model_name": "IMAGEN_3_5",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT"
    },

    # 图片生成 - NARWHAL (新版)
    "gemini-3.1-flash-image-landscape": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE"
    },
    "gemini-3.1-flash-image-portrait": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT"
    },
    "gemini-3.1-flash-image-square": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE"
    },
    "gemini-3.1-flash-image-four-three": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE"
    },
    "gemini-3.1-flash-image-three-four": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR"
    },
    "gemini-3.1-flash-image-landscape-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.1-flash-image-portrait-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.1-flash-image-square-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.1-flash-image-four-three-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.1-flash-image-three-four-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K"
    },
    "gemini-3.1-flash-image-landscape-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },
    "gemini-3.1-flash-image-portrait-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },
    "gemini-3.1-flash-image-square-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },
    "gemini-3.1-flash-image-four-three-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },
    "gemini-3.1-flash-image-three-four-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K"
    },

    # ========== 文生视频 (T2V - Text to Video) ==========
    # 不支持上传图片，只使用文本提示词生成

    # veo_3_1_t2v_fast_portrait (竖屏)
    # 上游模型名: veo_3_1_t2v_fast_portrait
    "veo_3_1_t2v_fast_portrait": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False
    },
    # veo_3_1_t2v_fast_landscape (横屏)
    # 上游模型名: veo_3_1_t2v_fast
    "veo_3_1_t2v_fast_landscape": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False
    },

    # veo_3_1_t2v_fast_ultra (横竖屏)
    "veo_3_1_t2v_fast_portrait_ultra": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False
    },
    "veo_3_1_t2v_fast_ultra": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False
    },

    # veo_3_1_t2v_fast_ultra_relaxed (横竖屏)
    "veo_3_1_t2v_fast_portrait_ultra_relaxed": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False
    },
    "veo_3_1_t2v_fast_ultra_relaxed": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False
    },

    # veo_3_1_t2v (横竖屏)
    "veo_3_1_t2v_portrait": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False
    },
    "veo_3_1_t2v_landscape": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False
    },
    # veo_3_1_t2v_lite (横竖屏，来自 labs.google.har)
    "veo_3_1_t2v_lite_portrait": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False
    },
    "veo_3_1_t2v_lite_landscape": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False
    },

    # ========== 首尾帧模型 (I2V - Image to Video) ==========
    # 支持1-2张图片：1张作为首帧，2张作为首尾帧

    # veo_3_1_i2v_s_fast_fl (需要新增横竖屏)
    "veo_3_1_i2v_s_fast_portrait_fl": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2
    },
    "veo_3_1_i2v_s_fast_fl": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2
    },

    # veo_3_1_i2v_s_fast_ultra (横竖屏)
    "veo_3_1_i2v_s_fast_portrait_ultra_fl": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2
    },
    "veo_3_1_i2v_s_fast_ultra_fl": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2
    },

    # veo_3_1_i2v_s_fast_ultra_relaxed (需要新增横竖屏)
    "veo_3_1_i2v_s_fast_portrait_ultra_relaxed": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2
    },
    "veo_3_1_i2v_s_fast_ultra_relaxed": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2
    },

    # veo_3_1_i2v_s (需要新增横竖屏)
    "veo_3_1_i2v_s_portrait": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2
    },
    "veo_3_1_i2v_s_landscape": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2
    },
    # veo_3_1_i2v_lite (横竖屏，仅首帧，来自 labs.google.har)
    "veo_3_1_i2v_lite_portrait": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 1,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False
    },
    "veo_3_1_i2v_lite_landscape": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 1,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False
    },
    # veo_3_1_interpolation_lite (横竖屏，首尾帧，来自 labs.google.har)
    "veo_3_1_interpolation_lite_portrait": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_interpolation_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 2,
        "max_images": 2,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False
    },
    "veo_3_1_interpolation_lite_landscape": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_interpolation_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 2,
        "max_images": 2,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False
    },

    # ========== 多图生成 (R2V - Reference Images to Video) ==========
    # 当前上游协议最多支持 3 张参考图

    # veo_3_1_r2v_fast (横竖屏)
    "veo_3_1_r2v_fast_portrait": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3
    },
    "veo_3_1_r2v_fast": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3
    },

    # veo_3_1_r2v_fast_ultra (横竖屏)
    "veo_3_1_r2v_fast_portrait_ultra": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3
    },
    "veo_3_1_r2v_fast_ultra": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3
    },

    # veo_3_1_r2v_fast_ultra_relaxed (横竖屏)
    "veo_3_1_r2v_fast_portrait_ultra_relaxed": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3
    },
    "veo_3_1_r2v_fast_ultra_relaxed": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3
    },

    # ========== 视频放大 (Video Upsampler) ==========
    # 仅 3.1 支持，需要先生成视频后再放大，可能需要 30 分钟

    # T2V 4K 放大版
    "veo_3_1_t2v_fast_portrait_4k": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "upsample": {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
    },
    "veo_3_1_t2v_fast_4k": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "upsample": {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
    },
    "veo_3_1_t2v_fast_portrait_ultra_4k": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "upsample": {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
    },
    "veo_3_1_t2v_fast_ultra_4k": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "upsample": {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
    },

    # T2V 1080P 放大版
    "veo_3_1_t2v_fast_portrait_1080p": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "upsample": {"resolution": "VIDEO_RESOLUTION_1080P", "model_key": "veo_3_1_upsampler_1080p"}
    },
    "veo_3_1_t2v_fast_1080p": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "upsample": {"resolution": "VIDEO_RESOLUTION_1080P", "model_key": "veo_3_1_upsampler_1080p"}
    },
    "veo_3_1_t2v_fast_portrait_ultra_1080p": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "upsample": {"resolution": "VIDEO_RESOLUTION_1080P", "model_key": "veo_3_1_upsampler_1080p"}
    },
    "veo_3_1_t2v_fast_ultra_1080p": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "upsample": {"resolution": "VIDEO_RESOLUTION_1080P", "model_key": "veo_3_1_upsampler_1080p"}
    },

    # I2V 4K 放大版
    "veo_3_1_i2v_s_fast_portrait_ultra_fl_4k": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
        "upsample": {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
    },
    "veo_3_1_i2v_s_fast_ultra_fl_4k": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
        "upsample": {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
    },

    # I2V 1080P 放大版
    "veo_3_1_i2v_s_fast_portrait_ultra_fl_1080p": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
        "upsample": {"resolution": "VIDEO_RESOLUTION_1080P", "model_key": "veo_3_1_upsampler_1080p"}
    },
    "veo_3_1_i2v_s_fast_ultra_fl_1080p": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
        "upsample": {"resolution": "VIDEO_RESOLUTION_1080P", "model_key": "veo_3_1_upsampler_1080p"}
    },

    # R2V 4K 放大版
    "veo_3_1_r2v_fast_portrait_ultra_4k": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "upsample": {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
    },
    "veo_3_1_r2v_fast_ultra_4k": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "upsample": {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
    },

    # R2V 1080P 放大版
    "veo_3_1_r2v_fast_portrait_ultra_1080p": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "upsample": {"resolution": "VIDEO_RESOLUTION_1080P", "model_key": "veo_3_1_upsampler_1080p"}
    },
    "veo_3_1_r2v_fast_ultra_1080p": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "upsample": {"resolution": "VIDEO_RESOLUTION_1080P", "model_key": "veo_3_1_upsampler_1080p"}
    },

    # ========== 视频续写 (Extend - Video Continuation) ==========
    # 基于已生成的视频续写7秒，最多续写20次（最长148秒）
    # 需要提供源视频的 mediaGenerationId

    # VEO 3.1 Extend (横竖屏)
    "veo_3_1_extend_portrait": {
        "type": "video",
        "video_type": "extend",
        "model_key": "veo_3_1_extend_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "requires_video_id": True,
    },
    "veo_3_1_extend": {
        "type": "video",
        "video_type": "extend",
        "model_key": "veo_3_1_extend_fast_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "requires_video_id": True,
    },
}


def _make_t2v_config(
    model_key: str,
    aspect_ratio: str,
    *,
    use_v2_model_config: bool = False,
    allow_tier_upgrade: bool = True,
    upsample: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "type": "video",
        "video_type": "t2v",
        "model_key": model_key,
        "aspect_ratio": aspect_ratio,
        "supports_images": False,
    }
    if use_v2_model_config:
        cfg["use_v2_model_config"] = True
    if not allow_tier_upgrade:
        cfg["allow_tier_upgrade"] = False
    if upsample:
        cfg["upsample"] = upsample
    return cfg


def _make_i2v_config(
    model_key: str,
    aspect_ratio: str,
    *,
    min_images: int = 1,
    max_images: int = 2,
    use_v2_model_config: bool = False,
    allow_tier_upgrade: bool = True,
    upsample: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "type": "video",
        "video_type": "i2v",
        "model_key": model_key,
        "aspect_ratio": aspect_ratio,
        "supports_images": True,
        "min_images": min_images,
        "max_images": max_images,
    }
    if use_v2_model_config:
        cfg["use_v2_model_config"] = True
    if not allow_tier_upgrade:
        cfg["allow_tier_upgrade"] = False
    if upsample:
        cfg["upsample"] = upsample
    return cfg


def _make_abra_r2v_config(
    model_key: str,
    output_resolution: str = "VIDEO_RESOLUTION_720P",
    credit_cost: int = 15,
) -> Dict[str, Any]:
    return {
        "type": "video",
        "video_type": "r2v",
        "model_key": model_key,
        "output_resolution": output_resolution,
        "credit_cost": credit_cost,
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 7,
        "use_v2_model_config": True,
        "suppress_scene_id_metadata": True,
        "allow_aspect_ratio_override": True,
    }


def _make_abra_t2v_config(
    model_key: str,
    output_resolution: str = "VIDEO_RESOLUTION_720P",
    credit_cost: int = 15,
) -> Dict[str, Any]:
    return {
        "type": "video",
        "video_type": "t2v",
        "model_key": model_key,
        "output_resolution": output_resolution,
        "credit_cost": credit_cost,
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "use_v2_model_config": True,
        "allow_aspect_ratio_override": True,
    }


def _make_abra_i2v_config(
    model_key: str,
    *,
    output_resolution: str = "VIDEO_RESOLUTION_720P",
    first_last: bool = False,
    credit_cost: int = 15,
) -> Dict[str, Any]:
    image_count = 2 if first_last else 1
    return {
        "type": "video",
        "video_type": "i2v",
        "model_key": model_key,
        "output_resolution": output_resolution,
        "credit_cost": credit_cost,
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": image_count,
        "max_images": image_count,
        "use_v2_model_config": True,
        "allow_aspect_ratio_override": True,
    }


def _make_abra_edit_config(
    model_key: str = "abra_edit",
    output_resolution: str = "VIDEO_RESOLUTION_720P",
    credit_cost: int = 20,
) -> Dict[str, Any]:
    return {
        "type": "video",
        "video_type": "v2v",
        "model_key": model_key,
        "output_resolution": output_resolution,
        "credit_cost": credit_cost,
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 5,
        "requires_video_input": True,
        "allow_tier_upgrade": False,
        "allow_aspect_ratio_override": True,
    }


def _apply_veo_3_1_model_updates():
    """Keep the public aliases aligned with the current Veo 3.1 model families."""
    landscape = "VIDEO_ASPECT_RATIO_LANDSCAPE"
    portrait = "VIDEO_ASPECT_RATIO_PORTRAIT"

    def add_alias(alias: str, target: str):
        MODEL_CONFIG[alias] = dict(MODEL_CONFIG[target])

    # Non-fast/non-lite Veo 3.1 aliases must call Quality upstream keys.
    MODEL_CONFIG["veo_3_1_t2v_landscape"].update({"model_key": "veo_3_1_t2v"})
    MODEL_CONFIG["veo_3_1_t2v_portrait"].update({"model_key": "veo_3_1_t2v_portrait"})
    MODEL_CONFIG["veo_3_1_i2v_s_landscape"].update({"model_key": "veo_3_1_i2v_s_fl"})
    MODEL_CONFIG["veo_3_1_i2v_s_portrait"].update({"model_key": "veo_3_1_i2v_s_portrait_fl"})
    MODEL_CONFIG["veo_3_1_extend"].update({"model_key": "veo_3_1_extend_landscape"})
    MODEL_CONFIG["veo_3_1_extend_portrait"].update({"model_key": "veo_3_1_extend_portrait"})

    for seconds in (4, 6):
        suffix = f"{seconds}s"

        # T2V duration variants.
        MODEL_CONFIG[f"veo_3_1_t2v_fast_{suffix}"] = _make_t2v_config(
            f"veo_3_1_t2v_fast_{suffix}", landscape
        )
        MODEL_CONFIG[f"veo_3_1_t2v_fast_portrait_{suffix}"] = _make_t2v_config(
            f"veo_3_1_t2v_fast_{suffix}", portrait
        )
        MODEL_CONFIG[f"veo_3_1_t2v_lite_{suffix}_landscape"] = _make_t2v_config(
            f"veo_3_1_t2v_lite_{suffix}",
            landscape,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_t2v_lite_{suffix}_portrait"] = _make_t2v_config(
            f"veo_3_1_t2v_lite_{suffix}",
            portrait,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_t2v_{suffix}"] = _make_t2v_config(
            f"veo_3_1_t2v_quality_{suffix}", landscape
        )
        MODEL_CONFIG[f"veo_3_1_t2v_portrait_{suffix}"] = _make_t2v_config(
            f"veo_3_1_t2v_quality_{suffix}", portrait
        )

        # I2V duration variants. FL keys are used for 2 images; the single-image path strips "_fl".
        MODEL_CONFIG[f"veo_3_1_i2v_s_fast_{suffix}_fl"] = _make_i2v_config(
            f"veo_3_1_i2v_s_fast_{suffix}_fl", landscape
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_fast_portrait_{suffix}_fl"] = _make_i2v_config(
            f"veo_3_1_i2v_s_fast_{suffix}_fl", portrait
        )
        MODEL_CONFIG[f"veo_3_1_i2v_lite_{suffix}_landscape"] = _make_i2v_config(
            f"veo_3_1_i2v_s_lite_{suffix}",
            landscape,
            min_images=1,
            max_images=1,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_i2v_lite_{suffix}_portrait"] = _make_i2v_config(
            f"veo_3_1_i2v_s_lite_{suffix}",
            portrait,
            min_images=1,
            max_images=1,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_interpolation_lite_{suffix}_landscape"] = _make_i2v_config(
            f"veo_3_1_i2v_s_lite_{suffix}_fl",
            landscape,
            min_images=2,
            max_images=2,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_interpolation_lite_{suffix}_portrait"] = _make_i2v_config(
            f"veo_3_1_i2v_s_lite_{suffix}_fl",
            portrait,
            min_images=2,
            max_images=2,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_{suffix}"] = _make_i2v_config(
            f"veo_3_1_i2v_s_quality_{suffix}_fl", landscape
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_portrait_{suffix}"] = _make_i2v_config(
            f"veo_3_1_i2v_s_quality_{suffix}_fl", portrait
        )

        for resolution_name, resolution, upsampler_model_key in (
            ("4k", "VIDEO_RESOLUTION_4K", "veo_3_1_upsampler_4k"),
            ("1080p", "VIDEO_RESOLUTION_1080P", "veo_3_1_upsampler_1080p"),
        ):
            upsample = {"resolution": resolution, "model_key": upsampler_model_key}
            MODEL_CONFIG[f"veo_3_1_t2v_{suffix}_{resolution_name}"] = _make_t2v_config(
                f"veo_3_1_t2v_quality_{suffix}", landscape, upsample=upsample
            )
            MODEL_CONFIG[f"veo_3_1_t2v_portrait_{suffix}_{resolution_name}"] = _make_t2v_config(
                f"veo_3_1_t2v_quality_{suffix}", portrait, upsample=upsample
            )
            MODEL_CONFIG[f"veo_3_1_i2v_s_{suffix}_{resolution_name}"] = _make_i2v_config(
                f"veo_3_1_i2v_s_quality_{suffix}_fl", landscape, upsample=upsample
            )
            MODEL_CONFIG[f"veo_3_1_i2v_s_portrait_{suffix}_{resolution_name}"] = _make_i2v_config(
                f"veo_3_1_i2v_s_quality_{suffix}_fl", portrait, upsample=upsample
            )

    for resolution_name, resolution, upsampler_model_key in (
        ("4k", "VIDEO_RESOLUTION_4K", "veo_3_1_upsampler_4k"),
        ("1080p", "VIDEO_RESOLUTION_1080P", "veo_3_1_upsampler_1080p"),
    ):
        upsample = {"resolution": resolution, "model_key": upsampler_model_key}
        MODEL_CONFIG[f"veo_3_1_t2v_{resolution_name}"] = _make_t2v_config(
            "veo_3_1_t2v", landscape, upsample=upsample
        )
        MODEL_CONFIG[f"veo_3_1_t2v_portrait_{resolution_name}"] = _make_t2v_config(
            "veo_3_1_t2v_portrait", portrait, upsample=upsample
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_{resolution_name}"] = _make_i2v_config(
            "veo_3_1_i2v_s_fl", landscape, upsample=upsample
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_portrait_{resolution_name}"] = _make_i2v_config(
            "veo_3_1_i2v_s_portrait_fl", portrait, upsample=upsample
        )

    for seconds in (4, 6):
        suffix = f"{seconds}s"

        # Explicit landscape names for /v1/models; short landscape names remain compatible.
        add_alias(f"veo_3_1_t2v_fast_landscape_{suffix}", f"veo_3_1_t2v_fast_{suffix}")
        add_alias(f"veo_3_1_t2v_landscape_{suffix}", f"veo_3_1_t2v_{suffix}")
        add_alias(f"veo_3_1_i2v_s_fast_landscape_{suffix}_fl", f"veo_3_1_i2v_s_fast_{suffix}_fl")
        add_alias(f"veo_3_1_i2v_s_landscape_{suffix}", f"veo_3_1_i2v_s_{suffix}")

        add_alias(f"veo_3_1_t2v_lite_landscape_{suffix}", f"veo_3_1_t2v_lite_{suffix}_landscape")
        add_alias(f"veo_3_1_t2v_lite_portrait_{suffix}", f"veo_3_1_t2v_lite_{suffix}_portrait")
        add_alias(f"veo_3_1_i2v_lite_landscape_{suffix}", f"veo_3_1_i2v_lite_{suffix}_landscape")
        add_alias(f"veo_3_1_i2v_lite_portrait_{suffix}", f"veo_3_1_i2v_lite_{suffix}_portrait")
        add_alias(
            f"veo_3_1_interpolation_lite_landscape_{suffix}",
            f"veo_3_1_interpolation_lite_{suffix}_landscape",
        )
        add_alias(
            f"veo_3_1_interpolation_lite_portrait_{suffix}",
            f"veo_3_1_interpolation_lite_{suffix}_portrait",
        )

        for resolution_name in ("4k", "1080p"):
            add_alias(
                f"veo_3_1_t2v_landscape_{suffix}_{resolution_name}",
                f"veo_3_1_t2v_{suffix}_{resolution_name}",
            )
            add_alias(
                f"veo_3_1_i2v_s_landscape_{suffix}_{resolution_name}",
                f"veo_3_1_i2v_s_{suffix}_{resolution_name}",
            )

    for resolution_name in ("4k", "1080p"):
        add_alias(f"veo_3_1_t2v_landscape_{resolution_name}", f"veo_3_1_t2v_{resolution_name}")
        add_alias(f"veo_3_1_i2v_s_landscape_{resolution_name}", f"veo_3_1_i2v_s_{resolution_name}")

    # Native MZZa6b requires reference images; use T2V for prompt-only tasks.
    for name, cfg in MODEL_CONFIG.items():
        if name.startswith("veo_3_1_r2v_fast"):
            cfg["min_images"] = 1
    # Captured on 2026-09-17: Lite ingredients video, 8s / default 720p,
    # shared upstream key for both aspect ratios, no tier-key substitution.
    for orientation, aspect in (("landscape", landscape), ("portrait", portrait)):
        MODEL_CONFIG[f"veo_3_1_r2v_lite_{orientation}"] = {
            "type": "video", "video_type": "r2v", "model_key": "veo_3_1_r2v_lite",
            "aspect_ratio": aspect, "supports_images": True, "min_images": 1, "max_images": 3,
            "output_resolution": "VIDEO_RESOLUTION_720P", "credit_cost": 10,
            "use_v2_model_config": True, "allow_tier_upgrade": False,
        }
    add_alias("veo_3_1_r2v_lite", "veo_3_1_r2v_lite_landscape")
    add_alias("veo_3_1_r2v_fast_landscape", "veo_3_1_r2v_fast")
    add_alias("veo_3_1_r2v_fast_landscape_ultra", "veo_3_1_r2v_fast_ultra")
    add_alias("veo_3_1_r2v_fast_landscape_ultra_relaxed", "veo_3_1_r2v_fast_ultra_relaxed")
    add_alias("veo_3_1_r2v_fast_landscape_ultra_4k", "veo_3_1_r2v_fast_ultra_4k")
    add_alias("veo_3_1_r2v_fast_landscape_ultra_1080p", "veo_3_1_r2v_fast_ultra_1080p")

    for seconds in (4, 6, 8, 10):
        suffix = f"{seconds}s"
        credit_cost_720p = {4: 7, 6: 10, 8: 12, 10: 15}[seconds]
        credit_cost_360p = {4: 4, 6: 5, 8: 6, 10: 7}[seconds]

        abra_t2v_720p = _make_abra_t2v_config(
            f"abra_t2v_{suffix}",
            credit_cost=credit_cost_720p,
        )
        MODEL_CONFIG[f"abra_t2v_{suffix}"] = abra_t2v_720p
        MODEL_CONFIG[f"abra_t2v_{suffix}_720p"] = dict(abra_t2v_720p)
        MODEL_CONFIG[f"abra_t2v_{suffix}_360p"] = _make_abra_t2v_config(
            f"abra_t2v_{suffix}_360p",
            output_resolution="VIDEO_RESOLUTION_360P",
            credit_cost=credit_cost_360p,
        )

        abra_r2v_720p = _make_abra_r2v_config(
            f"abra_r2v_{suffix}",
            credit_cost=credit_cost_720p,
        )
        MODEL_CONFIG[f"abra_r2v_{suffix}"] = abra_r2v_720p
        MODEL_CONFIG[f"abra_r2v_{suffix}_720p"] = dict(abra_r2v_720p)
        MODEL_CONFIG[f"abra_r2v_{suffix}_360p"] = _make_abra_r2v_config(
            f"abra_r2v_{suffix}_360p",
            output_resolution="VIDEO_RESOLUTION_360P",
            credit_cost=credit_cost_360p,
        )

        abra_i2v_720p = _make_abra_i2v_config(
            f"abra_i2v_{suffix}",
            credit_cost=credit_cost_720p,
        )
        MODEL_CONFIG[f"abra_i2v_{suffix}"] = abra_i2v_720p
        MODEL_CONFIG[f"abra_i2v_{suffix}_720p"] = dict(abra_i2v_720p)
        MODEL_CONFIG[f"abra_i2v_{suffix}_360p"] = _make_abra_i2v_config(
            f"abra_i2v_{suffix}_360p",
            output_resolution="VIDEO_RESOLUTION_360P",
            credit_cost=credit_cost_360p,
        )

        first_last_key = f"omni_flash_i2v_{suffix}_first_last"
        first_last_720p = _make_abra_i2v_config(
            first_last_key,
            first_last=True,
            credit_cost=credit_cost_720p,
        )
        MODEL_CONFIG[first_last_key] = first_last_720p
        MODEL_CONFIG[f"{first_last_key}_720p"] = dict(first_last_720p)
        MODEL_CONFIG[f"{first_last_key}_360p"] = _make_abra_i2v_config(
            f"{first_last_key}_360p",
            output_resolution="VIDEO_RESOLUTION_360P",
            first_last=True,
            credit_cost=credit_cost_360p,
        )

    # Keep the original public name at Flow's 720p default while exposing both
    # resolution choices explicitly. The 360p choice uses a distinct upstream key.
    MODEL_CONFIG["abra_edit"] = _make_abra_edit_config()
    MODEL_CONFIG["abra_edit_720p"] = _make_abra_edit_config()
    MODEL_CONFIG["abra_edit_360p"] = _make_abra_edit_config(
        model_key="abra_edit_360p",
        output_resolution="VIDEO_RESOLUTION_360P",
        credit_cost=10,
    )

    # Omni 1.2 Flash. HTrJv lists an unsuffixed 720p key and a separate
    # 360p key. The edit output takes its duration from the source video.
    for resolution, rate in (("360p", 1), ("720p", 3)):
        wire_suffix = "_360p" if resolution == "360p" else ""
        output = "VIDEO_RESOLUTION_" + resolution.upper()
        for seconds in range(3, 16):
            base = f"macaron_cookie_r2v_{seconds}s"
            credits = (seconds if seconds <= 10 else 10 + (seconds - 10) * 2) * rate
            entry = _make_abra_r2v_config(base + wire_suffix, output, credits)
            entry.update(max_images=10, native_video_only=True)
            MODEL_CONFIG[f"{base}_{resolution}"] = entry
            if resolution == "720p":
                MODEL_CONFIG[base] = dict(entry)
            for mode in ("t2v", "i2v", "i2v_fl"):
                if mode == "i2v_fl" and seconds > 10:
                    continue
                base = f"macaron_cookie_{mode}_{seconds}s"
                if mode == "t2v":
                    entry = _make_abra_t2v_config(base + wire_suffix, output, credits)
                else:
                    entry = _make_abra_i2v_config(base + wire_suffix, output_resolution=output,
                                                first_last=mode == "i2v_fl", credit_cost=credits)
                entry.update(native_video_only=True)
                MODEL_CONFIG[f"{base}_{resolution}"] = entry
                if resolution == "720p":
                    MODEL_CONFIG[base] = dict(entry)
        base = "macaron_cookie_edit_entry"
        entry = _make_abra_edit_config(base + wire_suffix, output, 10 * rate)
        entry.update(source_credit_rate=rate, native_video_only=True)
        MODEL_CONFIG[f"{base}_{resolution}"] = entry
        if resolution == "720p":
            MODEL_CONFIG[base] = dict(entry)


_apply_veo_3_1_model_updates()

MODEL_CONFIG.update(flow_image_model_configs())

# Public alias resolves to a duration-specific edit configuration. The wire key
# is chosen for the selected account, and output follows the verified source.
for _seconds in range(4, 16):
    _credits = 3 * (_seconds if _seconds <= 10 else 10 + 2 * (_seconds - 10))
    _entry = _make_abra_edit_config("macaron_cookie_edit", credit_cost=_credits)
    _entry.update(min_images=0, max_images=5, native_video_only=True,
                  source_credit_rate=3, source_max_seconds=15,
                  source_output_seconds=_seconds)
    MODEL_CONFIG[f"omni12_edit_{_seconds}s"] = _entry


def _known_video_model_keys() -> set[str]:
    return {
        cfg["model_key"]
        for cfg in MODEL_CONFIG.values()
        if cfg.get("type") == "video" and cfg.get("model_key")
    }


def _resolve_tier_two_model_key(model_key: str) -> str:
    """Only upgrade to an ultra key when that exact upstream key is known valid."""
    if "ultra" in model_key:
        return model_key
    if "_fl" in model_key:
        candidate = model_key.replace("_fl", "_ultra_fl")
    else:
        candidate = model_key + "_ultra"
    return candidate if candidate in _known_video_model_keys() else model_key


VIDEO_REFERENCE_MAX_DURATION_SECONDS = 10.0
VIDEO_REFERENCE_REJECT_DURATION_SECONDS = 11.0


def _video_generation_failure_response(error_message: Any) -> tuple[str, int]:
    return media_generation_failure_response("video", error_message)


def _operation_task_id(operations: Optional[List[Dict[str, Any]]]) -> str:
    if not operations:
        return ""
    operation = operations[0] if operations else {}
    if not isinstance(operation, dict):
        return ""
    operation_info = operation.get("operation") or {}
    return str(operation_info.get("name") or "")


def _iter_mp4_boxes(data: bytes, start: int = 0, end: Optional[int] = None):
    data_len = len(data)
    end = min(data_len, data_len if end is None else end)
    offset = max(0, start)
    while offset + 8 <= end:
        size = int.from_bytes(data[offset:offset + 4], "big", signed=False)
        box_type = data[offset + 4:offset + 8]
        header_size = 8
        if size == 1:
            if offset + 16 > end:
                break
            size = int.from_bytes(data[offset + 8:offset + 16], "big", signed=False)
            header_size = 16
        elif size == 0:
            size = end - offset
        if size < header_size or offset + size > end:
            break
        yield box_type, offset, size, header_size
        offset += size


def _mp4_duration_seconds(data: bytes) -> Optional[float]:
    for box_type, offset, size, header_size in _iter_mp4_boxes(data):
        if box_type != b"moov":
            continue
        moov_start = offset + header_size
        moov_end = offset + size
        for child_type, child_offset, child_size, child_header_size in _iter_mp4_boxes(data, moov_start, moov_end):
            if child_type != b"mvhd":
                continue
            payload = child_offset + child_header_size
            if payload + 24 > len(data):
                return None
            version = data[payload]
            if version == 1:
                timescale_offset = payload + 20
                duration_offset = payload + 24
                duration_size = 8
            else:
                timescale_offset = payload + 12
                duration_offset = payload + 16
                duration_size = 4
            if duration_offset + duration_size > len(data):
                return None
            timescale = int.from_bytes(data[timescale_offset:timescale_offset + 4], "big", signed=False)
            duration = int.from_bytes(data[duration_offset:duration_offset + duration_size], "big", signed=False)
            if timescale > 0 and duration > 0:
                return duration / float(timescale)
    return None


def _video_end_frame_index_from_bytes(data: Optional[bytes], fallback: int = 240) -> int:
    duration = _mp4_duration_seconds(data or b"")
    if not duration:
        return max(1, fallback)
    return max(1, min(max(1, fallback), int(duration * 24)))


def _video_offset_end_from_duration(duration: Optional[float]) -> str:
    seconds = VIDEO_REFERENCE_MAX_DURATION_SECONDS if duration is None else min(duration, VIDEO_REFERENCE_MAX_DURATION_SECONDS)
    if abs(seconds - round(seconds)) < 0.001:
        return f"{int(round(seconds))}s"
    return f"{seconds:.3f}".rstrip("0").rstrip(".") + "s"


def _validate_reference_video_duration(data: Optional[bytes]) -> Optional[float]:
    duration = _mp4_duration_seconds(data or b"")
    if duration is None:
        return None
    if duration >= VIDEO_REFERENCE_REJECT_DURATION_SECONDS:
        raise ValueError(f"参考视频不能超过10秒，当前约 {duration:.2f} 秒")
    return duration


def video_credit_reservation(model_config, video_bytes, video_media_id=None):
    if model_config.get("source_output_seconds"):
        return model_config.get("credit_cost")
    rate = model_config.get("source_credit_rate")
    if rate and video_bytes and not video_media_id:
        duration = _mp4_duration_seconds(video_bytes)
        if duration:
            return min(10, max(3, math.ceil(duration))) * rate
    # A media ID is resolved on the selected account. Reserve the maximum
    # for this entry model until the upstream balance is refreshed.
    return model_config.get("credit_cost")


class GenerationHandler:
    """统一生成处理器"""

    def __init__(self, flow_client, token_manager, load_balancer, db, concurrency_manager, proxy_manager):
        cache_dir = Path(__file__).resolve().parents[2] / "tmp"
        self.flow_client = flow_client
        self.token_manager = token_manager
        self.load_balancer = load_balancer
        self.db = db
        self.concurrency_manager = concurrency_manager
        self.file_cache = FileCache(
            cache_dir=str(cache_dir),
            default_timeout=config.cache_timeout,
            proxy_manager=proxy_manager,
            flow_client=flow_client,
        )
        self.result_storage = ResultStorage(db, self.file_cache)
        self.watermark_processor = WatermarkProcessor(self.result_storage)
        self.image_watermark_processor = ImageWatermarkProcessor(self.file_cache)
        self._background_tasks: Set[asyncio.Task] = set()

    def _spawn_background_task(self, coro: Any) -> asyncio.Task:
        """Keep detached generation work strongly referenced until completion."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _deliver_result(self, url, media_type, response_state):
        if media_type == "image" and getattr(config, "gwt_image_enabled", False):
            url = await self.image_watermark_processor.prepare(
                url, self._get_base_url(response_state), response_state.setdefault("image_watermark", {})
            )
        settings = getattr(config, "result_storage_config", {})
        if not settings.get("result_transfer_enabled") and settings.get("result_url_rewrite_map", "{}").strip() in {"", "{}"}:
            return url
        return await self.result_storage.deliver(url, media_type, self._get_base_url(response_state))

    def _result_has_proxy_mapping(self, url):
        settings = getattr(config, "result_storage_config", {})
        return (not settings.get("result_transfer_enabled")
                and rewrite_result_url(url, settings.get("result_url_rewrite_map", "{}")) != url)

    def _create_generation_result(self) -> Dict[str, Any]:
        """????????????????"""
        return dict(success=False, error_message=None, error_emitted=False)

    def _create_response_state(self) -> Dict[str, Any]:
        """为单次请求创建独立的响应状态，避免并发请求互相污染。"""
        return {
            "url": None,
            "generated_assets": None,
            "base_url": None,
            "async_task_id": None,
            "submitted_video_task_id": None,
            "video_continuation_started": False,
        }

    def _mark_generation_failed(
        self,
        generation_result: Optional[Dict[str, Any]],
        error_message: str,
        status_code: Optional[int] = None,
    ):
        """????????????????????"""
        if isinstance(generation_result, dict):
            generation_result["success"] = False
            generation_result["error_message"] = error_message
            generation_result["error_emitted"] = True
            if status_code is not None:
                generation_result["status_code"] = status_code

    def _mark_generation_succeeded(self, generation_result: Optional[Dict[str, Any]]):
        """???????"""
        if isinstance(generation_result, dict):
            generation_result["success"] = True
            generation_result["error_message"] = None
            generation_result["error_emitted"] = False

    def _normalize_error_message(self, error_message: Any, max_length: int = 1000) -> str:
        """归一化错误文本，避免写入超长内容。"""
        if is_project_image_upload_error(error_message):
            return project_image_upload_failure_response(error_message)[0]
        text = str(error_message or "").strip() or "未知错误"
        if len(text) <= max_length:
            return text
        return f"{text[:max_length - 3]}..."

    async def _handle_quota_exhausted_error(
        self,
        token: Any,
        error_message: Any,
        minimum_credits: Optional[int] = None,
    ) -> bool:
        if not is_quota_exhausted_error(error_message):
            return False
        token_id = getattr(token, "id", None)
        if token_id is None:
            return True
        try:
            await self.token_manager.mark_quota_exhausted(
                token_id,
                minimum_credits=minimum_credits,
            )
        except Exception as exc:
            debug_logger.log_warning(
                f"[QUOTA] Failed to refresh quota after exhaustion for token {token_id}: {exc}"
            )
        return True

    async def _complete_video_task(
        self,
        *,
        task_id: str,
        token_id: int,
        result_urls: List[str],
    ) -> None:
        """Persist a completed task and immediately refresh its account credits."""
        await self.db.update_task(
            task_id,
            status="completed",
            progress=100,
            result_urls=result_urls,
            completed_at=time.time(),
        )

        try:
            credits = await self.token_manager.refresh_credits(token_id)
            debug_logger.log_info(
                f"[CREDITS] Refreshed token {token_id} after task {task_id} completed: {credits}"
            )
        except Exception as exc:
            # A balance lookup failure must not turn an already completed generation
            # into a failed task. The existing credits remain available for inspection.
            debug_logger.log_warning(
                f"[CREDITS] Failed to refresh token {token_id} after task "
                f"{task_id} completed: {exc}"
            )

    def _should_record_token_error(
        self,
        error_message: Any,
        status_code: Optional[int] = None,
    ) -> bool:
        # A transport/decoder failure is not evidence that an account is bad.
        # In particular an uncertain launch must not disable it or be retried.
        if isinstance(error_message, (AngularProtocolError, ResultStorageError)) or str(error_message) == str(ResultStorageError()):
            return False
        text = str(error_message or "").strip()
        lowered = text.lower()
        numeric_status_code = None
        if status_code is not None:
            try:
                numeric_status_code = int(status_code)
            except (TypeError, ValueError):
                numeric_status_code = None

        if numeric_status_code is not None and numeric_status_code < 500:
            return False
        if is_native_session_error(error_message) or is_upstream_authentication_error(error_message):
            return False
        if is_quota_exhausted_error(text):
            return False
        if is_media_traffic_error(text):
            return False
        if is_media_policy_error(text):
            return False
        if is_media_invalid_argument_error(text):
            return False
        if is_media_transport_error(text):
            return False
        if "project-scoped image upload failed via /flow/uploadimage" in lowered:
            return False
        return True

    def _activate_shared_traffic_cooldown(
        self,
        error_message: Any,
        status_code: Optional[int] = None,
    ) -> float:
        """Propagate any traffic-control result to the shared submit gate."""
        try:
            is_traffic_response = int(status_code or 0) == 429
        except (TypeError, ValueError):
            is_traffic_response = False
        if not is_traffic_response and not is_media_traffic_error(error_message):
            return 0.0

        if str(getattr(config, "captcha_method", "") or "").strip().lower() == "native_cdp":
            # The native browser submit path already attributes this verdict to
            # the selected proxy egress. Keep healthy proxy groups schedulable.
            return 0.0

        activate = getattr(self.flow_client, "_activate_traffic_cooldown", None)
        if not callable(activate):
            return 0.0
        try:
            return float(activate() or 0.0)
        except Exception as exc:
            debug_logger.log_warning(
                f"[TRAFFIC] Failed to activate shared submit cooldown: {exc}"
            )
            return 0.0

    def _resolve_video_model_key_for_tier(self, model_config: Dict[str, Any], user_tier: str) -> tuple[str, Optional[str]]:
        """根据账号层级调整视频模型 key。"""
        model_key = model_config["model_key"]
        allow_tier_upgrade = bool(model_config.get("allow_tier_upgrade", True))

        if user_tier == "PAYGATE_TIER_TWO":
            if allow_tier_upgrade and "ultra" not in model_key:
                upgraded_model_key = _resolve_tier_two_model_key(model_key)
                if upgraded_model_key != model_key:
                    return upgraded_model_key, f"TIER_TWO 账号自动切换到 ultra 模型: {upgraded_model_key}"
            return model_key, None

        if user_tier == "PAYGATE_TIER_ONE" and "ultra" in model_key:
            model_key = model_key.replace("_ultra_fl", "_fl").replace("_ultra", "")
            return model_key, f"TIER_ONE 账号自动切换到标准模型: {model_key}"

        return model_key, None

    async def _fail_video_task(self, operations: Optional[List[Dict[str, Any]]], error_message: str):
        """将视频任务收口到失败态，避免残留 processing。"""
        if not operations:
            return

        operation = operations[0] if operations else {}
        task_id = (operation.get("operation") or {}).get("name")
        if not task_id:
            return

        try:
            await self.db.update_task(
                task_id,
                status="failed",
                progress=100,
                error_message=self._normalize_error_message(error_message),
                completed_at=time.time()
            )
        except Exception as exc:
            debug_logger.log_error(f"[VIDEO] 更新任务失败状态失败: {exc}")

    async def check_token_availability(self, is_image: bool, is_video: bool) -> bool:
        """检查Token可用性

        Args:
            is_image: 是否检查图片生成Token
            is_video: 是否检查视频生成Token

        Returns:
            True表示有可用Token, False表示无可用Token
        """
        token_obj = await self.load_balancer.select_token(
            for_image_generation=is_image,
            for_video_generation=is_video
        )
        return token_obj is not None

    async def handle_generation(
        self,
        model: str,
        prompt: str,
        images: Optional[List[bytes]] = None,
        stream: bool = False,
        base_url_override: Optional[str] = None,
        video_media_id: Optional[str] = None,
        video_bytes: Optional[bytes] = None,
        video_mime_type: Optional[str] = None,
        video_file_name: Optional[str] = None,
        aspect_ratio_override: Optional[str] = None,
        async_video_task: bool = False,
        watermark: bool = False,
        _quota_excluded_token_ids: Optional[Set[int]] = None,
        _quota_switches_remaining: int = MAX_QUOTA_ACCOUNT_SWITCHES,
        _suppress_start_event: bool = False,
        _request_context: Optional[Dict[str, Any]] = None,
        image_thinking_level: Optional[str] = None,
    ) -> AsyncGenerator:
        """统一生成入口

        Args:
            model: 模型名称
            prompt: 提示词
            images: 图片列表 (bytes格式)
            stream: 是否流式输出
        """
        request_context = _request_context if isinstance(_request_context, dict) else {}
        start_time = float(request_context.setdefault("started_at", time.time()))
        token = None
        generation_type = None
        pending_token_state = {"active": False}
        request_id = str(
            request_context.setdefault(
                "request_id",
                f"gen-{int(start_time * 1000)}-{id(asyncio.current_task())}",
            )
        )
        perf_trace = request_context.get("performance")
        if not isinstance(perf_trace, dict):
            perf_trace = {
                "request_id": request_id,
                "model": model,
                "status": "processing",
            }
            request_context["performance"] = perf_trace
        generation_result = self._create_generation_result()
        response_state = self._create_response_state()
        response_state["base_url"] = (base_url_override or "").strip().rstrip("/") or None
        request_log_state = request_context.get("request_log_state")
        if not isinstance(request_log_state, dict):
            request_log_state = {"id": None, "progress": 0}
            request_context["request_log_state"] = request_log_state
        quota_excluded_token_ids = set(_quota_excluded_token_ids or ())
        quota_switches_remaining = max(0, int(_quota_switches_remaining or 0))

        # 防止并发链路复用到上一次请求的指纹上下文
        if hasattr(self.flow_client, "clear_request_fingerprint"):
            self.flow_client.clear_request_fingerprint()

        # 1. 验证模型
        if model not in MODEL_CONFIG:
            error_msg = f"不支持的模型: {model}"
            debug_logger.log_error(error_msg)
            record_generation_result("unknown", "invalid", time.time() - start_time)
            yield self._create_error_response(error_msg, status_code=400)
            return

        model_config = MODEL_CONFIG[model]
        generation_type = model_config["type"]
        if image_thinking_level is not None:
            if image_thinking_level not in model_config.get("thinking_levels", ()):
                yield self._create_error_response("Unsupported image thinking level for this model", status_code=400)
                return
            model_config = dict(model_config, thinking_level=image_thinking_level)
            perf_trace["image_thinking_level"] = image_thinking_level
        if generation_type == "image" and model_config.get("max_images") is not None:
            if len(images or []) > model_config["max_images"]:
                yield self._create_error_response("参考图片数量超过所选模型上限。", status_code=400)
                return
        required_credits = video_credit_reservation(model_config, video_bytes, video_media_id)
        if model_config.get("source_credit_rate"):
            model_config = dict(model_config, credit_cost=required_credits)
        if required_credits is not None:
            required_credits = max(0, int(required_credits))
            perf_trace["required_credits"] = required_credits
        video_type_for_op = model_config.get("video_type", "")
        request_operation = "extend_video" if video_type_for_op == "extend" else f"generate_{generation_type}"
        prompt_for_log = prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
        request_payload = {
            "model": model,
            "prompt": prompt_for_log,
            "has_images": images is not None and len(images) > 0,
            "has_video": bool(video_media_id or video_bytes),
            "watermark": bool(watermark),
        }
        request_log_state.update({
            "started_at": start_time,
            "operation": request_operation,
            "request_payload": request_payload,
        })
        debug_logger.log_info(f"[GENERATION] 开始生成 - 模型: {model}, 类型: {generation_type}, Prompt: {prompt[:50]}...")

        # 向用户展示开始信息
        if stream and not _suppress_start_event:
            yield self._create_stream_chunk(
                f"✨ {'视频' if generation_type == 'video' else '图片'}生成任务已启动\n",
                role="assistant"
            )
        if (stream or generation_type == "image") and not _suppress_start_event and not request_log_state.get("id"):
            request_log_state["id"] = await self._log_request(
                token_id=None,
                operation=request_operation,
                request_data=request_payload,
                response_data={"status": "processing", "status_text": "started", "progress": 0, "request_id": request_id},
                status_code=102,
                duration=0,
                status_text="started",
                progress=0,
            )

        # 2. 选择Token
        if getattr(config, "result_storage_config", {}).get("result_transfer_enabled"):
            try:
                self.result_storage.ensure_available()
            except Exception:
                message = "结果存储配置不完整，暂时无法提交生成任务，请联系管理员。"
                await self._log_request(token_id=None, operation=request_operation, request_data=request_payload,
                    response_data={"error": message}, status_code=503, duration=time.time() - start_time,
                    log_id=request_log_state.get("id"), status_text="failed", progress=100)
                yield self._create_error_response(message, status_code=503, error_code="result_storage_unavailable")
                return
        from .model_capabilities import model_transport_error, supports_flow_model, log_capability_rejection
        capability_error = await model_transport_error(self.db, model_config)
        if capability_error:
            log_capability_rejection(model, MODEL_CONFIG, stage="generation_entry", request_id=request_id)
            duration = time.time() - start_time
            record_generation_result(generation_type, "unsupported_model", duration)
            await self._log_request(token_id=None, operation=request_operation, request_data=request_payload,
                response_data=capability_error, status_code=501, duration=duration,
                log_id=request_log_state.get("id"), status_text="failed", progress=100)
            yield json.dumps(capability_error, ensure_ascii=False)
            return
        debug_logger.log_info(f"[GENERATION] 正在选择可用Token...")
        token_select_started_at = time.time()

        if generation_type == "image":
            token = await self.load_balancer.select_token(
                for_image_generation=True,
                model=model,
                reserve=False,
                enforce_concurrency_filter=False,
                track_pending=True,
                exclude_token_ids=quota_excluded_token_ids,
                minimum_credits=required_credits,
            )
        else:
            token = await self.load_balancer.select_token(
                for_video_generation=True,
                model=model,
                reserve=False,
                enforce_concurrency_filter=False,
                track_pending=True,
                exclude_token_ids=quota_excluded_token_ids,
                minimum_credits=required_credits,
            )
        perf_trace["token_select_ms"] = int((time.time() - token_select_started_at) * 1000)

        if not token:
            internal_error_msg = None
            if self.load_balancer and hasattr(self.load_balancer, "get_unavailable_reason"):
                internal_error_msg = await self.load_balancer.get_unavailable_reason(
                    for_image_generation=(generation_type == "image"),
                    for_video_generation=(generation_type == "video"),
                    model=model,
                    minimum_credits=required_credits,
                )
            if async_video_task and can_defer_queued_submission():
                # Another dispatcher can reserve the account after the queue's
                # availability probe. No generation was attempted: keep waiting
                # without a 503 failure log, retry count or failure metric.
                raise AsyncQueueDeferred(internal_error_msg or "当前没有可执行该视频任务的账号")
            if internal_error_msg:
                debug_logger.log_warning(
                    f"[GENERATION] Internal availability reason: {internal_error_msg}"
                )
            error_msg = self._get_no_token_error_message(generation_type)
            debug_logger.log_error(f"[GENERATION] {error_msg}")
            duration = time.time() - start_time
            record_generation_result(generation_type, "no_token", duration)
            perf_trace["status"] = "failed"
            perf_trace["total_ms"] = int(duration * 1000)
            perf_trace["error"] = error_msg
            await self._log_request(
                token_id=request_context.get("last_token_id"),
                operation=request_operation,
                request_data=request_payload,
                response_data={"error": error_msg, "performance": perf_trace,
                               "internal_failure": {"stage": "account_selection", "reason": "no_available_account",
                                                    "detail": internal_error_msg or "No eligible account"}},
                status_code=503,
                duration=duration,
                log_id=request_log_state.get("id"),
                status_text="failed",
                progress=100,
            )
            if stream:
                yield self._create_stream_chunk(f"❌ {error_msg}\n")
            yield self._create_error_response(error_msg, status_code=503)
            return

        debug_logger.log_info(f"[GENERATION] 已选择Token: {token.id} ({token.email})")
        request_context["last_token_id"] = token.id
        pending_token_state["active"] = True
        if generation_type in {"image", "video"} and hasattr(
            self.load_balancer,
            "get_video_proxy_diagnostics",
        ):
            try:
                proxy_diagnostics = await self.load_balancer.get_video_proxy_diagnostics(
                    token
                )
                if proxy_diagnostics:
                    perf_trace["proxy_route"] = proxy_diagnostics
            except Exception as exc:
                debug_logger.log_warning(
                    f"[GENERATION] Unable to record proxy route diagnostics: {exc}"
                )
        await self._update_request_log_progress(
            request_log_state,
            token_id=token.id,
            status_text="token_selected",
            progress=8,
            response_extra={"token_email": token.email},
        )

        try:
            # 3. 确保AT有效
            if getattr(token, "auth_mode", "labs") == "flow":
                if not supports_flow_model(model_config):
                    raise NativeSessionError("flow_model_transport_unavailable", protocol="angular", stage="model_preflight")
            debug_logger.log_info(f"[GENERATION] 检查Token AT有效性...")
            if stream:
                yield self._create_stream_chunk("初始化生成环境...\n")

            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="token_ready",
                progress=15,
            )
            ensure_at_started_at = time.time()
            token = await self.token_manager.ensure_valid_token(token)
            perf_trace["ensure_at_ms"] = int((time.time() - ensure_at_started_at) * 1000)
            if not token:
                error_msg = "Token AT无效或刷新失败"
                debug_logger.log_error(f"[GENERATION] {error_msg}")
                record_generation_result(generation_type, "failed", time.time() - start_time)
                if stream:
                    yield self._create_stream_chunk(f"❌ {error_msg}\n")
                yield self._create_error_response(error_msg, status_code=503)
                return

            # 4. 确保Project存在
            debug_logger.log_info(f"[GENERATION] 检查/创建Project...")

            if not supports_model_for_tier(model, token.user_paygate_tier):
                required_tier = get_required_paygate_tier_for_model(model)
                error_msg = "当前模型需要 " + get_paygate_tier_label(required_tier) + " 账号: " + model
                debug_logger.log_error(f"[GENERATION] {error_msg}")
                record_generation_result(generation_type, "failed", time.time() - start_time)
                if stream:
                    yield self._create_stream_chunk(f"❌ {error_msg}\n")
                yield self._create_error_response(error_msg, status_code=403)
                return

            ensure_project_started_at = time.time()
            project_id = await self.token_manager.ensure_project_exists(token.id)
            perf_trace["ensure_project_ms"] = int((time.time() - ensure_project_started_at) * 1000)
            debug_logger.log_info(f"[GENERATION] Project ID: {project_id}")
            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="project_ready",
                progress=22,
                response_extra={"project_id": project_id},
            )
            prefill_action = "IMAGE_GENERATION" if generation_type == "image" else "VIDEO_GENERATION"
            await self.flow_client.prefill_remote_browser_pool(
                project_id=project_id,
                action=prefill_action,
                token_id=token.id,
            )

            # 5. 根据类型处理
            generation_pipeline_started_at = time.time()
            if generation_type == "image":
                debug_logger.log_info(f"[GENERATION] 开始图片生成流程...")
                async for chunk in self._handle_image_generation(
                    token, project_id, model_config, prompt, images, stream,
                    perf_trace=perf_trace,
                    generation_result=generation_result,
                    response_state=response_state,
                    request_log_state=request_log_state,
                    pending_token_state=pending_token_state
                ):
                    yield chunk
            else:  # video
                debug_logger.log_info(f"[GENERATION] 开始视频生成流程...")
                async for chunk in self._handle_video_generation(
                    token, project_id, model_config, prompt, images, stream,
                    perf_trace=perf_trace,
                    generation_result=generation_result,
                    response_state=response_state,
                    request_log_state=request_log_state,
                    pending_token_state=pending_token_state,
                    video_media_id=video_media_id,
                    video_bytes=video_bytes,
                    video_mime_type=video_mime_type,
                    video_file_name=video_file_name,
                    aspect_ratio_override=aspect_ratio_override,
                    async_task=async_video_task,
                    watermark=watermark,
                ):
                    yield chunk
            perf_trace["generation_pipeline_ms"] = int((time.time() - generation_pipeline_started_at) * 1000)

            # 6. 记录使用
            if not generation_result.get("success"):
                error_msg = generation_result.get("error_message") or "生成未成功完成"
                debug_logger.log_warning(f"[GENERATION] 生成未成功，不扣次数: {error_msg}")
                if (
                    is_quota_exhausted_error(error_msg)
                    and quota_switches_remaining > 0
                    and not response_state.get("submitted_video_task_id")
                ):
                    # Route quota failures returned through generation_result through
                    # the same account-switching path as raised exceptions.
                    raise RuntimeError(error_msg)
                if await self._handle_quota_exhausted_error(
                    token,
                    error_msg,
                    minimum_credits=required_credits,
                ):
                    error_msg = quota_exhausted_message(required_credits)
                    response_status_code = 503
                else:
                    response_status_code = int(generation_result.get("status_code") or 500)
                self._activate_shared_traffic_cooldown(
                    error_msg,
                    response_status_code,
                )
                if token and not generation_result.get("account_error_exempt") and self._should_record_token_error(error_msg, response_status_code):
                    await self.token_manager.record_error(token.id)
                elif token:
                    debug_logger.log_info(
                        f"[GENERATION] Skip token error count for token {token.id}: {error_msg}"
                    )
                duration = time.time() - start_time
                record_generation_result(generation_type, "failed", duration)
                perf_trace["status"] = "failed"
                perf_trace["total_ms"] = int(duration * 1000)
                perf_trace["error"] = error_msg
                prompt_for_log = prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
                await self._log_request(
                    token.id if token else None,
                    request_operation,
                    request_payload,
                    {"error": error_msg, "performance": perf_trace},
                    response_status_code,
                    duration,
                    log_id=request_log_state.get("id"),
                    status_text="failed",
                    progress=100,
                )
                if not generation_result.get("error_emitted"):
                    if stream:
                        yield self._create_stream_chunk(f"❌ {error_msg}\n")
                    yield self._create_error_response(
                        error_msg,
                        status_code=response_status_code,
                    )
                return

            is_video = (generation_type == "video")
            is_async_video_task = is_video and bool(response_state.get("async_task_id"))
            if not is_async_video_task:
                await self.token_manager.record_usage(token.id, is_video=is_video)

                # 重置错误计数 (请求成功时清空连续错误计数)
                await self.token_manager.record_success(token.id)
            else:
                debug_logger.log_info(
                    "[GENERATION] Async video accepted; defer success accounting "
                    f"until task completion: {response_state.get('async_task_id')}"
                )

            duration = time.time() - start_time
            if is_async_video_task:
                debug_logger.log_info("[GENERATION] 异步视频任务已提交，等待最终结果")
                perf_trace["status"] = "submitted"
            else:
                debug_logger.log_info(f"[GENERATION] ✅ 生成成功完成")
                record_generation_result(generation_type, "success", duration)
                perf_trace["status"] = "success"

            # 7. 记录成功或已提交日志
            perf_trace["total_ms"] = int(duration * 1000)
            # 日志中保留更完整的 prompt，避免管理页只看到过短内容
            prompt_for_log = prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"

            # 构建响应数据，包含生成的URL
            response_data = {
                "status": "processing" if is_async_video_task else "success",
                "model": model,
                "prompt": prompt_for_log,
                "performance": perf_trace
            }

            # 添加生成的URL（如果有）
            if response_state.get("url"):
                response_data["url"] = response_state["url"]
            if response_state.get("generated_assets"):
                response_data["generated_assets"] = response_state["generated_assets"]
            if response_state.get("image_watermark"):
                response_data["image_watermark"] = response_state["image_watermark"]
            image_perf = perf_trace.get("image_generation", {}) if isinstance(perf_trace, dict) else {}
            video_perf = perf_trace.get("video_generation", {}) if isinstance(perf_trace, dict) else {}
            debug_logger.log_info(
                f"[PERF] [{request_id}] total={perf_trace.get('total_ms', 0)}ms, "
                f"select={perf_trace.get('token_select_ms', 0)}ms, "
                f"ensure_at={perf_trace.get('ensure_at_ms', 0)}ms, "
                f"project={perf_trace.get('ensure_project_ms', 0)}ms, "
                f"pipeline={perf_trace.get('generation_pipeline_ms', 0)}ms, "
                f"slot_wait={image_perf.get('slot_wait_ms', 0)}ms, "
                f"launch_queue={image_perf.get('launch_queue_wait_ms', 0)}ms, "
                f"launch_stagger={image_perf.get('launch_stagger_wait_ms', 0)}ms, "
                f"video_slot_wait={video_perf.get('slot_wait_ms', 0)}ms"
            )

            await self._log_request(
                token.id,
                request_operation,
                request_payload,
                response_data,
                200,
                duration,
                log_id=request_log_state.get("id"),
                status_text="video_submitted" if is_async_video_task else "completed",
                progress=45 if is_async_video_task else 100,
            )

        except asyncio.CancelledError:
            error_msg = "生成已取消: 客户端连接已断开"
            debug_logger.log_warning(f"[GENERATION] ⚠️ {error_msg}")
            duration = time.time() - start_time
            record_generation_result(generation_type or "unknown", "cancelled", duration)
            perf_trace["status"] = "failed"
            perf_trace["total_ms"] = int(duration * 1000)
            perf_trace["error"] = error_msg
            prompt_for_log = prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
            if response_state.get("video_continuation_started"):
                # The detached poller owns this request-log row and will replace the
                # submitted state with the eventual upstream result.
                finalize_task = None
            else:
                finalize_task = self._spawn_background_task(
                    self._log_request(
                        token.id if token else None,
                        request_operation if generation_type else "generate_unknown",
                        request_payload if 'request_payload' in locals() else {"model": model},
                        {"error": error_msg, "performance": perf_trace},
                        499,
                        duration,
                        log_id=request_log_state.get("id"),
                        status_text="failed",
                        progress=100,
                    )
                )
            if finalize_task is not None:
                try:
                    await asyncio.shield(finalize_task)
                except asyncio.CancelledError:
                    # A repeated ASGI cancellation must not cancel the detached DB write.
                    pass
            raise
        except Exception as e:
            raw_error_msg = str(e)
            # Preserve the definitive upstream verdict for the async submit
            # queue. The public message is intentionally generic and cannot
            # distinguish this risk rejection from a transient HTTP 429.
            error_code = (
                "upstream_unusual_activity"
                if isinstance(e, AngularRpcRejected)
                and e.public_error in {
                    "PUBLIC_ERROR_UNUSUAL_ACTIVITY",
                    "PUBLIC_ERROR_UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC",
                }
                else "generation_failed"
            )
            if isinstance(e, ResultStorageError):
                error_msg = str(e)
                response_status_code = 502
                error_code = "result_transfer_failed"
            elif isinstance(e, AsyncQueueExpired):
                error_msg = QUEUE_TIMEOUT_MESSAGE
                response_status_code = 408
            elif is_quota_exhausted_error(raw_error_msg) and not response_state.get("submitted_image_task"):
                await self._handle_quota_exhausted_error(
                    token,
                    raw_error_msg,
                    minimum_credits=required_credits,
                )
                token_id = getattr(token, "id", None)
                if token_id is not None:
                    quota_excluded_token_ids.add(token_id)

                if (
                    quota_switches_remaining > 0
                    and not response_state.get("submitted_video_task_id")
                    and not response_state.get("submitted_image_task")
                ):
                    switch_number = MAX_QUOTA_ACCOUNT_SWITCHES - quota_switches_remaining + 1
                    perf_trace["quota_account_switches"] = switch_number
                    perf_trace["status"] = "switching_account"
                    perf_trace["error"] = quota_exhausted_message(required_credits)
                    duration = time.time() - start_time
                    perf_trace["total_ms"] = int(duration * 1000)
                    debug_logger.log_warning(
                        f"[QUOTA] Token {token_id} exhausted; switching account "
                        f"({switch_number}/{MAX_QUOTA_ACCOUNT_SWITCHES}), "
                        f"excluded={sorted(quota_excluded_token_ids)}"
                    )
                    await self._update_request_log_progress(
                        request_log_state,
                        token_id=token_id,
                        status_text="switching_account",
                        progress=max(1, int(request_log_state.get("progress") or 0)),
                        response_extra={
                            "quota_account_switches": switch_number,
                            "request_id": request_id,
                        },
                    )
                    if pending_token_state.get("active") and token and self.load_balancer:
                        await self.load_balancer.release_pending(
                            token.id,
                            for_image_generation=(generation_type == "image"),
                            for_video_generation=(generation_type == "video"),
                            credit_cost=required_credits,
                        )
                        pending_token_state["active"] = False
                    if stream:
                        yield self._create_stream_chunk(
                            f"当前账号额度不足，正在切换其他账号重试"
                            f"（{switch_number}/{MAX_QUOTA_ACCOUNT_SWITCHES}）...\n"
                        )
                    async for chunk in self.handle_generation(
                        model=model,
                        prompt=prompt,
                        images=images,
                        stream=stream,
                        base_url_override=base_url_override,
                        video_media_id=video_media_id,
                        video_bytes=video_bytes,
                        video_mime_type=video_mime_type,
                        video_file_name=video_file_name,
                        aspect_ratio_override=aspect_ratio_override,
                        async_video_task=async_video_task,
                        watermark=watermark,
                        _quota_excluded_token_ids=quota_excluded_token_ids,
                        _quota_switches_remaining=quota_switches_remaining - 1,
                        _suppress_start_event=True,
                        _request_context=request_context,
                        image_thinking_level=image_thinking_level,
                    ):
                        yield chunk
                    return
                error_msg = quota_exhausted_message(required_credits)
                response_status_code = 503
            elif isinstance(e, AngularSubmissionUncertain) and response_state.get("submitted_image_task"):
                error_msg = "图片生成结果暂未确认，请勿重复提交。"
                response_status_code = 502
                error_code = "image_result_unconfirmed"
            elif is_native_session_error(e):
                error_msg = media_service_unavailable_message(generation_type)
                response_status_code = 503
                if isinstance(e, NativeSessionError) and e.reason in {
                    "flow_model_transport_unavailable", "flow_upsample_transport_unavailable",
                }:
                    # A missing adapter cannot recover by retrying the same queued
                    # request. End it without penalizing a healthy account/session.
                    error_msg = "当前模型或输出规格暂不支持，请更换模型或输出规格。"
                    response_status_code = 501
                if isinstance(e, NativeSessionError):
                    sessions = getattr(self.token_manager, "native_sessions", None)
                    if token and sessions is not None:
                        sessions.reject(token, e)
                    debug_logger.log_runtime_event("generation_preflight_failed", request_id=request_id,
                                                   token_id=getattr(token, "id", None), **e.diagnostic())
            elif generation_type == "video" and is_project_image_upload_error(raw_error_msg):
                error_msg, response_status_code = project_image_upload_failure_response(
                    raw_error_msg
                )
            elif (
                generation_type in {"image", "video"}
                and media_generation_failure_reason(raw_error_msg)
            ):
                error_msg, response_status_code = media_generation_failure_response(
                    generation_type,
                    raw_error_msg,
                )
            elif isinstance(e, AngularRpcRejected):
                response_status_code = e.status_code
                error_msg = ("提示词、参考素材或请求条件不符合要求，请调整后重试。"
                             if response_status_code == 400 else
                             "当前模型或请求暂不可用，请更换模型或联系管理员。")
            elif isinstance(e, AngularImageTaskFailed):
                error_msg = "图片生成失败，请稍后重试。"
                response_status_code = 502
            else:
                error_msg = f"生成失败: {raw_error_msg}"
                response_status_code = 500
            self._activate_shared_traffic_cooldown(
                raw_error_msg,
                response_status_code,
            )
            debug_logger.log_error(f"[GENERATION] ❌ {error_msg}")
            if token and not isinstance(e, AsyncQueueExpired) and self._should_record_token_error(e, response_status_code):
                # 记录错误（所有错误统一处理，不再特殊处理429）
                await self.token_manager.record_error(token.id)
            elif token:
                debug_logger.log_info(
                    f"[GENERATION] Skip token error count for token {token.id}: {error_msg}"
                )

            # 先将最终失败状态落库，再返回错误响应，避免日志停在 102。
            duration = time.time() - start_time
            record_generation_result(generation_type or "unknown", "failed", duration)
            perf_trace["status"] = "failed"
            perf_trace["total_ms"] = int(duration * 1000)
            perf_trace["error"] = error_msg
            prompt_for_log = prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
            await self._log_request(
                token.id if token else None,
                request_operation if generation_type else "generate_unknown",
                request_payload if 'request_payload' in locals() else {"model": model},
                {"error": error_msg, "performance": perf_trace,
                 **({"delivery_error": e.reason} if isinstance(e, ResultStorageError) else {}),
                 **({"image_watermark": response_state["image_watermark"]} if response_state.get("image_watermark") else {}),
                 **({"internal_failure": e.diagnostic()} if isinstance(e, NativeSessionError) else {}),
                 **({"rpc_diagnostic": e.diagnostics} if isinstance(e, AngularProtocolError) else {})},
                response_status_code,
                duration,
                log_id=request_log_state.get("id"),
                status_text="failed",
                progress=100,
            )
            if stream:
                yield self._create_stream_chunk(f"❌ {error_msg}\n")
            yield self._create_error_response(
                error_msg, status_code=response_status_code, error_code=error_code
            )
        finally:
            if pending_token_state.get("active") and token and self.load_balancer:
                await self.load_balancer.release_pending(
                    token.id,
                    for_image_generation=(generation_type == "image"),
                    for_video_generation=(generation_type == "video"),
                    credit_cost=required_credits,
                )
                pending_token_state["active"] = False


    def _get_no_token_error_message(self, generation_type: str) -> str:
        """Return a public message without exposing account inventory details."""
        return media_service_unavailable_message(generation_type)

    async def _handle_image_generation(
        self,
        token,
        project_id: str,
        model_config: dict,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        perf_trace: Optional[Dict[str, Any]] = None,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
        request_log_state: Optional[Dict[str, Any]] = None,
        pending_token_state: Optional[Dict[str, bool]] = None
    ) -> AsyncGenerator:
        """处理图片生成 (同步返回)"""

        if response_state is None:
            response_state = self._create_response_state()

        if getattr(config, "gwt_image_enabled", False):
            # Fail an invalid installation before spending upstream image credits.
            await self.image_watermark_processor.ensure_available()

        image_trace: Optional[Dict[str, Any]] = None
        if isinstance(perf_trace, dict):
            image_trace = perf_trace.setdefault("image_generation", {})
            image_trace["input_image_count"] = len(images) if images else 0

        # 不在本地等待图片硬并发槽位；请求一到就直接向上游提交。
        normalized_tier = normalize_user_paygate_tier(token.user_paygate_tier)

        if image_trace is not None:
            image_trace["slot_wait_ms"] = 0

        if images and len(images) > 0:
            await self._update_request_log_progress(request_log_state, token_id=token.id, status_text="uploading_images", progress=28)
        else:
            await self._update_request_log_progress(request_log_state, token_id=token.id, status_text="submitting_image", progress=28)

        try:
            # 上传图片 (如果有)
            upload_started_at = time.time()
            image_inputs = []
            if images and len(images) > 0:
                if stream:
                    yield self._create_stream_chunk(f"上传 {len(images)} 张参考图片...\n")

                async def upload_reference(image_bytes):
                    return await self.flow_client.upload_image(
                        token.at,
                        image_bytes,
                        model_config["aspect_ratio"],
                        project_id=project_id,
                        st=token.st,
                        token_id=token.id,
                    )
                # Legacy browser adapters retain their original serialized flow.
                upload_concurrency = (config.image_upload_concurrency
                                      if getattr(token, "auth_mode", "labs") == "flow" else 1)
                media_ids = await upload_ordered(images, upload_reference, upload_concurrency)
                for idx, media_id in enumerate(media_ids):
                    image_inputs.append({
                        "name": media_id,
                        "imageInputType": "IMAGE_INPUT_TYPE_REFERENCE"
                    })
                    if stream:
                        yield self._create_stream_chunk(f"已上传第 {idx + 1}/{len(images)} 张图片\n")
            if image_trace is not None:
                image_trace["upload_images_ms"] = int((time.time() - upload_started_at) * 1000)

            # 调用生成API
            if stream:
                if images and len(images) > 0:
                    yield self._create_stream_chunk("参考图片上传完成，正在进行打码验证...\n")
                else:
                    yield self._create_stream_chunk("正在进行打码验证并提交图片生成请求...\n")

            async def _image_progress_callback(status_text: str, progress: int):
                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text=status_text,
                    progress=progress,
                    response_extra=({"image_task": response_state["submitted_image_task"]}
                                    if response_state.get("submitted_image_task") else None),
                )

            async def _image_task_callback(receipt: Dict[str, Any]):
                # Persist the server-assigned identity as soon as it is accepted,
                # even if polling later times out or the caller disconnects.
                response_state["submitted_image_task"] = dict(receipt)
                if image_trace is not None:
                    image_trace["image_task"] = dict(receipt)
                await self._update_request_log_progress(
                    request_log_state, token_id=token.id, status_text="image_polling", progress=60,
                    response_extra={"image_task": dict(receipt)},
                )

            generate_started_at = time.time()
            result, generation_session_id, upstream_trace = await self.flow_client.generate_image(
                at=token.at,
                project_id=project_id,
                prompt=prompt,
                model_name=model_config["model_name"],
                aspect_ratio=model_config["aspect_ratio"],
                image_inputs=image_inputs,
                token_id=token.id,
                token_image_concurrency=token.image_concurrency,
                progress_callback=_image_progress_callback,
                image_task_callback=_image_task_callback,
                **({"thinking_level": model_config["thinking_level"]}
                   if model_config.get("thinking_level") else {}),
                **({"image_resolution": model_config["image_resolution"]}
                   if model_config.get("image_resolution") else {}),
            )
            if image_trace is not None:
                image_trace["generate_api_ms"] = int((time.time() - generate_started_at) * 1000)
                image_trace["upstream_trace"] = upstream_trace
                attempts = upstream_trace.get("generation_attempts") if isinstance(upstream_trace, dict) else None
                if isinstance(attempts, list) and attempts:
                    first_attempt = attempts[0] if isinstance(attempts[0], dict) else {}
                    image_trace["launch_queue_wait_ms"] = int(first_attempt.get("launch_queue_ms") or 0)
                    image_trace["launch_stagger_wait_ms"] = int(first_attempt.get("launch_stagger_ms") or 0)
            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="image_generated",
                progress=72,
            )

            # 提取URL和mediaId
            media = result.get("media", [])
            if not media:
                self._mark_generation_failed(generation_result, "\u751f\u6210\u7ed3\u679c\u4e3a\u7a7a")
                yield self._create_error_response("生成结果为空", status_code=502)
                return

            image_url = media[0]["image"]["generatedImage"]["fifeUrl"]
            media_id = media[0].get("name")  # 用于 upsample
            response_state["generated_assets"] = {
                "type": "image",
                "origin_image_url": image_url
            }

            # 检查是否需要 upsample
            upsample_resolution = model_config.get("upsample")
            if upsample_resolution and not media_id:
                self._mark_generation_failed(generation_result, "Flow image result has no media ID for upscale", status_code=502)
                yield self._create_error_response("图片已生成，但缺少放大所需的媒体 ID；请勿立即重复提交。", status_code=502)
                return
            if upsample_resolution and media_id:
                upsample_started_at = time.time()
                resolution_name = "4K" if "4K" in upsample_resolution else "2K"
                await self._update_request_log_progress(request_log_state, token_id=token.id, status_text=f"upsampling_{resolution_name.lower()}", progress=82)
                if stream:
                    yield self._create_stream_chunk(f"正在放大图片到 {resolution_name}...\n")

                # 4K/2K 图片重试逻辑 - 使用配置的最大重试次数
                max_retries = config.flow_max_retries
                for retry_attempt in range(max_retries):
                    try:
                        # 调用 upsample API
                        encoded_image = await self.flow_client.upsample_image(
                            at=token.at,
                            project_id=project_id,
                            media_id=media_id,
                            target_resolution=upsample_resolution,
                            user_paygate_tier=normalized_tier,
                            session_id=generation_session_id,
                            token_id=token.id
                        )

                        if encoded_image:
                            debug_logger.log_info(f"[UPSAMPLE] 图片已放大到 {resolution_name}")

                            if stream:
                                yield self._create_stream_chunk(f"✅ 图片已放大到 {resolution_name}\n")

                            # 2K/4K 图片统一落盘为真实文件，日志里只保留链接。
                            response_state["generated_assets"] = {
                                "type": "image",
                                "origin_image_url": image_url,
                                "upscaled_image": {
                                    "resolution": resolution_name
                                }
                            }

                            try:
                                await self._update_request_log_progress(
                                    request_log_state,
                                    token_id=token.id,
                                    status_text="caching_image",
                                    progress=90,
                                )
                                if stream:
                                    yield self._create_stream_chunk(f"缓存 {resolution_name} 图片中...\n")
                                cached_filename = await self.file_cache.cache_base64_image(encoded_image, resolution_name)
                                local_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                                local_url = await self._deliver_result(local_url, "image", response_state)
                                response_state["url"] = local_url
                                response_state["generated_assets"]["upscaled_image"]["local_url"] = local_url
                                response_state["generated_assets"]["upscaled_image"]["url"] = local_url
                                self._mark_generation_succeeded(generation_result)
                                if stream:
                                    yield self._create_stream_chunk(f"✅ {resolution_name} 图片缓存成功\n")
                                    yield self._create_stream_chunk(
                                        f"![Generated Image]({local_url})",
                                        finish_reason="stop"
                                    )
                                else:
                                    yield self._create_completion_response(
                                        local_url,
                                        media_type="image"
                                    )
                                if image_trace is not None:
                                    image_trace["upsample_ms"] = int((time.time() - upsample_started_at) * 1000)
                                return
                            except Exception as e:
                                if isinstance(e, ResultStorageError):
                                    raise
                                if getattr(config, "result_storage_config", {}).get("result_transfer_enabled"):
                                    raise ResultStorageError("image_transfer_failed") from None
                                debug_logger.log_error(f"Failed to cache {resolution_name} image: {str(e)}")
                                response_state["url"] = image_url
                                response_state["generated_assets"]["upscaled_image"]["local_url"] = None
                                response_state["generated_assets"]["upscaled_image"]["url"] = image_url
                                response_state["generated_assets"]["upscaled_image"]["delivery_mode"] = "inline_base64_fallback"
                                self._mark_generation_succeeded(generation_result)
                                base64_url = f"data:image/jpeg;base64,{encoded_image}"
                                if stream:
                                    cache_error = self._normalize_error_message(e, max_length=120)
                                    yield self._create_stream_chunk(f"⚠️ 缓存失败: {cache_error}，返回内联图片...\n")
                                    yield self._create_stream_chunk(
                                        f"![Generated Image]({base64_url})",
                                        finish_reason="stop"
                                    )
                                else:
                                    yield self._create_completion_response(
                                        base64_url,
                                        media_type="image"
                                    )
                                if image_trace is not None:
                                    image_trace["upsample_ms"] = int((time.time() - upsample_started_at) * 1000)
                                return
                        else:
                            debug_logger.log_warning("[UPSAMPLE] 返回结果为空")
                            if stream:
                                yield self._create_stream_chunk(f"⚠️ 放大失败，返回原图...\n")
                            break  # 空结果不重试

                    except Exception as e:
                        if isinstance(e, ResultStorageError):
                            raise
                        error_str = str(e)
                        debug_logger.log_error(f"[UPSAMPLE] 放大失败 (尝试 {retry_attempt + 1}/{max_retries}): {error_str}")
                        
                        # 检查是否是可重试错误（403、reCAPTCHA、超时等）
                        retry_reason = self.flow_client._get_retry_reason(error_str)
                        if retry_reason and retry_attempt < max_retries - 1:
                            if stream:
                                yield self._create_stream_chunk(f"⚠️ 放大遇到{retry_reason}，正在重试 ({retry_attempt + 2}/{max_retries})...\n")
                            # 等待一小段时间后重试
                            await asyncio.sleep(1)
                            continue
                        else:
                            if stream:
                                yield self._create_stream_chunk(f"⚠️ 放大失败: {error_str}，返回原图...\n")
                            break
                if image_trace is not None:
                    image_trace["upsample_ms"] = int((time.time() - upsample_started_at) * 1000)
                self._mark_generation_failed(generation_result, "Flow image upscale did not return the requested resolution", status_code=502)
                yield self._create_error_response(
                    f"图片已生成，但放大到 {resolution_name} 失败；请勿立即重复提交。", status_code=502,
                )
                return

            local_url = image_url
            native_resolution_label = str(model_config.get("image_resolution") or "1k").upper()
            cache_started_at = time.time()
            if requires_authenticated_image_download(image_url):
                await self._update_request_log_progress(
                    request_log_state, token_id=token.id, status_text="caching_image", progress=90,
                    response_extra=({"image_task": response_state["submitted_image_task"]}
                                    if response_state.get("submitted_image_task") else None),
                )
                try:
                    raw = await self.flow_client.download_flow_image(token.id, project_id, image_url)
                    cached_filename = await self.file_cache.cache_image_bytes(raw)
                    local_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                except Exception as exc:
                    # A session-bound 403 URL is never a usable fallback result.
                    if image_trace is not None:
                        image_trace["download_error"] = (exc.diagnostics if isinstance(exc, AngularProtocolError)
                                                         else {"error_type": type(exc).__name__})
                    raise ResultStorageError("image_download_failed") from None
            elif config.cache_enabled and not self._result_has_proxy_mapping(image_url):
                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text="caching_image",
                    progress=90,
                )
                if stream:
                    yield self._create_stream_chunk(f"正在缓存 {native_resolution_label} 图片文件...\n")
                try:
                    cached_filename = await self.file_cache.download_and_cache(image_url, "image")
                    local_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                    if stream:
                        yield self._create_stream_chunk(f"✅ {native_resolution_label} 图片缓存成功,准备返回缓存地址...\n")
                except Exception as e:
                    debug_logger.log_error(f"Failed to cache {native_resolution_label} image: {str(e)}")
                    local_url = image_url
                    if stream:
                        cache_error = self._normalize_error_message(e, max_length=120)
                        yield self._create_stream_chunk(f"⚠️ 缓存失败: {cache_error}\n正在返回源链接...\n")
            elif stream:
                yield self._create_stream_chunk("缓存已关闭,正在返回官方图片链接...\n")
            if image_trace is not None:
                image_trace["cache_image_ms"] = int((time.time() - cache_started_at) * 1000)

            local_url = await self._deliver_result(local_url, "image", response_state)
            # 返回结果
            # 存储URL用于日志记录
            response_state["url"] = local_url
            response_state["generated_assets"] = {
                "type": "image",
                "origin_image_url": image_url,
                "final_image_url": local_url
            }
            self._mark_generation_succeeded(generation_result)

            if stream:
                yield self._create_stream_chunk(
                    f"![Generated Image]({local_url})",
                    finish_reason="stop"
                )
            else:
                yield self._create_completion_response(
                    local_url,  # 直接传URL,让方法内部格式化
                    media_type="image"
                )

        finally:
            pass

    async def _handle_video_generation(
        self,
        token,
        project_id: str,
        model_config: dict,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        perf_trace: Optional[Dict[str, Any]] = None,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
        request_log_state: Optional[Dict[str, Any]] = None,
        pending_token_state: Optional[Dict[str, bool]] = None,
        video_media_id: Optional[str] = None,
        video_bytes: Optional[bytes] = None,
        video_mime_type: Optional[str] = None,
        video_file_name: Optional[str] = None,
        aspect_ratio_override: Optional[str] = None,
        async_task: bool = False,
        watermark: bool = False,
    ) -> AsyncGenerator:
        """处理视频生成 (异步轮询)"""

        if response_state is None:
            response_state = self._create_response_state()

        video_trace: Optional[Dict[str, Any]] = None
        if isinstance(perf_trace, dict):
            video_trace = perf_trace.setdefault("video_generation", {})
            video_trace["input_image_count"] = len(images) if images else 0
            video_trace["input_video_present"] = bool(video_media_id or video_bytes)

        # 不在本地等待视频硬并发槽位；请求一到就直接向上游提交。
        normalized_tier = normalize_user_paygate_tier(token.user_paygate_tier)

        if video_trace is not None:
            video_trace["slot_wait_ms"] = 0

        await self._update_request_log_progress(request_log_state, token_id=token.id, status_text="preparing_video", progress=24)

        submit_started_at: Optional[float] = None
        try:
            # 获取模型类型和配置
            video_type = model_config.get("video_type")
            supports_images = model_config.get("supports_images", False)
            min_images = model_config.get("min_images", 0)
            max_images = model_config.get("max_images", 0)
            use_v2_model_config = bool(model_config.get("use_v2_model_config", False))

            # 根据账号tier自动调整模型 key
            user_tier = normalized_tier

            original_model_key = model_config["model_key"]
            model_key, tier_message = self._resolve_video_model_key_for_tier(model_config, user_tier)
            if tier_message:
                if stream:
                    yield self._create_stream_chunk(f"{tier_message}\n")
                debug_logger.log_info(f"[VIDEO] 账号层级模型调整: {original_model_key} -> {model_key}")
            elif user_tier == "PAYGATE_TIER_TWO" and original_model_key == model_key:
                debug_logger.log_info(f"[VIDEO] TIER_TWO 账号，未找到有效 ultra 变体，保持模型: {model_key}")

            # 更新 model_config 中的 model_key
            model_config = dict(model_config)  # 创建副本避免修改原配置
            model_config["model_key"] = model_key
            if model_config.get("allow_aspect_ratio_override") and aspect_ratio_override in {
                "VIDEO_ASPECT_RATIO_LANDSCAPE",
                "VIDEO_ASPECT_RATIO_PORTRAIT",
            }:
                model_config["aspect_ratio"] = aspect_ratio_override

            # 图片数量
            image_count = len(images) if images else 0
            has_video_input = bool(video_media_id or video_bytes)
            source_duration_ns = None
            source_fps = 24.0
            if model_config.get("source_output_seconds"):
                from .video_probe import prepare_omni_source, validate_omni_source
                if not video_bytes:
                    raise ValueError("Omni 1.2 public video references require downloadable media")
                prepare_started_at = time.monotonic()
                video_bytes, probe = await prepare_omni_source(video_bytes, model_config["source_output_seconds"])
                if probe["retimed"]:
                    # A transformed file needs a fresh asset, even if a caller
                    # also supplied an old media ID or a non-MP4 filename.
                    video_media_id = None
                    video_mime_type = "video/mp4"
                    video_file_name = "reference-retimed.mp4"
                    debug_logger.log_info(
                        f"[V2V] Retimed reference {probe['original_duration']:.3f}s -> "
                        f"{probe['duration']:.3f}s (speed={probe['speed']:.4f})"
                    )
                    if stream:
                        yield self._create_stream_chunk(
                            f"参考视频已自动变速：{probe['original_duration']:.2f} 秒 → {probe['duration']:.2f} 秒\n"
                        )
                if video_trace is not None:
                    video_trace["reference_video_processing"] = {
                        **probe, "target_seconds": model_config["source_output_seconds"],
                        "elapsed_ms": int((time.monotonic() - prepare_started_at) * 1000),
                    }
                source_fps = probe["fps"]

            # ========== 验证和处理图片 ==========

            # T2V: 文生视频 - 不支持图片
            if video_type == "t2v":
                if image_count > 0:
                    if stream:
                        yield self._create_stream_chunk("⚠️ 文生视频模型不支持上传图片,将忽略图片仅使用文本提示词生成\n")
                    debug_logger.log_warning(f"[T2V] 模型 {model_config['model_key']} 不支持图片,已忽略 {image_count} 张图片")
                images = None  # 清空图片
                image_count = 0

            # I2V: 首尾帧模型 - 需要1-2张图片
            elif video_type == "i2v":
                if image_count < min_images or image_count > max_images:
                    error_msg = f"❌ 首尾帧模型需要 {min_images}-{max_images} 张图片,当前提供了 {image_count} 张"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    self._mark_generation_failed(generation_result, error_msg, status_code=400)
                    yield self._create_error_response(error_msg, status_code=400)
                    return

            # R2V: 多图生成 - 当前上游协议最多 3 张参考图
            elif video_type == "r2v":
                if image_count < min_images or (max_images is not None and image_count > max_images):
                    error_msg = f"❌ 多图视频模型需要 {min_images}-{max_images} 张参考图,当前提供了 {image_count} 张"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    self._mark_generation_failed(generation_result, error_msg, status_code=400)
                    yield self._create_error_response(error_msg, status_code=400)
                    return

            # V2V: reference images plus one reference video
            elif video_type == "v2v":
                if not has_video_input:
                    error_msg = "❌ 视频编辑模型需要提供参考视频"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    self._mark_generation_failed(generation_result, error_msg, status_code=400)
                    yield self._create_error_response(error_msg, status_code=400)
                    return
                if model_config.get("source_credit_rate") and video_bytes and not video_media_id:
                    duration = _mp4_duration_seconds(video_bytes)
                    if duration is not None:
                        source_duration_ns = round(duration * 10**9)
                if image_count < min_images or (max_images is not None and image_count > max_images):
                    error_msg = f"❌ 视频编辑模型需要 {min_images}-{max_images} 张参考图,当前提供了 {image_count} 张"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    self._mark_generation_failed(generation_result, error_msg, status_code=400)
                    yield self._create_error_response(error_msg, status_code=400)
                    return

            # ========== 上传图片 ==========
            frame_crops = {}
            if (video_type == "i2v" and image_count in (1, 2)
                    and await self.flow_client.uses_flow_session(token.id)):
                frame_crops["start_crop"] = video_frame_crop(images[0], model_config["aspect_ratio"])
                if image_count == 2:
                    frame_crops["end_crop"] = video_frame_crop(images[1], model_config["aspect_ratio"])
            start_media_id = None
            end_media_id = None
            if model_config.get("source_credit_rate") and video_media_id:
                source_duration_ns = await self.flow_client.get_source_video_duration_ns(
                    token.id, project_id, video_media_id)
            if source_duration_ns is not None and not model_config.get("source_output_seconds") and not 3 * 10**9 <= source_duration_ns < 11 * 10**9:
                error_msg = "Omni 1.2 Flash 编辑的参考视频时长需为 3–10 秒档"
                self._mark_generation_failed(generation_result, error_msg, status_code=400)
                yield self._create_error_response(error_msg, status_code=400)
                return
            reference_images = []
            video_end_frame_index = 240

            if stream:
                if video_type == "i2v" and image_count == 1:
                    yield self._create_stream_chunk("上传首帧图片...\n")
                elif video_type == "i2v" and image_count == 2:
                    yield self._create_stream_chunk("上传首帧和尾帧图片...\n")
                elif video_type in {"r2v", "v2v"} and images:
                    yield self._create_stream_chunk(f"上传 {image_count} 张参考图片...\n")

            async def _upload_video_images(
                active_project_id: str,
            ) -> tuple[Optional[str], Optional[str], List[Dict[str, str]]]:
                uploaded_start_media_id: Optional[str] = None
                uploaded_end_media_id: Optional[str] = None
                uploaded_reference_images: List[Dict[str, str]] = []

                if video_type == "i2v" and images:
                    uploaded_start_media_id = await self.flow_client.upload_image(
                        token.at,
                        images[0],
                        model_config["aspect_ratio"],
                        project_id=active_project_id,
                        st=token.st,
                        token_id=token.id,
                        model_key=model_key,
                    )
                    if image_count == 2:
                        uploaded_end_media_id = await self.flow_client.upload_image(
                            token.at,
                            images[1],
                            model_config["aspect_ratio"],
                            project_id=active_project_id,
                            st=token.st,
                            token_id=token.id,
                            model_key=model_key,
                        )
                elif video_type in {"r2v", "v2v"} and images:
                    for img in images:
                        media_id = await self.flow_client.upload_image(
                            token.at,
                            img,
                            model_config["aspect_ratio"],
                            project_id=active_project_id,
                            st=token.st,
                            token_id=token.id,
                            model_key=model_key,
                        )
                        uploaded_reference_images.append({
                            "imageUsageType": "IMAGE_USAGE_TYPE_ASSET",
                            "mediaId": media_id,
                        })
                return (
                    uploaded_start_media_id,
                    uploaded_end_media_id,
                    uploaded_reference_images,
                )

            upload_project_failover_attempted = False
            while True:
                try:
                    start_media_id, end_media_id, reference_images = (
                        await _upload_video_images(project_id)
                    )
                    break
                except Exception as upload_error:
                    if (
                        upload_project_failover_attempted
                        or (model_config.get("source_credit_rate") and video_media_id)
                        or not is_project_image_upload_invalid_argument_error(upload_error)
                    ):
                        raise
                    upload_project_failover_attempted = True
                    try:
                        replacement_project_id = (
                            await self.token_manager.ensure_project_exists(token.id)
                        )
                    except Exception as failover_error:
                        debug_logger.log_warning(
                            "[UPLOAD] Could not prepare a replacement project after "
                            f"invalid image upload: {failover_error}"
                        )
                        raise upload_error from failover_error
                    if not replacement_project_id or replacement_project_id == project_id:
                        raise
                    previous_project_id = project_id
                    project_id = replacement_project_id
                    if video_trace is not None:
                        video_trace["upload_project_failover_count"] = 1
                        video_trace["upload_project_id"] = project_id
                    debug_logger.log_warning(
                        "[UPLOAD] Project-scoped image upload remained invalid after JPEG "
                        f"normalization; retrying once with another project "
                        f"(token_id={token.id}, from={previous_project_id}, to={project_id})"
                    )

            if video_type == "i2v" and start_media_id:
                if end_media_id:
                    debug_logger.log_info(
                        f"[I2V] 上传首尾帧: {start_media_id}, {end_media_id}"
                    )
                else:
                    debug_logger.log_info(f"[I2V] 仅上传首帧: {start_media_id}")
            elif video_type == "r2v":
                debug_logger.log_info(f"[R2V] 上传了 {len(reference_images)} 张参考图片")

            # ========== 调用生成API ==========
            if stream and video_type != "v2v":
                yield self._create_stream_chunk("提交视频生成任务...\n")
            if video_type == "v2v":
                if not video_media_id and video_bytes:
                    try:
                        video_duration_seconds = (probe["duration"] if model_config.get("source_output_seconds")
                                                  else _validate_reference_video_duration(video_bytes))
                    except ValueError as exc:
                        error_msg = f"❌ {exc}"
                        if stream:
                            yield self._create_stream_chunk(f"{error_msg}\n")
                        self._mark_generation_failed(generation_result, error_msg, status_code=400)
                        yield self._create_error_response(error_msg, status_code=400)
                        return
                    video_end_frame_index = _video_end_frame_index_from_bytes(video_bytes)
                    if video_trace is not None:
                        if video_duration_seconds is not None:
                            video_trace["input_video_duration_seconds"] = round(video_duration_seconds, 3)
                        video_trace["input_video_end_frame_index"] = video_end_frame_index
                    if stream:
                        yield self._create_stream_chunk("上传参考视频...\n")
                    video_upload = await self.flow_client.upload_video_with_metadata(
                        token_id=token.id,
                        model_key=model_key,
                        st=token.st,
                        project_id=project_id,
                        video_bytes=video_bytes,
                        mime_type=video_mime_type or "video/mp4",
                        file_name=video_file_name or "upload.mp4",
                    )
                    video_media_id = str(video_upload.get("mediaServerId") or "").strip()
                    video_workflow_id = str(video_upload.get("workflowServerId") or "").strip()
                    if not video_media_id:
                        raise RuntimeError(f"upload-video final response missing mediaServerId: {video_upload}")
                    if stream:
                        yield self._create_stream_chunk("设置参考视频截取区间...\n")
                    if video_upload.get("transport") != "angular":
                        await self.flow_client.update_video_offset(
                            st=token.st,
                            media_id=video_media_id,
                            start_offset="0s",
                            end_offset=_video_offset_end_from_duration(video_duration_seconds),
                        )
                    if stream:
                        yield self._create_stream_chunk("等待参考视频处理完成...\n")
                    await self.flow_client.wait_uploaded_video_ready(
                        token_id=token.id,
                        transport=video_upload.get("transport"),
                        at=token.at,
                        project_id=project_id,
                        media_id=video_media_id,
                    )
                    if video_workflow_id and video_upload.get("transport") != "angular":
                        await self.flow_client.update_flow_workflow_primary_media(
                            at=token.at,
                            project_id=project_id,
                            workflow_id=video_workflow_id,
                            media_id=video_media_id,
                        )
                debug_logger.log_info(f"[V2V] Uploaded {len(reference_images)} reference images, video={str(video_media_id or '')[:12]}...")
                if model_config.get("source_credit_rate"):
                    if source_duration_ns is None or model_config.get("source_output_seconds"):
                        source_duration_ns = await self.flow_client.get_source_video_duration_ns(
                            token.id, project_id, video_media_id)
                    if model_config.get("source_output_seconds"):
                        validate_omni_source(source_duration_ns / 10**9, model_config["source_output_seconds"])
                    elif not 3 * 10**9 <= source_duration_ns < 11 * 10**9:
                        error_msg = "Omni 1.2 Flash 编辑的参考视频时长需为 3–10 秒档"
                        self._mark_generation_failed(generation_result, error_msg, status_code=400)
                        yield self._create_error_response(error_msg, status_code=400)
                        return
                    video_end_frame_index = (round(source_duration_ns * source_fps / 10**9)
                                             if model_config.get("source_output_seconds")
                                             else source_duration_ns * 24 // 10**9)
                    if isinstance(video_trace, dict):
                        video_trace["input_video_end_frame_index"] = video_end_frame_index
                        video_trace["input_video_duration_seconds"] = round(source_duration_ns / 10**9, 3)
                        if model_config.get("source_output_seconds"):
                            video_trace["input_video_fps"] = source_fps
                if stream:
                    yield self._create_stream_chunk("提交视频生成任务...\n")

            submit_started_at = time.time()

            # I2V: 首尾帧生成
            if video_type == "i2v" and start_media_id:
                if end_media_id:
                    # 有首尾帧
                    result = await self.flow_client.generate_video_start_end(
                        at=token.at,
                        project_id=project_id,
                        prompt=prompt,
                        model_key=model_config["model_key"],
                        aspect_ratio=model_config["aspect_ratio"],
                        start_media_id=start_media_id,
                        end_media_id=end_media_id,
                        **frame_crops,
                        use_v2_model_config=use_v2_model_config,
                        output_resolution=model_config.get("output_resolution"),
                        user_paygate_tier=normalized_tier,
                        token_id=token.id,
                        token_video_concurrency=token.video_concurrency,
                    )
                else:
                    # 只有首帧 - 需要去掉 model_key 中的 _fl
                    # 情况1: _fl_ 在中间 (如 veo_3_1_i2v_s_fast_fl_ultra_relaxed -> veo_3_1_i2v_s_fast_ultra_relaxed)
                    # 情况2: _fl 在结尾 (如 veo_3_1_i2v_s_fast_ultra_fl -> veo_3_1_i2v_s_fast_ultra)
                    actual_model_key = model_config["model_key"].replace("_fl_", "_")
                    if actual_model_key.endswith("_fl"):
                        actual_model_key = actual_model_key[:-3]
                    debug_logger.log_info(f"[I2V] 单帧模式，model_key: {model_config['model_key']} -> {actual_model_key}")
                    result = await self.flow_client.generate_video_start_image(
                        at=token.at,
                        project_id=project_id,
                        prompt=prompt,
                        model_key=actual_model_key,
                        aspect_ratio=model_config["aspect_ratio"],
                        start_media_id=start_media_id,
                        **frame_crops,
                        use_v2_model_config=use_v2_model_config,
                        output_resolution=model_config.get("output_resolution"),
                        user_paygate_tier=normalized_tier,
                        token_id=token.id,
                        token_video_concurrency=token.video_concurrency,
                    )

            # R2V: 多图生成
            elif video_type == "r2v" and reference_images:
                result = await self.flow_client.generate_video_reference_images(
                    at=token.at,
                    project_id=project_id,
                    prompt=prompt,
                    model_key=model_config["model_key"],
                    aspect_ratio=model_config["aspect_ratio"],
                    reference_images=reference_images,
                    user_paygate_tier=normalized_tier,
                    token_id=token.id,
                    token_video_concurrency=token.video_concurrency,
                    suppress_scene_id_metadata=bool(model_config.get("suppress_scene_id_metadata", False)),
                    output_resolution=model_config.get("output_resolution", "VIDEO_RESOLUTION_720P"),
                )

            # V2V: 参考图 + 视频生成
            elif video_type == "v2v" and video_media_id and (reference_images or model_config.get("source_output_seconds")):
                result = await self.flow_client.generate_video_edit_video(
                    at=token.at,
                    project_id=project_id,
                    prompt=prompt,
                    model_key=model_config["model_key"],
                    aspect_ratio=model_config["aspect_ratio"],
                    video_media_id=video_media_id,
                    reference_images=reference_images,
                    video_end_frame_index=video_end_frame_index,
                    **({"source_duration_ns": source_duration_ns} if source_duration_ns is not None else {}),
                    output_resolution=model_config["output_resolution"],
                    user_paygate_tier=normalized_tier,
                    token_id=token.id,
                    token_video_concurrency=token.video_concurrency,
                )

            # Extend: 视频续写
            elif video_type == "extend":
                if not video_media_id:
                    error_msg = "❌ 视频续写需要提供源视频的 mediaGenerationId，请在 image_url 中传入 extend://VIDEO_MEDIA_ID"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    self._mark_generation_failed(generation_result, error_msg, status_code=400)
                    yield self._create_error_response(error_msg, status_code=400)
                    return

                debug_logger.log_info(f"[EXTEND] 续写视频: {video_media_id}")
                if stream:
                    yield self._create_stream_chunk(f"视频续写任务提交中，源视频: {video_media_id[:8]}...\n")
                result = await self.flow_client.generate_video_extend(
                    at=token.at,
                    project_id=project_id,
                    prompt=prompt,
                    video_media_id=video_media_id,
                    model_key=model_config["model_key"],
                    aspect_ratio=model_config["aspect_ratio"],
                    user_paygate_tier=normalized_tier,
                    token_id=token.id,
                    token_video_concurrency=token.video_concurrency,
                )

            # T2V 或 R2V无图: 纯文本生成
            else:
                result = await self.flow_client.generate_video_text(
                    at=token.at,
                    project_id=project_id,
                    prompt=prompt,
                    model_key=model_config["model_key"],
                    aspect_ratio=model_config["aspect_ratio"],
                    use_v2_model_config=use_v2_model_config,
                    output_resolution=model_config.get("output_resolution"),
                    user_paygate_tier=normalized_tier,
                    token_id=token.id,
                    token_video_concurrency=token.video_concurrency,
                )
            if video_trace is not None:
                video_trace["submit_generation_ms"] = int((time.time() - submit_started_at) * 1000)

            # 获取task_id和operations
            operations = result.get("operations", [])
            if not operations:
                self._mark_generation_failed(generation_result, "\u751f\u6210\u4efb\u52a1\u521b\u5efa\u5931\u8d25")
                yield self._create_error_response("生成任务创建失败", status_code=502)
                return

            operation = operations[0]
            if model_config.get("source_output_seconds"):
                operation["billing_usage"] = {
                    "version": 1, "input_video_seconds": source_duration_ns / 10**9,
                    "input_video_seconds_source": "upstream",
                }
                operation["output_seconds"] = model_config["source_output_seconds"]
            task_id = operation["operation"]["name"]
            scene_id = operation.get("sceneId")

            # 保存Task到数据库
            task = Task(
                task_id=task_id,
                token_id=token.id,
                model=model_config["model_key"],
                prompt=prompt,
                status="processing",
                progress=45,
                scene_id=scene_id,
                project_id=project_id,
                operations=operations,
                watermark=bool(watermark),
            )
            await self.db.create_task(task)
            response_state["submitted_video_task_id"] = task_id
            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="video_submitted",
                progress=45,
                response_extra={"task_id": task_id, "scene_id": scene_id},
            )

            # 轮询结果
            if stream:
                yield self._create_stream_chunk(f"视频生成中...\n")

            # 检查是否需要放大
            if async_task:
                response_state["async_task_id"] = task_id
                async_result_log_state = await self._start_async_video_result_log(
                    token_id=token.id,
                    task_id=task_id,
                    model=model_config["model_key"],
                    prompt=prompt,
                    project_id=project_id,
                    scene_id=scene_id,
                    operations=operations,
                    request_id=perf_trace.get("request_id") if isinstance(perf_trace, dict) else None,
                    watermark=bool(watermark),
                )
                self._mark_generation_succeeded(generation_result)
                transfer_pending_reservation = bool(
                    isinstance(pending_token_state, dict)
                    and pending_token_state.get("active")
                    and model_config.get("credit_cost") is not None
                )
                self._spawn_background_task(
                    self._run_video_task_background(
                        token=token,
                        project_id=project_id,
                        operations=operations,
                        upsample_config=model_config.get("upsample"),
                        response_state=dict(response_state),
                        request_log_state=async_result_log_state,
                        extend_source_media_id=video_media_id if video_type == "extend" else None,
                        watermark=bool(watermark),
                        record_usage_on_success=True,
                        release_pending_on_finish=transfer_pending_reservation,
                        pending_credit_cost=model_config.get("credit_cost"),
                    )
                )
                if transfer_pending_reservation:
                    pending_token_state["active"] = False
                yield self._create_video_task_response(
                    task_id=task_id,
                    model=model_config["model_key"],
                    status="processing",
                    progress=45,
                )
                return

            upsample_config = model_config.get("upsample")

            # 如果是 extend，传入源视频 media_id 用于后续拼接
            extend_source_id = video_media_id if video_type == "extend" else None
            try:
                async for chunk in self._poll_video_result(
                    token,
                    project_id,
                    operations,
                    stream,
                    upsample_config,
                    generation_result,
                    response_state,
                    request_log_state,
                    extend_source_media_id=extend_source_id,
                    watermark=bool(watermark),
                ):
                    yield chunk
            except asyncio.CancelledError:
                # The upstream task already exists. A caller/reverse-proxy timeout must not
                # abandon it in SQLite at 45%; detach polling from the cancelled request.
                continuation_log_state = dict(request_log_state or {})
                continuation_log_state.update({
                    "async_result_log": True,
                    "started_at": float(continuation_log_state.get("started_at") or time.time()),
                    "operation": str(continuation_log_state.get("operation") or "generate_video"),
                    "request_payload": dict(continuation_log_state.get("request_payload") or {}),
                })
                response_state["video_continuation_started"] = True
                transfer_pending_reservation = bool(
                    isinstance(pending_token_state, dict)
                    and pending_token_state.get("active")
                    and model_config.get("credit_cost") is not None
                )
                self._spawn_background_task(
                    self._run_video_task_background(
                        token=token,
                        project_id=project_id,
                        operations=operations,
                        upsample_config=upsample_config,
                        response_state=dict(response_state),
                        request_log_state=continuation_log_state,
                        extend_source_media_id=extend_source_id,
                        watermark=bool(watermark),
                        record_usage_on_success=True,
                        release_pending_on_finish=transfer_pending_reservation,
                        pending_credit_cost=model_config.get("credit_cost"),
                    )
                )
                if transfer_pending_reservation:
                    pending_token_state["active"] = False
                debug_logger.log_warning(
                    f"[VIDEO] client disconnected after submit; polling continues in background "
                    f"task={_operation_task_id(operations)}"
                )
                raise

        finally:
            if (
                video_trace is not None
                and submit_started_at is not None
                and "submit_generation_ms" not in video_trace
            ):
                # Preserve submit latency on failures as well as successes. This is
                # the critical timing for distinguishing upload work from a rejected
                # Flow launch request.
                video_trace["submit_generation_ms"] = int(
                    (time.time() - submit_started_at) * 1000
                )

    async def _run_video_task_background(
        self,
        *,
        token,
        project_id: str,
        operations: List[Dict],
        upsample_config: Optional[Dict],
        response_state: Dict[str, Any],
        request_log_state: Optional[Dict[str, Any]],
        extend_source_media_id: Optional[str],
        watermark: bool,
        record_usage_on_success: bool = False,
        release_pending_on_finish: bool = False,
        pending_credit_cost: Optional[int] = None,
    ) -> None:
        generation_result = self._create_generation_result()
        terminal_started_at = float(
            (request_log_state or {}).get("started_at") or time.time()
        )
        try:
            async for _ in self._poll_video_result(
                token,
                project_id,
                operations,
                False,
                upsample_config,
                generation_result,
                response_state,
                request_log_state,
                extend_source_media_id=extend_source_media_id,
                watermark=watermark,
            ):
                pass
            if generation_result.get("success") and record_usage_on_success:
                await self.token_manager.record_usage(token.id, is_video=True)
                await self.token_manager.record_success(token.id)
            if generation_result.get("success"):
                record_generation_result(
                    "video",
                    "success",
                    max(0.0, time.time() - terminal_started_at),
                )
            else:
                error_msg = generation_result.get("error_message") or "video task failed"
                status_code = int(generation_result.get("status_code") or 500)
                record_generation_result(
                    "video",
                    "failed",
                    max(0.0, time.time() - terminal_started_at),
                )
                if not generation_result.get("account_error_exempt") and self._should_record_token_error(error_msg, status_code):
                    await self.token_manager.record_error(token.id)
                else:
                    debug_logger.log_info(
                        f"[VIDEO ASYNC] Skip token error count for token {token.id}: {error_msg}"
                    )
        except Exception as exc:
            error_msg = self._normalize_error_message(exc)
            record_generation_result(
                "video",
                "failed",
                max(0.0, time.time() - terminal_started_at),
            )
            debug_logger.log_error(f"[VIDEO ASYNC] background task failed: {error_msg}")
            await self._fail_video_task(operations, error_msg)
            await self._finalize_async_video_result_log(
                request_log_state,
                token_id=token.id,
                response_data={
                    "status": "failed",
                    "error": error_msg,
                    "task_id": _operation_task_id(operations),
                },
                status_code=500,
                status_text="failed",
                progress=100,
            )
            if self._should_record_token_error(exc, 500):
                await self.token_manager.record_error(token.id)
            else:
                debug_logger.log_info(
                    f"[VIDEO ASYNC] Skip token error count for token {token.id}: {error_msg}"
                )
        finally:
            if release_pending_on_finish and self.load_balancer:
                try:
                    await self.load_balancer.release_pending(
                        token.id,
                        for_video_generation=True,
                        credit_cost=pending_credit_cost,
                    )
                except Exception as exc:
                    debug_logger.log_warning(
                        f"[VIDEO ASYNC] Failed to release pending credit reservation "
                        f"for token {token.id}: {exc}"
                    )

    async def _start_async_video_result_log(
        self,
        *,
        token_id: int,
        task_id: str,
        model: str,
        prompt: str,
        project_id: str,
        scene_id: Optional[str],
        operations: List[Dict[str, Any]],
        request_id: Optional[str],
        watermark: bool,
    ) -> Dict[str, Any]:
        prompt_for_log = prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
        request_payload: Dict[str, Any] = {
            "task_id": task_id,
            "model": model,
            "prompt": prompt_for_log,
            "project_id": project_id,
            "scene_id": scene_id,
            "operations": operations,
            "request_id": request_id,
            "watermark": watermark,
            "async_video_task": True,
            "queue_task_id": queued_task_id(),
        }
        response_data = {
            "status": "processing",
            "status_text": "video_submitted",
            "progress": 45,
            "task_id": task_id,
            "request_id": request_id,
        }
        log_id = await self._log_request(
            token_id,
            "generate_video_async_result",
            request_payload,
            response_data,
            102,
            0,
            status_text="video_submitted",
            progress=45,
        )
        return {
            "id": log_id,
            "progress": 45,
            "async_result_log": True,
            "started_at": time.time(),
            "operation": "generate_video_async_result",
            "request_payload": request_payload,
        }

    async def _finalize_async_video_result_log(
        self,
        request_log_state: Optional[Dict[str, Any]],
        *,
        token_id: Optional[int],
        response_data: Dict[str, Any],
        status_code: int,
        status_text: str,
        progress: int,
    ) -> None:
        if not isinstance(request_log_state, dict) or not request_log_state.get("async_result_log"):
            return
        started_at = float(request_log_state.get("started_at") or time.time())
        await self._log_request(
            token_id,
            str(request_log_state.get("operation") or "generate_video_async_result"),
            dict(request_log_state.get("request_payload") or {}),
            response_data,
            status_code,
            max(0, time.time() - started_at),
            log_id=request_log_state.get("id"),
            status_text=status_text,
            progress=progress,
        )

    async def _poll_video_result(
        self,
        token,
        project_id: str,
        operations: List[Dict],
        stream: bool,
        upsample_config: Optional[Dict] = None,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
        request_log_state: Optional[Dict[str, Any]] = None,
        extend_source_media_id: Optional[str] = None,
        watermark: bool = False,
    ) -> AsyncGenerator:
        """轮询视频生成结果
        
        Args:
            upsample_config: 放大配置 {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
        """

        if response_state is None:
            response_state = self._create_response_state()

        max_attempts = config.max_poll_attempts
        poll_interval = max(0.1, float(config.poll_interval))
        progress_update_interval = max(1, int(round(20.0 / poll_interval)))
        active_stall_attempts = max(1, int(240.0 / poll_interval))
        
        # 如果需要放大，轮询次数加倍（放大可能需要 30 分钟）
        if upsample_config:
            max_attempts = max_attempts * 3  # 放大需要更长时间

        consecutive_poll_errors = 0
        last_poll_error: Optional[Exception] = None
        max_consecutive_poll_errors = 3
        waiting_for_session = False
        session_wait_deadline = time.monotonic() + max_attempts * poll_interval

        for attempt in range(max_attempts):
            if waiting_for_session and time.monotonic() >= session_wait_deadline:
                break
            await asyncio.sleep(poll_interval)

            try:
                # Synchronization may replace credentials while an accepted task
                # runs. Never switch its owner or keep using a stale access token.
                if self.db is not None:
                    latest_token = await self.db.get_token(token.id)
                    if latest_token is not None and latest_token.id == token.id:
                        latest_at = getattr(latest_token, "at", None)
                        if isinstance(latest_at, str) and latest_at:
                            token.at = latest_at
                            token.st = latest_token.st
                result = await self.flow_client.check_video_status(token.at, operations)
                checked_operations = result.get("operations", [])
                consecutive_poll_errors = 0
                last_poll_error = None
                waiting_for_session = False

                if not checked_operations:
                    continue

                operation = checked_operations[0]
                status = operation.get("status")

                # Keep progress reporting near 20 seconds when poll_interval changes.
                if attempt % progress_update_interval == 0:
                    progress = min(int((attempt / max_attempts) * 100), 95)
                    await self._update_request_log_progress(request_log_state, token_id=token.id, status_text="video_polling", progress=max(45, progress), response_extra={"upstream_status": status})
                    if stream:
                        yield self._create_stream_chunk(f"生成进度: {progress}%\n")

                # 检查状态
                if status == "MEDIA_GENERATION_STATUS_SUCCESSFUL":
                    # 成功
                    metadata = operation["operation"].get("metadata", {})
                    video_info = metadata.get("video", {})
                    video_url = video_info.get("fifeUrl")
                    # Extract short UUID from Google Storage URL (e.g., /video/UUID?)
                    # Both extend API and concat API need this short UUID format,
                    # NOT the CAUS base64 mediaGenerationId from video_info
                    import re as _re
                    _uuid_match = _re.search(r'/video/([0-9a-f-]{36})', video_url or '')
                    video_media_id = _uuid_match.group(1) if _uuid_match else video_info.get("mediaGenerationId", "")
                    aspect_ratio = video_info.get("aspectRatio", "VIDEO_ASPECT_RATIO_LANDSCAPE")
                    workflow_id = (
                        video_info.get("workflowId")
                        or operation.get("workflowId")
                        or operation.get("workflowName")
                    )

                    if not video_url and video_media_id:
                        if workflow_id:
                            try:
                                await self.flow_client.update_flow_workflow_primary_media(
                                    at=token.at,
                                    project_id=project_id,
                                    workflow_id=workflow_id,
                                    media_id=video_media_id,
                                )
                            except Exception as e:
                                debug_logger.log_warning(f"[VIDEO] workflow primaryMediaId update failed, continuing: {e}")
                        video_url = await self.flow_client.get_media_url_redirect(
                            st=token.st,
                            media_id=video_media_id,
                            project_id=project_id,
                        )

                    if not video_url:
                        error_msg = "视频生成失败: 视频URL为空"
                        await self._fail_video_task(checked_operations, error_msg)
                        self._mark_generation_failed(generation_result, error_msg)
                        await self._finalize_async_video_result_log(
                            request_log_state,
                            token_id=token.id,
                            response_data={
                                "status": "failed",
                                "error": error_msg,
                                "task_id": _operation_task_id(checked_operations),
                            },
                            status_code=502,
                            status_text="failed",
                            progress=100,
                        )
                        yield self._create_error_response(error_msg, status_code=502)
                        return

                    # ========== 视频放大处理 ==========
                    if upsample_config and video_media_id:
                        if stream:
                            resolution_name = "4K" if "4K" in upsample_config["resolution"] else "1080P"
                            yield self._create_stream_chunk(f"\n视频生成完成，开始 {resolution_name} 放大处理...（可能需要 30 分钟）\n")
                        
                        try:
                            # 提交放大任务
                            upsample_result = await self.flow_client.upsample_video(
                                at=token.at,
                                project_id=project_id,
                                video_media_id=video_media_id,
                                aspect_ratio=aspect_ratio,
                                resolution=upsample_config["resolution"],
                                model_key=upsample_config["model_key"],
                                token_id=token.id,
                                token_video_concurrency=token.video_concurrency,
                            )
                            
                            upsample_operations = upsample_result.get("operations", [])
                            if upsample_operations:
                                if stream:
                                    yield self._create_stream_chunk("放大任务已提交，继续轮询...\n")
                                
                                # 递归轮询放大结果（不再放大）
                                async for chunk in self._poll_video_result(
                                    token,
                                    project_id,
                                    upsample_operations,
                                    stream,
                                    None,
                                    generation_result,
                                    response_state,
                                    request_log_state,
                                    watermark=bool(watermark),
                                ):
                                    yield chunk
                                return
                            else:
                                if stream:
                                    yield self._create_stream_chunk("⚠️ 放大任务创建失败，返回原始视频\n")
                        except Exception as e:
                            debug_logger.log_error(f"Video upsample failed: {str(e)}")
                            if stream:
                                yield self._create_stream_chunk(f"⚠️ 放大失败: {str(e)}，返回原始视频\n")

                    # ========== Extend 视频拼接 ==========
                    if extend_source_media_id and video_media_id:
                        try:
                            if stream:
                                yield self._create_stream_chunk("\n视频续写完成，正在拼接完整视频...\n")
                            debug_logger.log_info(f"[CONCAT] 开始拼接: original={extend_source_media_id[:12]}..., extend={video_media_id[:12]}...")
                            
                            # 提交拼接任务
                            concat_result = await self.flow_client.run_concatenation(
                                at=token.at,
                                original_media_id=extend_source_media_id,
                                extend_media_id=video_media_id,
                            )
                            
                            # 获取 operation name
                            concat_op = concat_result.get("operation", {}).get("operation", {}).get("name", "")
                            if concat_op:
                                if stream:
                                    yield self._create_stream_chunk("拼接任务已提交，等待完成...\n")
                                
                                # 轮询拼接状态
                                concat_status = await self.flow_client.poll_concatenation_status(
                                    at=token.at,
                                    operation_name=concat_op,
                                    timeout=300,
                                    poll_interval=3,
                                )
                                
                                concat_url = concat_status.get("outputUri", "")
                                if concat_url:
                                    # 如果是本地路径（/tmp/xxx.mp4），构造完整 URL
                                    if concat_url.startswith("/tmp/"):
                                        server_host = config.server_host or "0.0.0.0"
                                        server_port = config.server_port or 8000
                                        # 对外使用 localhost
                                        host = "localhost" if server_host == "0.0.0.0" else server_host
                                        concat_url = f"http://{host}:{server_port}{concat_url}"
                                    video_url = concat_url  # 替换为拼接后的完整视频 URL
                                    if stream:
                                        yield self._create_stream_chunk("✅ 视频拼接完成！返回 16s 完整视频\n")
                                    debug_logger.log_info(f"[CONCAT] 拼接成功: {concat_url[:80]}...")
                                else:
                                    if stream:
                                        yield self._create_stream_chunk("⚠️ 拼接完成但无 URL，返回续写片段\n")
                            else:
                                debug_logger.log_warning("[CONCAT] 拼接任务创建失败，返回续写片段")
                                if stream:
                                    yield self._create_stream_chunk("⚠️ 拼接任务创建失败，返回续写片段\n")
                        except Exception as e:
                            import traceback
                            debug_logger.log_error(f"[CONCAT] 拼接失败: {str(e)}")
                            debug_logger.log_error(f"[CONCAT] traceback: {traceback.format_exc()}")
                            if stream:
                                yield self._create_stream_chunk(f"⚠️ 拼接失败: {str(e)}，返回续写片段\n")
                            # 拼接失败不影响返回，继续使用 extend 片段的 URL

                    # 缓存视频 (如果启用)
                    await self._update_request_log_progress(
                        request_log_state, token_id=token.id,
                        status_text="video_postprocessing", progress=90,
                        response_extra={"upstream_status": status},
                    )
                    original_video_url = video_url
                    download_args = {}
                    if (operation.get("transport") == "angular" and requires_flow_video_download(video_url)):
                        await self._update_request_log_progress(
                            request_log_state, token_id=token.id, status_text="caching_video", progress=92,
                        )
                        try:
                            downloaded = await self.flow_client.download_flow_video(
                                token.id, project_id, video_url, self.file_cache.cache_dir, media_id=video_media_id,
                            )
                            download_args["input_filename"] = downloaded["filename"]
                            response_state["video_download"] = {
                                key: downloaded[key] for key in ("bytes", "width", "height", "duration",
                                    "route", "attempts", "resumed_bytes", "duration_ms") if key in downloaded
                            }
                            await self._update_request_log_progress(
                                request_log_state, token_id=token.id, status_text="video_postprocessing", progress=94,
                                response_extra={"video_download": response_state["video_download"]},
                            )
                        except Exception as exc:
                            if isinstance(exc, AngularProtocolError):
                                response_state["video_download"] = exc.diagnostics
                            raise ResultStorageError("video_authenticated_download_failed") from None
                    local_url = await self.watermark_processor.apply_policy(
                        url=video_url,
                        watermark=bool(watermark),
                        file_cache=self.file_cache,
                        public_base_url=self._get_base_url(response_state),
                        **download_args,
                    )
                    if config.cache_enabled and local_url == original_video_url and not self._result_has_proxy_mapping(local_url):
                        await self._update_request_log_progress(request_log_state, token_id=token.id, status_text="caching_video", progress=92)
                        try:
                            if stream:
                                yield self._create_stream_chunk("正在缓存视频文件...\n")
                            cached_filename = await self.file_cache.download_and_cache(video_url, "video")
                            local_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                            if stream:
                                yield self._create_stream_chunk("✅ 视频缓存成功,准备返回缓存地址...\n")
                        except Exception as e:
                            debug_logger.log_error(f"Failed to cache video: {str(e)}")
                            # 缓存失败不影响结果返回,使用原始URL
                            local_url = video_url
                            if stream:
                                cache_error = self._normalize_error_message(e, max_length=120)
                                yield self._create_stream_chunk(f"⚠️ 缓存失败: {cache_error}\n正在返回源链接...\n")
                    else:
                        if stream:
                            yield self._create_stream_chunk("缓存已关闭,正在返回源链接...\n")

                    local_url = await self._deliver_result(local_url, "video", response_state)
                    # 更新数据库
                    task_id = operation["operation"]["name"]
                    await self._complete_video_task(
                        task_id=task_id,
                        token_id=token.id,
                        result_urls=[local_url],
                    )

                    # 存储URL用于日志记录
                    response_state["url"] = local_url
                    response_state["generated_assets"] = {
                        "type": "video",
                        "final_video_url": local_url,
                        "mediaGenerationId": video_media_id,
                    }
                    await self._finalize_async_video_result_log(
                        request_log_state,
                        token_id=token.id,
                        response_data={
                            "status": "success",
                            "task_id": task_id,
                            "url": local_url,
                            "generated_assets": response_state["generated_assets"],
                        },
                        status_code=200,
                        status_text="completed",
                        progress=100,
                    )

                    # 返回结果
                    self._mark_generation_succeeded(generation_result)

                    if stream:
                        yield self._create_stream_chunk(
                            f"<video src='{local_url}' data-media-id='{video_media_id}' controls style='max-width:100%'></video>",
                            finish_reason="stop"
                        )

                    else:
                        yield self._create_completion_response(
                            local_url,  # 直接传URL,让方法内部格式化
                            media_type="video"
                        )
                    return

                elif status in {"MEDIA_GENERATION_STATUS_FAILED", "MEDIA_GENERATION_STATUS_CANCELLED"}:
                    # 生成失败 - 提取错误信息
                    error_info = operation.get("operation", {}).get("error", {})
                    error_code = error_info.get("code", "unknown")
                    error_message = error_info.get("message", "未知错误")
                    angular_wire_status = error_info.get("wire_status") if operation.get("transport") == "angular" else None
                    if type(angular_wire_status) is int and angular_wire_status in {4, 5, 7}:
                        debug_logger.log_runtime_event("native_media_terminal_failed", token_id=token.id,
                            protocol="angular", stage="video_poll", reason="media_terminal_failed",
                            wire_status=angular_wire_status, code_source=error_info.get("code_source"),
                            wire_shape=error_info.get("wire_shape"), grpc_code=error_info.get("grpc_code"),
                            public_error=error_info.get("public_error"))
                    friendly_error, response_status_code = _video_generation_failure_response(error_message)
                    failure_reason = media_generation_failure_reason(error_message)
                    
                    # Preserve the upstream reason in the internal task row. Public
                    # task payloads sanitize it through _public_video_task_error_message.
                    await self._fail_video_task(
                        checked_operations,
                        (f"{error_message} (wire_status: {angular_wire_status})" if angular_wire_status is not None
                         else f"{error_message} (code: {error_code})"),
                    )
                    
                    # Task-level policy/traffic results are client/upstream control
                    # outcomes and must not be wrapped as an internal 5xx failure.
                    self._mark_generation_failed(
                        generation_result,
                        friendly_error,
                        status_code=response_status_code,
                    )
                    failure_response = {
                        "status": "failed",
                        "error": friendly_error,
                        "task_id": _operation_task_id(checked_operations),
                        "upstream_error": error_message,
                        "upstream_code": error_code,
                    }
                    if failure_reason:
                        failure_response["failure_reason"] = failure_reason
                    if angular_wire_status is not None:
                        failure_response.pop("upstream_code", None)
                        failure_response.update(wire_status=angular_wire_status,
                                                normalized_error_code=error_code,
                                                code_source=error_info.get("code_source", "local_normalization"))
                        if error_info.get("code_source") == "google_rpc_status":
                            failure_response.pop("normalized_error_code", None)
                            failure_response.update(upstream_code=error_code,
                                                    public_error=error_info.get("public_error"))
                    await self._finalize_async_video_result_log(
                        request_log_state,
                        token_id=token.id,
                        response_data=failure_response,
                        status_code=response_status_code,
                        status_text="failed",
                        progress=100,
                    )
                    if stream:
                        yield self._create_stream_chunk(f"❌ {friendly_error}\n")
                    yield self._create_error_response(friendly_error, status_code=response_status_code)
                    return

                elif status.startswith("MEDIA_GENERATION_STATUS_ERROR"):
                    # ??????
                    error_msg = f"视频生成失败: {status}"
                    await self._fail_video_task(checked_operations, error_msg)
                    self._mark_generation_failed(generation_result, error_msg)
                    await self._finalize_async_video_result_log(
                        request_log_state,
                        token_id=token.id,
                        response_data={
                            "status": "failed",
                            "error": error_msg,
                            "task_id": _operation_task_id(checked_operations),
                        },
                        status_code=502,
                        status_text="failed",
                        progress=100,
                    )
                    yield self._create_error_response(error_msg, status_code=502)
                    return
                    
                elif (
                    status == "MEDIA_GENERATION_STATUS_ACTIVE"
                    and attempt >= active_stall_attempts
                ):
                    # Treat ACTIVE for roughly four minutes as stalled, independent
                    # of the configured polling interval.
                    error_msg = "视频生成超时 (上游卡顿超过4分钟，已自动取消)"
                    await self._fail_video_task(checked_operations, error_msg)
                    self._mark_generation_failed(generation_result, error_msg)
                    await self._finalize_async_video_result_log(
                        request_log_state,
                        token_id=token.id,
                        response_data={
                            "status": "failed",
                            "error": error_msg,
                            "task_id": _operation_task_id(checked_operations),
                        },
                        status_code=504,
                        status_text="failed",
                        progress=100,
                    )
                    if stream:
                        yield self._create_stream_chunk(f"❌ {error_msg}\n")
                    yield self._create_error_response(error_msg, status_code=504)
                    return

            except Exception as e:
                last_poll_error = e
                if isinstance(e, ResultStorageError):
                    # Delivery retries happen in storage; never poll/regenerate or blame the account.
                    debug_logger.log_runtime_event("video_result_delivery_failed", token_id=token.id,
                                                   stage="result_delivery", reason=e.reason)
                    await self._fail_video_task(operations, str(e))
                    self._mark_generation_failed(generation_result, str(e), status_code=502)
                    if isinstance(generation_result, dict):
                        generation_result["account_error_exempt"] = True
                    await self._finalize_async_video_result_log(request_log_state, token_id=token.id,
                        response_data={"status": "failed", "error": str(e), "delivery_error": e.reason,
                                       "video_download": response_state.get("video_download", {})},
                        status_code=502, status_text="result_transfer_failed", progress=100)
                    yield self._create_error_response(str(e), status_code=502, error_code="result_transfer_failed")
                    return
                if is_native_session_error(e) or is_upstream_authentication_error(e):
                    # Allow same-account re-sync during the normal polling window;
                    # authentication is not a verdict on this accepted operation.
                    if not waiting_for_session:
                        debug_logger.log_runtime_event("video_poll_waiting_session", token_id=token.id,
                            stage="video_polling", reason="authentication_unavailable")
                    waiting_for_session = True
                    await self._update_request_log_progress(request_log_state, token_id=token.id,
                        status_text="video_poll_waiting_session", progress=45,
                        response_extra={"task_id": _operation_task_id(operations)})
                    await asyncio.sleep(max(0.0, 10.0 - poll_interval))
                    continue
                consecutive_poll_errors += 1
                debug_logger.log_error(f"Poll error: {str(e)}")
                if consecutive_poll_errors >= max_consecutive_poll_errors:
                    error_msg = f"视频状态查询失败: {self._normalize_error_message(e)}"
                    await self._fail_video_task(operations, error_msg)
                    self._mark_generation_failed(generation_result, error_msg)
                    if isinstance(generation_result, dict) and isinstance(e, AngularProtocolError):
                        generation_result["account_error_exempt"] = True
                    await self._finalize_async_video_result_log(
                        request_log_state,
                        token_id=token.id,
                        response_data={
                            "status": "failed",
                            "error": error_msg,
                            "task_id": _operation_task_id(operations),
                        },
                        status_code=502,
                        status_text="failed",
                        progress=100,
                    )
                    if stream:
                        yield self._create_stream_chunk(f"❌ {error_msg}\n")
                    yield self._create_error_response(error_msg, status_code=502)
                    return
                continue

        # 超时
        poll_status_code = 504
        if waiting_for_session and last_poll_error is not None:
            # Persisted operation IDs remain available for operator recovery.
            error_msg = str(NativeSessionError("video_status_authentication_unavailable", stage="video_polling"))
            poll_status_code = 503
        elif last_poll_error is not None:
            error_msg = f"视频状态查询持续失败: {self._normalize_error_message(last_poll_error)}"
        else:
            error_msg = f"视频生成超时 (已轮询 {max_attempts} 次)"
        await self._fail_video_task(operations, error_msg)
        self._mark_generation_failed(generation_result, error_msg, status_code=poll_status_code)
        if isinstance(generation_result, dict) and isinstance(last_poll_error, AngularProtocolError):
            generation_result["account_error_exempt"] = True
        await self._finalize_async_video_result_log(
            request_log_state,
            token_id=token.id,
            response_data={
                "status": "failed",
                "error": error_msg,
                "task_id": _operation_task_id(operations),
            },
            status_code=poll_status_code,
            status_text="failed",
            progress=100,
        )
        yield self._create_error_response(error_msg, status_code=poll_status_code)

    # ========== 响应格式化 ==========

    def _create_stream_chunk(self, content: str, role: str = None, finish_reason: str = None) -> str:
        """创建流式响应chunk"""
        import json
        import time

        if any(
            marker in str(content).lower()
            for marker in ("❌", "失败", "错误", "上游", "flow api", "/flow/")
        ):
            content = sanitize_public_error_message(content)

        chunk = {
            "id": f"chatcmpl-{int(time.time())}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "flow2api",
            "choices": [{
                "index": 0,
                "delta": {},
                "finish_reason": finish_reason
            }]
        }

        if role:
            chunk["choices"][0]["delta"]["role"] = role

        if finish_reason:
            chunk["choices"][0]["delta"]["content"] = content
        else:
            chunk["choices"][0]["delta"]["reasoning_content"] = content

        return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

    def _create_completion_response(self, content: str, media_type: str = "image", is_availability_check: bool = False) -> str:
        """创建非流式响应

        Args:
            content: 媒体URL或纯文本消息
            media_type: 媒体类型 ("image" 或 "video")
            is_availability_check: 是否为可用性检查响应 (纯文本消息)

        Returns:
            JSON格式的响应
        """
        import json
        import time

        # 可用性检查: 返回纯文本消息
        if is_availability_check:
            formatted_content = content
        else:
            # 媒体生成: 根据媒体类型格式化内容为Markdown
            if media_type == "video":
                formatted_content = f"```html\n<video src='{content}' controls></video>\n```"
            else:  # image
                formatted_content = f"![Generated Image]({content})"

        response = {
            "id": f"chatcmpl-{int(time.time())}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "flow2api",
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": formatted_content
                },
                "finish_reason": "stop"
            }]
        }

        return json.dumps(response, ensure_ascii=False)

    def _create_video_task_response(
        self,
        *,
        task_id: str,
        model: Optional[str] = None,
        status: str,
        progress: Optional[int] = None,
        video_url: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> str:
        response: Dict[str, Any] = {
            "id": task_id,
            "object": "video",
            "status": status,
            "created_at": int(time.time()),
        }
        if model:
            response["model"] = model
        if progress is not None:
            response["progress"] = progress
        if video_url:
            response["video_url"] = video_url
        if status == "completed":
            response["completed_at"] = int(time.time())
        if error_message:
            response["error"] = {
                "code": "FAILED",
                "message": sanitize_public_error_message(error_message),
            }
        return json.dumps(response, ensure_ascii=False)

    async def get_video_task_payload(self, task_id: str) -> Optional[Dict[str, Any]]:
        task = await self.db.get_task(task_id)
        if task is None:
            return None
        if task.status == "processing" and task.operations:
            upstream_task_id = _operation_task_id(task.operations)
            if upstream_task_id and upstream_task_id != task.task_id:
                upstream_task = await self.db.get_task(upstream_task_id)
                if upstream_task is not None:
                    payload = self._task_to_video_payload(upstream_task)
                    payload["id"] = task.task_id
                    return payload
        return self._task_to_video_payload(task)

    def _task_to_video_payload(self, task: Task) -> Dict[str, Any]:
        progress = task.progress
        if task.status in {"completed", "failed"}:
            progress = 100
        payload: Dict[str, Any] = {
            "id": task.task_id,
            "object": "video",
            "status": task.status,
            "progress": progress,
            "model": task.model,
        }
        if task.created_at is not None:
            try:
                payload["created_at"] = int(task.created_at.timestamp())
            except Exception:
                pass
        if task.completed_at is not None:
            try:
                payload["completed_at"] = int(task.completed_at.timestamp())
            except Exception:
                try:
                    payload["completed_at"] = int(float(task.completed_at))
                except Exception:
                    pass
        if task.result_urls:
            payload["video_url"] = task.result_urls[0]
        if task.status == "completed" and task.operations:
            receipt = task.operations[0].get("billing_usage")
            if isinstance(receipt, dict):
                payload["billing_usage"] = dict(receipt)
                payload["seconds"] = str(task.operations[0].get("output_seconds"))
        if task.error_message:
            payload["error"] = {
                "code": "FAILED",
                "message": self._public_video_task_error_message(task.error_message),
            }
        return payload

    def _public_video_task_error_message(self, error_message: Any) -> str:
        message = self._normalize_error_message(error_message)
        if media_generation_failure_reason(message):
            message = _video_generation_failure_response(message)[0]
        return sanitize_public_error_message(message)

    def _create_error_response(
        self, error_message: str, status_code: int = 500,
        error_code: str = "generation_failed",
    ) -> str:
        """创建错误响应"""
        import json

        error_message = sanitize_public_error_message(error_message)
        error = {
            "error": {
                "message": error_message,
                "type": "server_error" if status_code >= 500 else "invalid_request_error",
                "code": error_code,
                "status_code": status_code,
            }
        }

        return json.dumps(error, ensure_ascii=False)

    def _get_base_url(self, response_state: Optional[Dict[str, Any]] = None) -> str:
        """获取基础URL用于缓存文件访问"""
        # 已配置缓存访问域名时，始终优先使用它，避免被请求 Host/IP 覆盖。
        if config.cache_base_url:
            return config.cache_base_url.rstrip("/")

        request_base_url = ""
        if isinstance(response_state, dict):
            request_base_url = (response_state.get("base_url") or "").strip().rstrip("/")
        if request_base_url:
            return request_base_url

        # 回退到服务地址，避免把监听地址 0.0.0.0 / :: 直接返回给客户端
        server_host = (config.server_host or "").strip()
        if server_host in {"", "0.0.0.0", "::", "[::]"}:
            server_host = "127.0.0.1"

        return f"http://{server_host}:{config.server_port}"

    async def _update_request_log_progress(
        self,
        request_log_state: Optional[Dict[str, Any]],
        *,
        token_id: Optional[int] = None,
        status_text: str,
        progress: int,
        response_extra: Optional[Dict[str, Any]] = None,
    ):
        """?????????????"""
        if not isinstance(request_log_state, dict):
            return
        log_id = request_log_state.get("id")
        if not log_id:
            return

        requested_progress = max(0, min(100, int(progress)))
        current_progress = max(
            0,
            min(100, int(request_log_state.get("progress") or 0)),
        )
        # Account retries restart the internal pipeline, but one public request-log
        # row must never move backwards (for example, 28% -> 8%).
        safe_progress = max(current_progress, requested_progress)
        now = time.time()
        last_status_text = str(request_log_state.get("last_status_text") or "").strip()
        last_progress = int(request_log_state.get("last_progress") or 0)
        last_updated_at = float(request_log_state.get("last_progress_update_at") or 0)

        request_log_state["progress"] = safe_progress
        request_log_state["last_status_text"] = status_text
        request_log_state["last_progress"] = safe_progress
        payload = {
            "status": "processing",
            "status_text": status_text,
            "progress": safe_progress,
        }
        if isinstance(response_extra, dict):
            payload.update(response_extra)

        should_write = (
            safe_progress in (0, 100)
            or status_text != last_status_text
            or safe_progress >= last_progress + 5
            or (now - last_updated_at) >= 1.0
        )
        if not should_write:
            return

        request_log_state["last_progress_update_at"] = now

        try:
            await self.db.update_request_log(
                log_id,
                token_id=token_id,
                response_body=json.dumps(payload, ensure_ascii=False),
                status_code=102,
                duration=0,
                status_text=status_text,
                progress=safe_progress,
            )
        except Exception as e:
            debug_logger.log_error(f"Failed to update request log progress: {e}")

    async def _log_request(
        self,
        token_id: Optional[int],
        operation: str,
        request_data: Dict[str, Any],
        response_data: Dict[str, Any],
        status_code: int,
        duration: float,
        log_id: Optional[int] = None,
        status_text: Optional[str] = None,
        progress: Optional[int] = None,
    ):
        """???????????? log_id ????????"""
        try:
            effective_status_text = status_text or (
                "completed" if status_code == 200 else "failed" if status_code >= 400 else "processing"
            )
            effective_progress = progress
            if effective_progress is None:
                effective_progress = 100 if status_code == 200 else 0 if status_code >= 400 else 0
            effective_progress = max(0, min(100, int(effective_progress)))

            queue_id = queued_task_id() or request_data.get("queue_task_id")
            if queue_id:
                request_data = {**request_data, "queue_task_id": queue_id}
                if status_code in {429, 503} and operation != "generate_video_async_result":
                    effective_status_text = "retrying"
                    effective_progress = 0
            request_body = json.dumps(request_data, ensure_ascii=False)
            response_body = json.dumps(response_data, ensure_ascii=False)

            if log_id:
                await self.db.update_request_log(
                    log_id,
                    token_id=token_id,
                    operation=operation,
                    request_body=request_body,
                    response_body=response_body,
                    status_code=status_code,
                    duration=duration,
                    status_text=effective_status_text,
                    progress=effective_progress,
                )
                return log_id

            log = RequestLog(
                token_id=token_id,
                operation=operation,
                request_body=request_body,
                response_body=response_body,
                status_code=status_code,
                duration=duration,
                status_text=effective_status_text,
                progress=effective_progress,
            )
            return await self.db.add_request_log(log)
        except Exception as e:
            debug_logger.log_error(f"Failed to log request: {e}")
            return None
