# Flow 图片模型协议核对（2026-12-09）

本次复用用户在已登录 Flow Chrome 中手工提交的 5 笔任务，没有自动追加付费生成。监听只保留脱敏结构、枚举、数量和结果尺寸，不保留提示词、参考图、Cookie、验证码或签名下载地址。

## 模型与分辨率

| 对外模型名 | 网页名称 / 协议模型 | 分辨率处理 | 参考图上限 |
| --- | --- | --- | --- |
| `nano-banana-3` | Nano Banana 3 / `BELUGA_THINKING_MED` | 原生 1K、2K | 14 |
| `nano-banana-2.1` | Nano Banana 2.1 / `BELUGA` | 1K；2K、4K 复用既有 `SPrCad` 放大 | 10 |
| `nano-banana-2-lite` | Nano Banana 2-lite / `HARBOR_SEAL` | 1K；2K、4K 复用既有 `SPrCad` 放大 | 10 |

基础名默认 16:9、1K。支持 `-1k`、`-2k` 分辨率别名；2.1 和 2-lite 另有 `-4k`。已有 `gemini-3.1-flash-image*` 仍指向 `BELUGA`，`gemini-3.0-pro-image*` 仍指向 `GEM_PIX_2`，没有把旧调用静默切到新模型。

Nano Banana 3 比例取自当前网页目录及公开客户端枚举：1:1、16:9、9:16、4:3、3:4、3:2、2:3、5:4、4:5、21:9、4:1、1:4、8:1、1:8。2.1 和 2-lite 的对外入口保留既有五种比例：1:1、16:9、9:16、4:3、3:4，以兼容旧放大流程；网页 BELUGA 目录的额外比例未在这些入口扩展。数量上限来自网页目录，不代表已做满素材数量实测。

## 提交与结果

生成仍为 `ogiZ0b`，每次只提交一张。`payload[1][0]` 为图片请求：

| 数组下标 | 含义 |
| --- | --- |
| 2 | 按输入顺序排列的参考图：`[mediaId, null, null, null, 1]` |
| 4 | 画幅枚举，21:9 为 10 |
| 5 | 图片模型键 |
| 7 | 账号、项目及本次 `IMAGE_GENERATION` 验证码上下文 |
| 8 | 结构化文本，多个文本段按原顺序合并 |
| 12、13 | 每次生成的新 workflow / media 标识 |
| 14 | 思考等级：low=2、medium=3、high=4 |
| 17 | 原生图片分辨率：1K=1、2K=2；仅 Nano Banana 3 使用 |

Nano Banana 3 和 BELUGA（Nano Banana 2.1）默认采用 medium，显式指定的思考等级仍优先生效，默认输出保持 1K；2-lite 和 `GEM_PIX_2` 不新增这两个参数。原生 2K 直接读取生成结果，不调用旧放大接口，也不因交付失败重新生成。下表保留实操当时显式 high 的协议证据。

已观察到的成功结果：

| 模型 | 输入 | 规格 / 思考等级 | 返回尺寸 |
| --- | --- | --- | --- |
| Nano Banana 3 | 纯文字 | 1K、9:16、high | 756×1344 |
| Nano Banana 3 | 2 张参考图 | 2K、21:9、medium | 3061×1312 |
| Nano Banana 2.1 | 1 张参考图 | 1K、9:16、high | 768×1376 |
| Nano Banana 2-lite | 纯文字 | 1K、16:9 | 1376×768 |
| Nano Banana 3 | 纯文字 | 2K、16:9、high | 2720×1530 |

1K/2K 是上游规格档，不是固定长边像素。每笔结果均包含媒体 ID、关联 workflow、对应项目及正式签名图片 URL。网页提前调用 `as29s` 时出现了 3 次 gRPC 5，随后生成与查询成功；这类尚未就绪的只读查询不能当作重新生成依据。

本次参考图均通过 `imageInputs` 原生媒体 ID 绑定；未观察到提示词内另有正文引用节点协议，因此保持文字原样，不凭空构造 `@图片n` 的 ID 替换。

## 会话与错误处理

- 新增模型只选 `auth_mode=flow`、`native_cdp` 的账号，不回退到未经验证的 Labs HTTP 协议。
- 上传、验证码和提交复用同一账号的持久 Chrome、项目、代理；不硬编码浏览器验证头或复用历史验证码。
- 沿用当前按代理出口的 429/异常活动冷却，图片与视频共享该出口的风险状态；新模型也过滤冷却账号。
- 账号失效、明确拒绝和提交结果不确定均沿用既有错误分类；不在结果不确定时重发生成。
- 返回图片时继续校验项目、workflow 和媒体 URL 的对应关系。

## 调用与测试页

`/test` 提供三款模型入口、比例与分辨率选项、参考图上传。与 API 共用同一模型解析和会话链路。

`POST /v1/chat/completions` 示例；纯文生图时移除 `image_url` 项即可：

```json
{
  "model": "nano-banana-3",
  "messages": [{"role": "user", "content": [
    {"type": "text", "text": "按参考图生成一张插画"},
    {"type": "image_url", "image_url": {"url": "https://example.com/reference.png"}}
  ]}],
  "generationConfig": {"imageConfig": {"aspectRatio": "21:9", "imageSize": "2k"}},
  "stream": false
}
```

`POST /v1/responses` 继续支持异步 URL 输入和 URL 结果：

```json
{
  "model": "nano-banana-3-2k",
  "input": [{"role": "user", "content": [
    {"type": "input_text", "text": "按参考图生成一张插画"},
    {"type": "input_image", "image_url": "https://example.com/reference.png"}
  ]}],
  "generationConfig": {"imageConfig": {"aspectRatio": "1:1"}},
  "background": true,
  "stream": false
}
```

Gemini `generateContent` / `streamGenerateContent` 同样支持上述模型名与 `generationConfig.imageConfig`。新模型遇到不支持的规格或分辨率后缀冲突返回 400，不静默改为其他规格。

## 验证边界

脱敏 fixture：`tests/fixtures/flow_images_20261209.json`。定向测试覆盖请求尾部字段、素材顺序、项目绑定、模型解析、原生 2K 不放大、会话隔离、冷却过滤、异步输入上限及测试页实际请求构造。

以上 5 笔是网页观察证据，不是部署后 API 真实生成验收。2.1/2-lite 的额外高分辨率组合、Nano Banana 3 的其余比例及满参考图数量依赖目录或既有放大流程，未追加真实生成；本次没有验证原生 4K，也没有开放 Nano Banana 3 的 4K 调用。
