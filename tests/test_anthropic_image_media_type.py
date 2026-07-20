"""Tests for _convert_openai_content_to_anthropic image media_type
normalization (src/llm_core.py).

Regression: uploads with a .jpg extension produced data URIs with
"image/jpg", which the Anthropic API rejects (only image/jpeg, image/png,
image/gif, image/webp are valid).
"""

import base64

from src.llm_core import _convert_openai_content_to_anthropic, _sniff_image_media_type

# Minimal valid magic-byte prefixes, padded so base64 slicing decodes cleanly.
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 24
GIF_BYTES = b"GIF89a" + b"\x00" * 24
WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 24


def _image_url_block(mime, raw):
    b64 = base64.b64encode(raw).decode()
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def _media_type(converted):
    return converted[0]["source"]["media_type"]


def test_image_jpg_alias_normalized_to_jpeg():
    out = _convert_openai_content_to_anthropic([_image_url_block("image/jpg", JPEG_BYTES)])
    assert _media_type(out) == "image/jpeg"


def test_magic_bytes_override_wrong_declared_type():
    # PNG saved with a .jpg extension: declared type is wrong, bytes win.
    out = _convert_openai_content_to_anthropic([_image_url_block("image/jpg", PNG_BYTES)])
    assert _media_type(out) == "image/png"


def test_uppercase_declared_type_normalized():
    out = _convert_openai_content_to_anthropic([_image_url_block("image/JPG", JPEG_BYTES)])
    assert _media_type(out) == "image/jpeg"


def test_valid_types_pass_through():
    for mime, raw in [
        ("image/png", PNG_BYTES),
        ("image/jpeg", JPEG_BYTES),
        ("image/gif", GIF_BYTES),
        ("image/webp", WEBP_BYTES),
    ]:
        out = _convert_openai_content_to_anthropic([_image_url_block(mime, raw)])
        assert _media_type(out) == mime


def test_sniff_unknown_bytes_returns_none():
    b64 = base64.b64encode(b"not an image at all, just text").decode()
    assert _sniff_image_media_type(b64) is None


def test_sniff_garbage_base64_returns_none():
    assert _sniff_image_media_type("!!!not-base64!!!") is None


def test_text_blocks_unchanged():
    content = [{"type": "text", "text": "hi"}]
    assert _convert_openai_content_to_anthropic(content) == content
