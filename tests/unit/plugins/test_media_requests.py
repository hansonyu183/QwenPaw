# -*- coding: utf-8 -*-
"""Exercise the public media tools up to the provider call without network I/O."""
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from agentscope.message import ToolResultState

ROOT = Path(__file__).resolve().parents[3] / "plugins/tool"
IMAGE = "https://example.invalid/first.png"
CLIP = "https://example.invalid/clip.mp4"


def media_tool(monkeypatch, plugin, module):
    monkeypatch.syspath_prepend(str(ROOT / plugin))
    tool = import_module(module)
    monkeypatch.setattr(
        tool,
        "get_tool_config",
        lambda _: {"api_key": "fixture"},
    )
    return tool


def provider(monkeypatch, tool, name):
    call = Mock(
        return_value=SimpleNamespace(
            status_code=400,
            message="fixture",
            code="test",
        ),
    )
    monkeypatch.setattr(tool, name, call)
    return call


@pytest.mark.parametrize("editing", [False, True])
async def test_qwen_image_request(monkeypatch, editing):
    tool = media_tool(monkeypatch, "qwen-image", "qwen_image_tool")
    send = provider(monkeypatch, tool, "_call_multimodal_conversation")
    invoke = tool.edit_image_qwen if editing else tool.generate_image_qwen
    args = ("fixture", [IMAGE]) if editing else ("fixture",)
    for n in (0, 7):
        assert (await invoke(*args, n=n)).state == ToolResultState.ERROR
    send.assert_not_called()
    await invoke(*args)
    send.assert_called_once()
    request = send.call_args.kwargs
    assert request["n"] == 1 and request["prompt_extend"] is True
    assert "negative_prompt" not in request
    if editing:
        assert "size" not in request
        assert request["messages"][0]["content"][0]["image"] == IMAGE
    else:
        assert request["size"] == "2048*2048"
    await invoke(
        *args,
        n=6,
        size="2688*1536",
        negative_prompt="fog",
        prompt_extend=False,
    )
    assert send.call_count == 2
    request = send.call_args.kwargs
    assert request["size"] == "2688*1536" and request["n"] == 6
    assert (
        request["negative_prompt"] == "fog"
        and request["prompt_extend"] is False
    )


@pytest.fixture
def wan(monkeypatch):
    tool = media_tool(monkeypatch, "wan27", "wan27_tool")
    return tool, provider(monkeypatch, tool, "_call_video_synthesis")


@pytest.mark.parametrize(
    "first,options,types",
    [
        (IMAGE, {}, ["first_frame"]),
        (IMAGE, {"last_frame_url": IMAGE}, ["first_frame", "last_frame"]),
        (
            IMAGE,
            {"driving_audio_url": "https://example.invalid/a.wav"},
            ["first_frame", "driving_audio"],
        ),
        ("", {"first_clip_url": CLIP}, ["first_clip"]),
    ],
)
async def test_wan_frame_modes(wan, first, options, types):
    tool, send = wan
    await tool.image_to_video_wan("fixture", first, **options)
    send.assert_called_once()
    media = send.call_args.kwargs["media"]
    assert [item["type"] for item in media] == types
    assert [item["url"] for item in media] == (
        [first] if first else []
    ) + list(options.values())


async def test_wan_reference_media(wan):
    tool, send = wan
    await tool.reference_to_video_wan(
        "fixture",
        [IMAGE],
        reference_videos=["local.mp4"],
    )
    send.assert_not_called()
    await tool.reference_to_video_wan(
        "fixture",
        [IMAGE],
        reference_videos=[CLIP],
    )
    send.assert_called_once()
    assert send.call_args.kwargs["media"] == [
        {"type": "reference_image", "url": IMAGE},
        {"type": "reference_video", "url": CLIP},
    ]


async def test_wan_text_options(wan):
    tool, send = wan
    for options in (
        {"duration": 1},
        {"duration": 16},
        {"ratio": "0:1"},
        {"resolution": "4K"},
    ):
        assert (
            await tool.text_to_video_wan("fixture", **options)
        ).state == ToolResultState.ERROR
    send.assert_not_called()
    await tool.text_to_video_wan("fixture")
    send.assert_called_once()
    request = send.call_args.kwargs
    assert (request["resolution"], request["ratio"], request["duration"]) == (
        "720P",
        "16:9",
        5,
    )
    assert request["prompt_extend"] is True
    for duration in (2, 15):
        await tool.text_to_video_wan(
            "fixture",
            duration=duration,
            resolution="1080P",
            prompt_extend=False,
        )
        assert send.call_args.kwargs["resolution"] == "1080P"
        assert send.call_args.kwargs["duration"] == duration
        assert send.call_args.kwargs["prompt_extend"] is False


@pytest.fixture
def gpt(monkeypatch):
    tool = media_tool(monkeypatch, "gpt-image2", "gpt_image2_tool")
    post = AsyncMock(
        return_value=httpx.Response(
            400,
            json={"error": {"message": "fixture"}},
        ),
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return tool, post


async def test_gpt_edit_request(gpt):
    tool, post = gpt
    for count in (0, 17):
        assert (
            await tool.edit_image_gpt("fixture", [IMAGE] * count)
        ).state == ToolResultState.ERROR
    post.assert_not_awaited()
    for count in (1, 16):
        await tool.edit_image_gpt("fixture", [IMAGE] * count)
        payload = post.await_args.kwargs["json"]
        assert payload["images"] == [{"image_url": IMAGE}] * count
        assert payload["model"] == "gpt-image-2"
        assert "input_fidelity" not in payload
        assert (payload["size"], payload["quality"]) == ("1024x1024", "auto")
    assert post.await_count == 2


@pytest.mark.parametrize(
    "editing,sizes,invalid",
    [
        (False, ("1024x1024", "1024x1792", "1792x1024"), "1024x1536"),
        (True, ("auto", "1024x1024", "1024x1536", "1536x1024"), "1024x1792"),
    ],
)
async def test_gpt_dimensions(gpt, editing, sizes, invalid):
    tool, post = gpt
    invoke = tool.edit_image_gpt if editing else tool.generate_image_gpt
    args = ("fixture", [IMAGE]) if editing else ("fixture",)
    for options in ({"size": invalid}, {"quality": "invalid"}):
        assert (await invoke(*args, **options)).state == ToolResultState.ERROR
    post.assert_not_awaited()
    for size in sizes:
        for quality in ("auto", "low", "medium", "high"):
            await invoke(*args, size=size, quality=quality)
            request = post.await_args.kwargs["json"]
            assert (request["size"], request["quality"]) == (size, quality)
    assert post.await_count == len(sizes) * 4
