from datetime import datetime, timezone
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request

import pytest
from multi_llm_chat import media
from multi_llm_chat.media import MAX_IMAGE_BYTES, ImageDownloadError, ImageStore
from multi_llm_chat.models import ChatEvent

PNG_DATA = b"\x89PNG\r\n\x1a\n" + b"test-image-content"


def event_with_image(resource):
    return ChatEvent(
        event_id="image-event",
        group_id="100",
        role="user",
        source="onebot",
        user_id="200",
        content="前[图片]后",
        images=[resource],
        sent_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_image_store_preserves_text_order_and_builds_only_selected_image(
    tmp_path,
):
    store = ImageStore(tmp_path)
    resource = await store.store_bytes(
        PNG_DATA,
        placeholder="[图片]",
        content_offset=1,
        media_namespace="onebot:100:image-event",
    )
    event = event_with_image(resource)

    text_content = await store.build_content(event, image_indices=[])
    selected_content = await store.build_content(event, image_indices=[0])

    assert text_content == "前[图片]后"
    assert selected_content[0] == {"type": "text", "text": "前"}
    assert selected_content[1]["type"] == "image_url"
    assert selected_content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert selected_content[2] == {"type": "text", "text": "后"}
    assert (tmp_path / "media" / resource.media_key).read_bytes() == PNG_DATA


@pytest.mark.asyncio
async def test_image_store_rejects_non_image_content(tmp_path):
    store = ImageStore(tmp_path)

    with pytest.raises(ImageDownloadError, match="格式不受支持"):
        await store.store_bytes(
            b"not an image",
            placeholder="[图片]",
            content_offset=0,
            media_namespace="onebot:100:invalid",
        )


@pytest.mark.asyncio
async def test_image_store_rejects_image_larger_than_ten_mb(tmp_path):
    assert MAX_IMAGE_BYTES == 10_000_000
    store = ImageStore(tmp_path)
    oversized = PNG_DATA[:8] + b"x" * (MAX_IMAGE_BYTES - 7)

    with pytest.raises(ImageDownloadError, match="图片大小无效"):
        await store.store_bytes(
            oversized,
            placeholder="[图片]",
            content_offset=0,
            media_namespace="onebot:100:oversized",
        )
    assert not (tmp_path / "media").exists()


@pytest.mark.asyncio
async def test_compressed_image_is_deleted_without_affecting_other_event(
    tmp_path,
):
    store = ImageStore(tmp_path)
    compressed_resource = await store.store_bytes(
        PNG_DATA,
        placeholder="[图片]",
        content_offset=1,
        media_namespace="onebot:100:image-event",
    )
    retained_resource = await store.store_bytes(
        PNG_DATA,
        placeholder="[图片]",
        content_offset=1,
        media_namespace="onebot:200:retained-event",
    )
    compressed = event_with_image(compressed_resource)
    retained = event_with_image(retained_resource).model_copy(
        update={"event_id": "retained", "group_id": "200"}
    )
    compressed_path = tmp_path / "media" / compressed_resource.media_key
    retained_path = tmp_path / "media" / retained_resource.media_key

    assert await store.delete_compressed_images([compressed], [retained]) == 1
    assert not compressed_path.exists()
    assert retained_path.is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host,expected_routes",
    [("example.com", [False, False]), ("multimedia.nt.qq.com.cn", [True, False])],
)
async def test_transient_download_error_retries_once(
    monkeypatch, tmp_path, host, expected_routes
):
    calls = []

    def fake_download(url, *, qq_direct):
        calls.append(qq_direct)
        if len(calls) == 1:
            raise URLError(TimeoutError("timed out"))
        return PNG_DATA

    monkeypatch.setattr(media, "_download_image", fake_download)
    store = ImageStore(tmp_path)
    image = await store.download(f"https://{host}/image", "[图片]", 0, "event")

    assert calls == expected_routes
    assert image.mime_type == "image/png"


@pytest.mark.asyncio
async def test_http_error_keeps_status_without_retry(monkeypatch, tmp_path):
    calls = []

    def fake_download(url, *, qq_direct):
        calls.append(url)
        raise HTTPError(url, 400, "expired", {}, None)

    monkeypatch.setattr(media, "_download_image", fake_download)
    store = ImageStore(tmp_path)

    with pytest.raises(ImageDownloadError) as exc_info:
        await store.download("https://example.com/image", "[图片]", 0, "event")
    assert exc_info.value.status_code == 400
    assert isinstance(exc_info.value.__cause__, HTTPError)
    assert len(calls) == 1


def test_qq_direct_opener_uses_proxy_if_redirected_to_another_host(monkeypatch):
    proxy_open = Mock()
    monkeypatch.setattr(ProxyHandler, "proxy_open", proxy_open)
    proxy = "http://127.0.0.1:7892"
    handler = media._DirectQQImageProxyHandler({"https": proxy})

    assert handler.https_open(Request("https://multimedia.nt.qq.com.cn/image")) is None
    proxy_open.assert_not_called()

    redirect = Request("https://other.example/image")
    assert handler.https_open(redirect) is proxy_open.return_value
    proxy_open.assert_called_once_with(redirect, proxy, "https")
