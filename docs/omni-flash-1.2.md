# Omni 1.2 Flash

Public model: `omni-flash-1.2`. Requires `native_cdp` and a current Flow session.
Supports `POST /v1/videos` and `POST /api/v3/contents/generations/tasks`.

```json
{"model":"omni-flash-1.2","prompt":"A blue sphere rolls across a white table.","duration":4,"ratio":"16:9"}
```

Mode selection:

- No media: text generation.
- `input_reference` / `first_frame_url`, optionally `last_frame_url`: first/last frames.
- Ark `content` image roles `first_frame` / `last_frame`: first/last frames.
- `images`, `reference_images`, or `content` with `reference_image`: reference generation.
- One `video_url` / `videos` / content video reference: source-timed generation, optionally with images.
- Explicit `mode` may be `t2v`, `i2v`, or `r2v`; incompatible combinations are rejected before submission.

Output is 720p, 16:9 or 9:16, 4–15 integer seconds. First/last frames support
4–10 seconds in the observed catalog. Image-only reference generation accepts
10 images; source-video generation accepts one video and at most 5 images.
11–15 seconds require a paid account. No automatic substitution of retired
Abra models is performed.

The browser's reference-video option uses `macaron_cookie_edit` for paid
accounts (`macaron_cookie_edit_entry` for free accounts), and uses only one
source video. Output duration follows the source; the service does not trim it.
`ffprobe` checks actual media duration and frame rate. Upstream media metadata
is checked again after upload, bound to the selected account/project/media.
An integer duration may differ by at most 0.15s for a container tail.

Completed task responses include server-produced billing facts:

```json
{"seconds":"5","billing_usage":{"version":1,"input_video_seconds":5.1,"input_video_seconds_source":"upstream"}}
```

Caller estimates are not used as final usage. The external tariff is configured
in new-api: `(requested output seconds + verified input video seconds) × 0.1 CNY`.
For a 5s request with the observed 5.1s source, this is 1.01 CNY. Pure text/image
generation has no input-video charge.

## Sanitized browser evidence, 2026-12-09

| Mode | RPC | Upstream key | Result |
| --- | --- | --- | --- |
| Text, 15s | YhhmEf / history query | macaron_cookie_t2v_15s | Completed in queried history |
| Image reference, 6s | MZZa6b | macaron_cookie_r2v_6s | Completed |
| Video + image, nominal 5s | jIps6 | macaron_cookie_edit | Completed; source 5.1s, 153 frames at 30fps |
| First/last frames, 4s | nprQif | macaron_cookie_i2v_fl_4s | Completed |
| First frame, 4s | eb1hJf | macaron_cookie_i2v_4s | Completed |

No account credentials, original prompts, source assets or signed media URLs
are included in this evidence. Browser success is separate from API deployment
acceptance, which must be verified after deployment.
