# GPT Image 2 Tool Plugin

A QwenPaw tool plugin that enables image generation and editing using OpenAI's GPT Image 2 model.

## Features

- **Generate images** from text prompts
- **Edit/generate images** using reference images (1-16 images)
- Size choices differ for generation and editing.

- High fidelity image processing (automatic for gpt-image-2)
- Pure backend implementation - no frontend code required

## Installation

```bash
qwenpaw plugin install /path/to/gpt-image2
```

Or from ZIP:

```bash
qwenpaw plugin install gpt-image2-tool.zip
```

## Configuration

1. Start QwenPaw application
2. Navigate to Agent Settings → Tools
3. Find the GPT Image 2 tools:
   - `generate_image_gpt` (🎨 icon) - Generate images from text
   - `edit_image_gpt` (🖼️ icon) - Edit images with reference images
4. Click "Configure" button for each tool
5. Enter your OpenAI API Key (get it from https://platform.openai.com/api-keys)
6. Save configuration
7. Enable the tools you want to use

## Usage

Once configured and enabled, the Agent can automatically call these tools when asked to generate or edit images.

### Example 1: Generate Image from Text

**User**: Please generate an image of a serene mountain landscape at sunset

**Agent**: [Calls generate_image_gpt tool with appropriate parameters]

### Example 2: Edit Image with Reference

**User**: I have a photo at /path/to/my/photo.jpg, please make it look like a watercolor painting

**Agent**: [Calls edit_image_gpt tool with reference image and prompt]

### Example 3: Generate from Multiple References

**User**: Use these product images to create a gift basket: image1.png, image2.jpg, https://example.com/image3.png

**Agent**: [Calls edit_image_gpt tool with multiple reference images]

## Tool parameters

See [the tool functions](gpt_image2_tool.py) for the size and quality options for each operation. The [request tests](../../../tests/unit/plugins/test_media_requests.py) check both sets independently.

For edits, use HTTP(S) URLs or local PNG, JPEG or WebP files. The plugin embeds local files as base64. Both tools return the resulting image and metadata.

## Requirements

- QwenPaw >= 1.1.6
- httpx >= 0.24.0
- Valid OpenAI API key with access to GPT Image 2

## Pricing

GPT Image 2 usage is billed by OpenAI. See https://openai.com/pricing for current pricing.

## Troubleshooting

### Tool not showing up

- Ensure the plugin is installed: `qwenpaw plugin list`
- Check QwenPaw logs: `~/.qwenpaw/logs/qwenpaw.log`
- Restart QwenPaw after installation

### API errors

- Verify your API key is correct
- Check your OpenAI account has sufficient credits
- Ensure you have access to GPT Image 2 model

### Configuration not saving

- Check file permissions in `~/.qwenpaw/plugins/`
- Review logs for error messages

## Development

This is a pure backend plugin. To modify:

1. Edit `tool.py` for tool logic
2. Edit `plugin.py` for registration logic
3. Edit `plugin.json` for metadata
4. Reinstall with `--force` flag

## License

Same as QwenPaw

## Support

For issues and feature requests, please use the QwenPaw issue tracker.
