# 万相2.7 Video Generation Plugin

Generate high-quality videos using Alibaba Cloud's Wan 2.7 models via DashScope SDK.

## Tools

### `text_to_video_wan` - 文生视频

Use a Chinese or English prompt of up to 5,000 characters. For background audio supply a public HTTP(S) WAV or MP3 URL. See the [tool signatures](wan27_tool.py) for defaults and the [request tests](../../../tests/unit/plugins/test_media_requests.py) for duration limits and media combinations.

**Multi-shot example:**
```
第1个镜头[0-3秒] 全景：雨夜的纽约街头，霓虹灯闪烁
第2个镜头[3-6秒] 中景：侦探进入一栋老旧建筑
```

---

### `image_to_video_wan` - 图生视频

Start with an image, optionally adding a last frame or driving audio. To continue a clip, pass an empty `first_frame_url` and a public `first_clip_url`. Images accept URLs or local PNG, JPEG and WebP files. Driving audio must be a public HTTP(S) WAV or MP3 file lasting 2–30 seconds.

### `reference_to_video_wan` - 参考生视频

Supply reference images and optionally public video URLs. Refer to them by position in the prompt. An optional first frame controls the opening shot.

**Prompt example:**
```
图1在图2的花园里散步，视频1走过来打招呼
```

---

## Configuration

Each tool has independent configuration fields:

| Field | Description | Default |
|-------|-------------|---------|
| `api_key` | DashScope API key (required) | — |
| `endpoint` | Regional API endpoint | `https://dashscope.aliyuncs.com/api/v1` |
| `timeout` | Request timeout in seconds | 600 |

**Endpoints:**
- Beijing: `https://dashscope.aliyuncs.com/api/v1`
- Singapore: `https://dashscope-intl.aliyuncs.com/api/v1`

> Note: API key and endpoint must be from the same region.

Get your API key at: https://bailian.console.aliyun.com/

## Output

Generated videos are saved to `{DEFAULT_MEDIA_DIR}/wan27/` as MP4 files. Video URLs from the API are valid for 24 hours.
