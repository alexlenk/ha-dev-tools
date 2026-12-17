"""get_camera_image: a camera's or image entity's picture (issue #200)."""

import base64
import random
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.camera import Camera
from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from PIL import Image
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
    setup_test_component_platform,
)

from custom_components.ha_dev_tools import camera_image
from custom_components.ha_dev_tools.const import (
    DOMAIN,
    OPT_CONTROL_EXCLUDED_DEVICES,
    OPT_CONTROL_EXCLUDED_ENTITIES,
)
from custom_components.ha_dev_tools.llm_api import GetCameraImageTool
from tests.test_llm_api import _arm, _llm_context


def _jpeg(width: int, height: int, color=(200, 30, 30), fmt="JPEG") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, fmt)
    return buffer.getvalue()


def _noise(width: int, height: int) -> bytes:
    """A picture that doesn't compress well - to hit the size limit."""
    buffer = BytesIO()
    pixels = random.Random(200).randbytes(width * height * 3)
    Image.frombytes("RGB", (width, height), pixels).save(buffer, "PNG")
    return buffer.getvalue()


class FakeCamera(Camera):
    """A camera with a fixed picture."""

    _attr_name = "Pantry"
    _attr_unique_id = "pantry"

    def __init__(self, picture: bytes) -> None:
        super().__init__()
        self.picture = picture

    async def async_camera_image(self, width=None, height=None) -> bytes | None:
        return self.picture


class FakeImage(ImageEntity):
    """An image entity with a fixed picture."""

    _attr_name = "Doorbell event"
    _attr_unique_id = "doorbell_event"
    _attr_content_type = "image/png"

    def __init__(self, hass: HomeAssistant, picture: bytes) -> None:
        super().__init__(hass)
        self.picture = picture
        self._attr_image_last_updated = datetime(
            2026, 12, 17, 8, 0, tzinfo=timezone.utc
        )

    async def async_image(self) -> bytes | None:
        return self.picture


@pytest.fixture
async def admin(hass: HomeAssistant):
    _arm(hass)
    return MockUser(is_owner=True).add_to_hass(hass)


async def _call(hass, user, **args) -> dict:
    tool = GetCameraImageTool()
    result = await tool.async_call(
        hass,
        llm.ToolInput(tool_name=tool.name, tool_args=args),
        _llm_context(user.id),
    )
    return result.data


def test_shrink_scales_and_caps_size():
    small = camera_image.shrink(_jpeg(640, 480))
    assert (small.width, small.height) == (640, 480)
    assert small.content[:2] == b"\xff\xd8"  # a JPEG

    wide = camera_image.shrink(_jpeg(4000, 1000, fmt="PNG"))
    assert (wide.width, wide.height) == (1280, 320)

    noisy = camera_image.shrink(_noise(1600, 1200))
    assert len(noisy.content) <= camera_image.MAX_BYTES
    assert noisy.width < 1280  # quality alone wasn't enough

    with patch.object(camera_image, "MAX_BYTES", 10):
        floor = camera_image.shrink(_noise(400, 300))
    assert floor.width == 300  # stops shrinking at the minimum side

    with pytest.raises(camera_image.CameraImageError, match="isn't an image"):
        camera_image.shrink(b"not a picture")


async def test_camera_picture_with_url_and_inline(hass: HomeAssistant, admin):
    setup_test_component_platform(hass, "camera", [FakeCamera(_jpeg(1920, 1080))])
    assert await async_setup_component(hass, "camera", {"camera": {"platform": "test"}})
    await hass.async_block_till_done()

    answer = await _call(hass, admin, entity_id="camera.pantry", inline=True)
    assert answer["name"] == "Pantry"
    assert answer["integration"] == "test"
    assert answer["taken_at"] is None
    assert answer["taken_at_source"].startswith("unknown")
    image = answer["image"]
    assert (image["width"], image["height"]) == (1280, 720)
    assert image["path"].startswith("/api/dev_tools/camera_image/")
    decoded = base64.b64decode(image["base64"])
    assert len(decoded) == image["bytes"]
    assert Image.open(BytesIO(decoded)).size == (1280, 720)


async def test_signed_url_serves_the_picture(
    hass: HomeAssistant, admin, hass_client_no_auth
):
    assert await async_setup_component(hass, "http", {})
    setup_test_component_platform(hass, "camera", [FakeCamera(_jpeg(800, 600))])
    assert await async_setup_component(hass, "camera", {"camera": {"platform": "test"}})
    await hass.async_block_till_done()

    answer = await _call(hass, admin, entity_id="camera.pantry")
    image = answer["image"]
    assert "base64" not in image
    assert image["path"].startswith("/api/dev_tools/camera_image/")
    assert "authSig=" in image["path"]
    assert image["url"] is None  # no current request to take the host from
    assert "curl" in answer["how_to_view"]

    client = await hass_client_no_auth()
    response = await client.get(image["path"])
    assert response.status == 200
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["Cache-Control"] == "no-store"
    assert len(await response.read()) == image["bytes"]

    # Unsigned: refused by HA's auth. Expired or unknown: gone.
    unsigned = image["path"].split("?")[0]
    assert (await client.get(unsigned)).status == 401
    camera_image._held(hass).clear()
    assert (await client.get(image["path"])).status == 404

    # A second call reuses the registered view.
    again = await _call(hass, admin, entity_id="camera.pantry")
    assert (await client.get(again["image"]["path"])).status == 200


def test_no_http_no_url(hass: HomeAssistant):
    """Without HA's http component there's nothing to serve a URL from: the
    answer has no image.url and no viewing hint, only inline works."""
    assert camera_image.signed_path(hass, "x") is None
    hass.states.async_set("camera.x", "idle")
    answer = camera_image.describe(
        hass,
        "camera.x",
        camera_image.Picture(b"jpeg", 1, 1),
        inline=True,
        refreshed=None,
    )
    assert "url" not in answer["image"] and "how_to_view" not in answer
    assert answer["image"]["base64"] == base64.b64encode(b"jpeg").decode()


def test_held_pictures_expire_and_are_capped(hass: HomeAssistant):
    picture = camera_image.Picture(b"x", 1, 1)
    first = camera_image.hold(hass, picture)
    for _ in range(camera_image._MAX_HELD):
        camera_image.hold(hass, picture)
    held = camera_image._held(hass)
    assert first not in held and len(held) == camera_image._MAX_HELD
    with patch.object(camera_image.time, "monotonic", return_value=10**12):
        assert camera_image._held(hass) == {}


def test_absolute_url_from_the_request(hass: HomeAssistant):
    with patch(
        "homeassistant.helpers.network.get_url", return_value="https://ha.example"
    ):
        assert camera_image.absolute(hass, "/x?y") == "https://ha.example/x?y"


async def test_image_entity(hass: HomeAssistant, admin):
    assert await async_setup_component(hass, "http", {})
    setup_test_component_platform(
        hass, "image", [FakeImage(hass, _jpeg(320, 240, fmt="PNG"))]
    )
    assert await async_setup_component(hass, "image", {"image": {"platform": "test"}})
    await hass.async_block_till_done()

    answer = await _call(hass, admin, entity_id="image.doorbell_event")
    assert answer["taken_at"] == "2026-12-17T08:00:00+00:00"
    assert answer["taken_at_source"] == "the image entity's last update"
    assert answer["age_seconds"] >= 0
    assert answer["image"]["content_type"] == "image/jpeg"

    refused = await _call(hass, admin, entity_id="image.doorbell_event", refresh=True)
    assert "refresh isn't supported for test image entities" in refused["error"]


async def test_refusals(hass: HomeAssistant, admin):
    assert (
        "isn't a camera.* or image.*"
        in (await _call(hass, admin, entity_id="light.kitchen"))["error"]
    )
    assert (
        "there is no entity"
        in (await _call(hass, admin, entity_id="camera.nowhere"))["error"]
    )

    registry = er.async_get(hass)
    entry = MockConfigEntry(domain="blink")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("blink", "1")}, name="Garden"
    )
    registry.async_get_or_create(
        "camera", "blink", "garden", suggested_object_id="garden", device_id=device.id
    )
    registry.async_get_or_create(
        "camera", "blink", "porch", suggested_object_id="porch"
    )
    hass.states.async_set("camera.garden", "idle")
    hass.states.async_set("camera.porch", "idle")
    MockConfigEntry(
        domain=DOMAIN,
        options={
            OPT_CONTROL_EXCLUDED_DEVICES: [device.id],
            OPT_CONTROL_EXCLUDED_ENTITIES: ["camera.porch"],
        },
    ).add_to_hass(hass)
    assert (
        "device 'Garden' is excluded"
        in (await _call(hass, admin, entity_id="camera.garden"))["error"]
    )
    assert (
        "excluded from agent control"
        in (await _call(hass, admin, entity_id="camera.porch"))["error"]
    )

    # A camera HA has no picture for.
    hass.states.async_set("camera.dark", "idle")
    with patch(
        "homeassistant.components.camera.async_get_image",
        AsyncMock(side_effect=camera_image.HomeAssistantError("Unable to get image")),
    ):
        answer = await _call(hass, admin, entity_id="camera.dark")
    assert "has no picture for it: Unable to get image" in answer["error"]


def _blink_thumbnail(ts: int) -> str:
    return f"https://rest-u1.immedia-semi.com/api/v3/media/thumbnail.jpg?ts={ts}&ext="


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(camera_image, "POLL_SECONDS", 0)
    monkeypatch.setattr(camera_image, "REFRESH_TIMEOUT", 0.2)


async def test_blink_refresh(hass: HomeAssistant, admin, fast):
    er.async_get(hass).async_get_or_create(
        "camera", "blink", "basement", suggested_object_id="basement"
    )
    hass.states.async_set(
        "camera.basement", "idle", {"thumbnail": _blink_thumbnail(1765900000)}
    )
    triggered: list[ServiceCall] = []
    updates: list[ServiceCall] = []

    async def trigger(call: ServiceCall) -> None:
        triggered.append(call)

    async def update(call: ServiceCall) -> None:
        updates.append(call)
        if len(updates) == 2:  # the new thumbnail arrives on the second poll
            hass.states.async_set(
                "camera.basement", "idle", {"thumbnail": _blink_thumbnail(1765960000)}
            )

    hass.services.async_register("blink", "trigger_camera", trigger)
    hass.services.async_register("homeassistant", "update_entity", update)
    fetch = AsyncMock(return_value=_jpeg(640, 360))
    with patch.object(camera_image, "fetch", fetch):
        answer = await _call(hass, admin, entity_id="camera.basement", refresh=True)
    assert triggered[0].data["entity_id"] in ("camera.basement", ["camera.basement"])
    assert answer["refresh"] == {"new_picture": True, "how": "blink.trigger_camera"}
    assert answer["taken_at"] == "2025-12-17T08:26:40+00:00"
    assert answer["taken_at_source"] == "Blink's thumbnail timestamp"

    # No new thumbnail in time: the old picture, and why.
    with patch.object(camera_image, "fetch", fetch):
        stale = await _call(hass, admin, entity_id="camera.basement", refresh=True)
    assert stale["refresh"]["new_picture"] is False
    assert "no new thumbnail" in stale["refresh"]["detail"]

    # Without refresh, the timestamp still says how old it is.
    with patch.object(camera_image, "fetch", fetch):
        plain = await _call(hass, admin, entity_id="camera.basement")
    assert "refresh" not in plain and plain["age_seconds"] > 0
    assert len(triggered) == 2


async def test_blink_timestamp_variants(hass: HomeAssistant):
    for attributes in ({}, {"thumbnail": 5}, {"thumbnail": "https://x/old.jpg"}):
        hass.states.async_set("camera.b", "idle", attributes)
        assert camera_image._blink_timestamp(hass.states.get("camera.b")) is None
    assert camera_image._blink_timestamp(None) is None


async def test_eufy_refresh_streams_briefly(hass: HomeAssistant, admin, fast):
    registry = er.async_get(hass)
    entry = MockConfigEntry(domain="eufy_security")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("eufy", "T1")}, name="Shed"
    )
    registry.async_get_or_create(
        "camera",
        "eufy_security",
        "shed",
        suggested_object_id="shed",
        device_id=device.id,
    )
    registry.async_get_or_create(
        "image",
        "eufy_security",
        "shed_event",
        suggested_object_id="shed_event",
        device_id=device.id,
    )
    hass.states.async_set("camera.shed", "idle")
    hass.states.async_set("image.shed_event", "2026-12-16T20:00:00+00:00")
    calls: list[str] = []

    async def start(call: ServiceCall) -> None:
        calls.append("start")
        hass.states.async_set("camera.shed", "streaming")

    async def stop(call: ServiceCall) -> None:
        calls.append("stop")
        hass.states.async_set("camera.shed", "idle")

    hass.services.async_register("eufy_security", "start_p2p_livestream", start)
    hass.services.async_register("eufy_security", "stop_p2p_livestream", stop)

    async def frame(hass, entity_id):
        calls.append(f"frame while {hass.states.get(entity_id).state}")
        return _jpeg(640, 360)

    with patch.object(camera_image, "fetch", frame):
        # Without refresh: the last event picture and its time.
        plain = await _call(hass, admin, entity_id="camera.shed")
        assert plain["taken_at"] == "2026-12-16T20:00:00+00:00"
        assert plain["taken_at_source"].startswith("eufy's last event picture")

        answer = await _call(hass, admin, entity_id="camera.shed", refresh=True)
        assert calls[1:] == ["start", "frame while streaming", "stop"]
        assert answer["refresh"]["new_picture"] is True
        assert answer["taken_at_source"] == "a frame taken just now"

        # Already streaming: the stream is left running.
        calls.clear()
        hass.states.async_set("camera.shed", "streaming")
        await _call(hass, admin, entity_id="camera.shed", refresh=True)
        assert calls == ["frame while streaming"]

        # Never starts streaming: still stopped, the last picture returned.
        calls.clear()
        hass.services.async_register(
            "eufy_security", "start_p2p_livestream", AsyncMock()
        )
        hass.states.async_set("camera.shed", "idle")
        stuck = await _call(hass, admin, entity_id="camera.shed", refresh=True)
        assert stuck["refresh"]["new_picture"] is False
        assert "didn't start streaming" in stuck["refresh"]["detail"]
        assert calls == ["frame while idle", "stop"]


async def test_eufy_without_image_entity(hass: HomeAssistant):
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "camera", "eufy_security", "lone", suggested_object_id="lone"
    )
    assert camera_image._eufy_picture_time(hass, "camera.lone") is None
    entry = MockConfigEntry(domain="eufy_security")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("eufy", "T2")}, name="Gate"
    )
    registry.async_get_or_create(
        "camera",
        "eufy_security",
        "gate",
        suggested_object_id="gate",
        device_id=device.id,
    )
    assert camera_image._eufy_picture_time(hass, "camera.gate") is None
    assert camera_image._eufy_picture_time(hass, "camera.unregistered") is None
    assert camera_image.taken_at(hass, "camera.lone", "eufy_security") == (None, None)


async def test_refresh_refused_for_other_cameras(hass: HomeAssistant, admin):
    hass.states.async_set("camera.generic", "idle")
    refused = await _call(hass, admin, entity_id="camera.generic", refresh=True)
    assert "refresh isn't supported for this camera entities" in refused["error"]
