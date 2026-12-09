# 结果处理与存储

管理页「系统配置 → 结果处理与存储」支持以下组合，保存后立即生效。升级默认关闭统一转存，保留原普通 S3 配置与水印参数。

| 配置 | 对外行为 |
| --- | --- |
| 开启「所有结果强制转存」+ S3 Center | 生成、视频处理完成后，直传对象存储并返回 S3 Center 签发的临时 GET 链接 |
| 开启「所有结果强制转存」+ 普通 S3 | 使用原 Endpoint、Bucket、Access Key、Secret Key 和公开域名上传并返回新链接 |
| 关闭统一转存 + 链接映射 | 将最终结果链接按域名 / 路径前缀替换，保留签名参数；命中上游映射时跳过可选本地缓存 |
| 关闭统一转存 + 空映射 `{}` | 保持原缓存和 Flow 链接代理行为 |

视频水印参数仍按原实现解释：`watermark=false` 的适用视频先经 `gwt-video` 处理，处理产物强制上传到所选存储；`watermark=true` 保留原视频。关闭统一转存不会取消处理产物的上传要求。已转存对象的链接不再经过映射，以免破坏签名。

覆盖聊天同步 / 流式结果、Gemini 生成结果、Responses 异步图片、OpenAI 视频和火山视频异步任务。开启统一转存后，Gemini 图片使用 `fileData.fileUri`，不再重新下载并编码为 `inlineData`；既有 `/tmp/<结果文件>` 下载入口转为 307 跳转。浏览器 profile 等路径仍不可访问，没有新增通用文件上传接口。

## S3 Center 配置

需要应用独立 Token、控制 API 地址、逻辑 Bucket（默认 `assets`）及该 Token 已授权的对象前缀。Token 需要上传及对象读取权限，仅存于服务端；管理 API 不回显 Token，编辑时留空保留已有值。不要把控制 API 当作普通 S3 Endpoint。

管理接口仍为 `GET /api/watermark/config`、`POST /api/watermark/config`，需管理令牌。新增字段：

```json
{
  "result_transfer_enabled": true,
  "s3_backend": "s3_center",
  "s3_center_api_base": "https://s3-api.example.com",
  "s3_center_token": "<应用独立 Token>",
  "s3_center_bucket": "assets",
  "s3_center_prefix": "flow2api/results/",
  "result_url_rewrite_map": "{}"
}
```

对应环境变量为 `FLOW2API_RESULT_TRANSFER_ENABLED`、`FLOW2API_S3_BACKEND`、`FLOW2API_S3_CENTER_API_BASE`、`FLOW2API_S3_CENTER_TOKEN`、`FLOW2API_S3_CENTER_BUCKET`、`FLOW2API_S3_CENTER_PREFIX`、`FLOW2API_RESULT_URL_REWRITE_MAP`；环境变量优先于管理页值。普通 S3 保留原 `FLOW2API_S3_*` 配置。

对象不超过 256 MiB 时单 PUT；更大时按 16 MiB 分片，最多 10000 片。控制请求及数据上传做最多 3 次有界重试；每个文件持久保存幂等键，逐次重试复用；PUT 流式读取，最多同时执行 4 个文件上传。分片按编号完成，保留原 ETag 和所有签名 Header。

数据库中的 `result_storage_objects`、`result_storage_aliases` 保存 Bucket、Key、对象大小、提交状态和链接到期时间。异步查询在链接剩余不足 30 秒时重新签发；旧链接仍可定位同一对象，进程重启和切换回普通 S3 后也能刷新已有 Center 对象。需要保留这些对象所用 Center 配置和授权。签名有效期遵循服务端配置；对象生命周期删除后无法靠刷新签名恢复。

开启统一转存后，历史成功任务中尚未转存的结果会在首次查询时转存，后续并发查询复用同一对象。源链接已失效且本地无可用缓存时返回交付错误，不回退旧链接，也不重新生成。

转存失败不重新生成、不扣账号错误次数，也不会返回未转存的源链接充当成功。提交完成后的签名失败不会取消对象；完成请求超时会保留会话，后续存储重试先核对服务端提交状态。失败任务需管理员处理；正常查询刷新暂时失败返回 503，不修改已完成任务状态。不要删除数据库来清理临时缓存。

## 链接映射

管理页直接填写 JSON 对象（API 字段是 JSON 字符串），例如：

```json
{
  "https://flow-content.google": "https://your-flow-proxy.example.com",
  "https://origin.example.com/video": "https://cdn.example.com/results"
}
```

按完整协议、域名及端口匹配，较长路径优先，只替换一次；`/video` 不匹配 `/videos`，`origin.example.com` 不匹配 `origin.example.com.evil`。源与目标不能包含凭据、查询参数或片段。实际结果原有的查询参数和片段保持原样。代理必须能够处理原地址的签名和路径，映射本身不验证目标代理可用性。

原生图片命中源链接映射时跳过可选缓存。旧模型放大产生的 2K/4K 文件只能映射其缓存访问域名，不能改回放大前的原图。统一转存优先于映射；处理后强制上传的视频也始终返回存储链接。
