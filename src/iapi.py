"""Explicit opt-in for aggregate resolution routing. Authentication stays on the route."""
import json
import re

from starlette.requests import Request
from starlette.responses import JSONResponse

MODEL_TIERS = {
    "omni-flash-1.2": {
        "720p": "omni-flash-1.2"
    }
}
PATHS = {
    "/v1/videos", "/api/videos/generate",
    "/v1/responses", "/v1/images/edits", "/v1/images/generations",
}


def resolve_iapi(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
        raise ValueError
    name = payload["model"]
    choices = MODEL_TIERS.get(name)
    if not choices or any(k in payload for k in ("upstream", "account_id", "channel", "parameters", "metadata", "tools")):
        raise ValueError
    tier = str(payload.get("resolution", next(iter(choices)))).lower()
    if name == "minimax-h3" and tier == "1440p":
        tier = "2k"
    if tier not in choices:
        raise ValueError
    if name == "mj-v8.2":
        payload.setdefault("n", 4)
        if type(payload["n"]) is not int or payload["n"] != 4:
            raise ValueError
    return {**payload, "model": choices[tier], "resolution": tier}


LANGUAGES = ("en", "zh", "zh-tw", "fr", "ja", "ru", "vi")
MESSAGES = {
    "failed": [
        "Generation failed. Please try again.",
        "生成失败，请重试。",
        "生成失敗，請重試。",
        "Échec de la génération. Réessayez.",
        "生成できませんでした。再試行してください。",
        "Ошибка генерации. Повторите попытку.",
        "Tạo thất bại. Hãy thử lại."
    ],
    "busy": [
        "Service temporarily unavailable. Try again later.",
        "服务暂不可用，请稍后重试。",
        "服務暫時無法使用，請稍後重試。",
        "Service temporairement indisponible.",
        "一時的に利用できません。",
        "Сервис временно недоступен.",
        "Dịch vụ tạm thời không khả dụng."
    ],
    "policy": [
        "Content blocked. Revise the prompt or reference media.",
        "内容未通过审核，请修改提示词或素材。",
        "內容未通過審核，請修改提示詞或素材。",
        "Contenu bloqué. Modifiez le texte ou les médias.",
        "内容が制限されています。指示文か素材を変更してください。",
        "Контент отклонён. Измените запрос или материалы.",
        "Nội dung bị chặn. Hãy đổi mô tả hoặc tư liệu."
    ],
    "person": [
        "Choose a reference image without real people.",
        "请更换不含真人的参考图片。",
        "請更換不含真人的參考圖片。",
        "Utilisez une image sans personne réelle.",
        "実在の人物を含まない画像に変更してください。",
        "Выберите изображение без реальных людей.",
        "Chọn ảnh không có người thật."
    ],
    "duration": [
        "Unsupported duration.",
        "时长不符合要求。",
        "時長不符合要求。",
        "Durée non prise en charge.",
        "長さが無効です。",
        "Недопустимая длительность.",
        "Thời lượng không hợp lệ."
    ],
    "limit": [
        "Too many reference files.",
        "参考素材数量超限。",
        "參考素材數量超限。",
        "Trop de fichiers de référence.",
        "参照ファイルが多すぎます。",
        "Слишком много файлов.",
        "Quá nhiều tệp tham chiếu."
    ],
    "media": [
        "Check the file format, dimensions and duration.",
        "请检查素材格式、尺寸和时长。",
        "請檢查素材格式、尺寸和時長。",
        "Vérifiez le format, les dimensions et la durée.",
        "素材の形式、寸法、長さを確認してください。",
        "Проверьте формат, размеры и длительность.",
        "Kiểm tra định dạng, kích thước và thời lượng."
    ],
    "link": [
        "Provide an accessible media URL.",
        "请提供可访问的素材链接。",
        "請提供可存取的素材連結。",
        "Fournissez une URL accessible.",
        "アクセス可能な素材の URL を指定してください。",
        "Укажите доступный URL файла.",
        "Cung cấp URL tư liệu có thể truy cập."
    ],
    "unknown": [
        "Submission unconfirmed. Check the task before retrying.",
        "提交结果未确认，请先核对任务，勿重复提交。",
        "提交結果未確認，請先核對任務，勿重複提交。",
        "Envoi non confirmé. Vérifiez la tâche avant de réessayer.",
        "送信未確認です。再送前にタスクを確認してください。",
        "Отправка не подтверждена. Сначала проверьте задачу.",
        "Chưa xác nhận. Kiểm tra tác vụ trước khi gửi lại."
    ],
    "invalid": [
        "Check the request parameters and reference media.",
        "请检查请求参数和参考素材。",
        "請檢查請求參數和參考素材。",
        "Vérifiez les paramètres et les médias.",
        "パラメータと素材を確認してください。",
        "Проверьте параметры и материалы.",
        "Kiểm tra tham số và tư liệu."
    ],
    "resolution": [
        "Unsupported or conflicting resolution.",
        "分辨率不支持或存在冲突。",
        "解析度不支援或有衝突。",
        "Résolution non prise en charge ou incohérente.",
        "解像度が無効または矛盾しています。",
        "Разрешение не поддерживается или противоречиво.",
        "Độ phân giải không hỗ trợ hoặc xung đột."
    ],
    "prompt": [
        "Shorten the prompt.",
        "请缩短提示词。",
        "請縮短提示詞。",
        "Raccourcissez le texte.",
        "指示文を短くしてください。",
        "Сократите запрос.",
        "Hãy rút ngắn mô tả."
    ]
}

# Public error bodies can bypass the task driver on non-2xx submissions.
# Only translate opted-in JSON errors. Preserve codes and authentication headers.
ERROR_KINDS = (
    ("未确认", "unknown"), ("维护|排队|队列", "busy"), ("真人", "person"),
    ("违规|敏感|审核", "policy"), ("下载|外链|链接", "link"), ("时长不支持", "duration"),
    ("超限", "limit"), ("格式|尺寸", "media"), ("提示词过长", "prompt"),
    ("参数", "invalid"), ("分辨率", "resolution"),
)


def preferred_language(headers):
    best, weight = "en", 0
    for item in headers.get("accept-language", "").lower().split(","):
        match = re.fullmatch(r"([a-z-]+)(?:\s*;\s*q=(0(?:\.\d+)?|1(?:\.0+)?|\.\d+))?", item.strip())
        if not match:
            continue
        locale = match.group(1)
        tag = "zh-tw" if re.match(r"zh-(tw|hant|mo|hk)", locale) else locale.split("-")[0]
        priority = float(match.group(2) or 1)
        if priority > weight and tag in LANGUAGES:
            best, weight = tag, priority
    return LANGUAGES.index(best)


def localized_errors(send, language):
    start = None
    content = bytearray()

    async def forward(message):
        nonlocal start
        if message["type"] == "http.response.start":
            headers = dict(message.get("headers", ()))
            if (message["status"] >= 400 and "application/json" in headers.get(b"content-type", b"").decode("latin1")
                    and b"content-encoding" not in headers):
                start = message
                return
        if start is None or message["type"] != "http.response.body":
            return await send(message)
        chunk = message.get("body", b"")
        if len(content) + len(chunk) > 65536:
            await send(start)
            start = None
            return await send({**message, "body": bytes(content) + chunk})
        content.extend(chunk)
        if message.get("more_body"):
            return
        try:
            data = json.loads(content)
        except (ValueError, RecursionError):
            data = None
        changed = False
        if isinstance(data, dict):
            for part in (data, data.get("error"), data.get("detail")):
                if not isinstance(part, dict):
                    continue
                for key in ("detail", "error", "message", "fail_reason", "err_msg"):
                    text = part.get(key)
                    if not isinstance(text, str) or not re.search("[一-鿿]", text):
                        continue
                    kind = next((k for pattern, k in ERROR_KINDS if re.search(pattern, text)), "failed")
                    part[key] = MESSAGES[kind][language]
                    changed = True
        if changed:
            content[:] = json.dumps(data, ensure_ascii=False).encode()
            headers = [(k, v) for k, v in start.get("headers", ()) if k not in (b"content-length", b"etag")]
            headers.append((b"content-length", str(len(content)).encode()))
            start = {**start, "headers": headers}
        await send(start)
        await send({**message, "body": bytes(content)})

    return forward


class IAPIResolution:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] != "POST"
                or (b"x-iapi-mode", b"aggregate-v1") not in scope["headers"]):
            return await self.app(scope, receive, send)
        req = Request(scope, receive)
        language = preferred_language(req.headers)
        if scope["path"] not in PATHS:
            if scope["path"] in ("/suno/submit/music", "/suno/fetch"):
                send = localized_errors(send, language)
            return await self.app(scope, receive, send)
        try:
            if req.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                raise ValueError
            raw = bytearray()
            async for chunk in req.stream():
                if len(raw) + len(chunk) > 32 * 1024 * 1024:
                    raise ValueError
                raw.extend(chunk)
            data = resolve_iapi(json.loads(raw))
            body = json.dumps(data, allow_nan=False).encode()
        except (ValueError, RecursionError):
            return await JSONResponse({"error": {"code": "invalid_spec",
                                       "message": MESSAGES["resolution"][language]}}, 422)(scope, receive, send)
        headers = [(k, v) for k, v in scope["headers"] if k not in (b"content-length", b"transfer-encoding")]
        headers.append((b"content-length", str(len(body)).encode()))
        pending = True

        async def replay():
            nonlocal pending
            if not pending:
                return await receive()
            pending = False
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app({**scope, "headers": headers}, replay, localized_errors(send, language))
