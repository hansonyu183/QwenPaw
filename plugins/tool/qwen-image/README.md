# Qwen-Image Tool Plugin

Generate and edit images using Alibaba Cloud's Qwen-Image models via DashScope SDK.

## Tools

### `generate_image_qwen` - 文生图

Pass a Chinese or English prompt. See the [tool signatures](qwen_image_tool.py) for sizes, model-specific output limits and prompt options. The [request tests](../../../tests/unit/plugins/test_media_requests.py) cover defaults and invalid counts.

**Available models:**

| Model | Description |
|-------|-------------|
| `qwen-image-2.0-pro` ⭐ | Best text rendering, semantic adherence |
| `qwen-image-2.0` | Balanced speed and quality |
| `qwen-image-max` | Highest realism |
| `qwen-image-plus` | Diverse art styles |

Use `width*height` for an explicit output size. The supported pixel range depends on the model.

### `edit_image_qwen` - 图像编辑

Supply one or more reference images. Refer to them in order as “图一”, “图二” or “image 1”, “image 2”. Omit the size to follow the input.

**Supported models:**

| Model | Best for |
|-------|----------|
| `qwen-image-2.0-pro` ⭐ | General editing, text rendering |
| `qwen-image-2.0` | Fast editing |
| `qwen-image-edit-max` | Industrial design, geometry |
| `qwen-image-edit-plus` | Multi-image output |
| `qwen-image-edit` | Basic single-image editing |

**Image input support:**
- HTTP/HTTPS URLs (used directly)
- Local file paths: `.png`, `.jpg`, `.jpeg`, `.webp` (auto-converted to base64)

**Example prompts:**
- Single image edit: `"将图片风格改为水墨画风格"`
- Multi-image fusion: `"以图一的城市照片为底图，将图二中的卡通角色放置在建筑物周围"`
- Text rendering: `"在右下角添加印章，内容为'2025'"`

---

## Configuration

Each tool has independent configuration fields:

| Field | Description | Default |
|-------|-------------|---------|
| `api_key` | DashScope API key (required) | — |
| `endpoint` | Regional API endpoint | `https://dashscope.aliyuncs.com/api/v1` |
| `timeout` | Request timeout in seconds | 120 |
| `model` | Model name for image generation/editing | `qwen-image-2.0-pro` |

**Endpoints:**
- Beijing: `https://dashscope.aliyuncs.com/api/v1`
- Singapore: `https://dashscope-intl.aliyuncs.com/api/v1`

> Note: API key and endpoint must be from the same region.

Get your API key at: https://bailian.console.aliyun.com/

## Output

Generated images are saved to `{DEFAULT_MEDIA_DIR}/qwen_image/` as PNG files. Image URLs from the API are valid for 24 hours.
