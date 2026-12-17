"""A camera's or image entity's current picture, for agents (issue #200).

Home Assistant's MCP server returns a tool's result as one JSON text block -
there is no image content - so the picture reaches the agent as a file to
fetch: downscaled to a JPEG (longest side MAX_SIDE, at most MAX_BYTES), held
in memory for URL_TTL and served by CameraImageView at a path signed for the
calling user (HA's own async_sign_path, the way the frontend's camera
thumbnails are). `inline` adds the same JPEG as base64 for a client that
can't fetch URLs but can decode the text itself.

`refresh` asks the camera for a new picture first, where an integration
has a way to:
- Blink: `blink.trigger_camera` takes a snapshot; the cloud's new thumbnail
  reaches HA on a later coordinator refresh, so `homeassistant.update_entity`
  is repeated until the thumbnail's timestamp (its `ts=` parameter) changes.
- eufy_security: its camera only hands out a new frame while it streams, so
  a P2P livestream is started, a frame taken, and the stream stopped again
  (left running if it already was).
Both wake a battery camera, which is why refresh is off by default.

The picture is never logged, mirrored or written to disk.
"""

from __future__ import annotations

import asyncio
import base64
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any
from urllib.parse import parse_qs, urlparse

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.http import KEY_HASS
from homeassistant.util import dt as dt_util
from PIL import Image, ImageOps, UnidentifiedImageError

DOMAINS = ("camera", "image")
MAX_SIDE = 1280
MAX_BYTES = 300_000
URL_TTL = timedelta(minutes=5)
VIEW_URL = "/api/dev_tools/camera_image/{image_id}"
REFRESH_TIMEOUT = 60  # seconds a refresh may take in all
POLL_SECONDS = 3
FETCH_TIMEOUT = 20
_MAX_HELD = 20  # pictures kept for their URLs at once
_STORE = "ha_dev_tools_camera_images"
_VIEW_REGISTERED = "ha_dev_tools_camera_image_view"
_QUALITIES = (85, 75, 65, 55)
_MIN_SIDE = 320


class CameraImageError(ValueError):
    """A picture that can't be returned - nothing was changed."""


@dataclass(frozen=True, slots=True)
class Picture:
    """A downscaled JPEG."""

    content: bytes
    width: int
    height: int


def shrink(data: bytes) -> Picture:
    """`data` (any format Pillow reads) as a JPEG of at most MAX_SIDE on its
    longest side and MAX_BYTES. Blocking - run in an executor."""
    try:
        with Image.open(BytesIO(data)) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
    except (UnidentifiedImageError, OSError) as err:
        raise CameraImageError(f"the picture isn't an image format: {err}") from None
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    while True:
        for quality in _QUALITIES:
            buffer = BytesIO()
            image.save(buffer, "JPEG", quality=quality, optimize=True)
            if buffer.tell() <= MAX_BYTES:
                return Picture(buffer.getvalue(), image.width, image.height)
        if max(image.size) <= _MIN_SIDE:
            return Picture(buffer.getvalue(), image.width, image.height)
        image = image.resize(
            (max(1, image.width * 3 // 4), max(1, image.height * 3 // 4))
        )


def platform_of(hass: HomeAssistant, entity_id: str) -> str | None:
    """The integration providing `entity_id`, from the entity registry."""
    entry = er.async_get(hass).async_get(entity_id)
    return entry.platform if entry else None


def _blink_timestamp(state: State | None) -> datetime | None:
    thumbnail = state.attributes.get("thumbnail") if state else None
    if not isinstance(thumbnail, str):
        return None
    stamp = parse_qs(urlparse(thumbnail).query).get("ts", [""])[0]
    return (
        datetime.fromtimestamp(int(stamp), tz=timezone.utc) if stamp.isdigit() else None
    )


def _eufy_picture_time(hass: HomeAssistant, entity_id: str) -> datetime | None:
    """eufy's image entity on the camera's device holds the same last event
    picture, and its state is when it arrived."""
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    if entry is None or entry.device_id is None:
        return None
    for other in er.async_entries_for_device(registry, entry.device_id):
        if other.domain == "image" and (state := hass.states.get(other.entity_id)):
            return dt_util.parse_datetime(state.state)
    return None


def taken_at(
    hass: HomeAssistant, entity_id: str, platform: str | None
) -> tuple[datetime | None, str | None]:
    """When the picture HA holds was taken, and where that comes from -
    (None, None) where the integration doesn't say."""
    state = hass.states.get(entity_id)
    if entity_id.startswith("image.") and state is not None:
        if (when := dt_util.parse_datetime(state.state)) is not None:
            return when, "the image entity's last update"
    if platform == "blink" and (when := _blink_timestamp(state)) is not None:
        return when, "Blink's thumbnail timestamp"
    if platform == "eufy_security":
        if (when := _eufy_picture_time(hass, entity_id)) is not None:
            return when, "eufy's last event picture (its image entity)"
    return None, None


async def fetch(hass: HomeAssistant, entity_id: str) -> bytes:
    """The raw picture HA's camera/image component hands out."""
    try:
        if entity_id.startswith("camera."):
            from homeassistant.components.camera import async_get_image

            return (
                await async_get_image(hass, entity_id, timeout=FETCH_TIMEOUT)
            ).content
        from homeassistant.components.image import (
            async_get_image as async_get_image_entity,
        )

        return (
            await async_get_image_entity(hass, entity_id, timeout=FETCH_TIMEOUT)
        ).content
    except HomeAssistantError as err:
        raise CameraImageError(f"Home Assistant has no picture for it: {err}") from None


async def _until(
    check: Callable[[], bool], timeout: float, step: Callable[[], Awaitable[None]]
) -> bool:
    """Run `step` and wait POLL_SECONDS until `check()`, for `timeout`."""
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= deadline:
            return False
        await step()
        await asyncio.sleep(POLL_SECONDS)
    return True


async def _refresh_blink(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    before = _blink_timestamp(hass.states.get(entity_id))
    await hass.services.async_call(
        "blink", "trigger_camera", target={"entity_id": entity_id}, blocking=True
    )

    async def update() -> None:
        await hass.services.async_call(
            "homeassistant",
            "update_entity",
            target={"entity_id": entity_id},
            blocking=True,
        )

    def changed() -> bool:
        now = _blink_timestamp(hass.states.get(entity_id))
        return now is not None and now != before

    if await _until(changed, REFRESH_TIMEOUT, update):
        return {"new_picture": True, "how": "blink.trigger_camera"}
    return {
        "new_picture": False,
        "how": "blink.trigger_camera",
        "detail": (
            f"Blink took a snapshot, but no new thumbnail reached Home "
            f"Assistant within {REFRESH_TIMEOUT} s - this is the previous one"
        ),
    }


async def _with_eufy_stream(
    hass: HomeAssistant, entity_id: str
) -> tuple[bytes, dict[str, Any]]:
    """A frame from a short P2P livestream (see the module docstring)."""

    def streaming() -> bool:
        state = hass.states.get(entity_id)
        return state is not None and state.state == "streaming"

    async def nothing() -> None:
        return None

    started = not streaming()
    if started:
        await hass.services.async_call(
            "eufy_security",
            "start_p2p_livestream",
            target={"entity_id": entity_id},
            blocking=True,
        )
    try:
        live = await _until(streaming, REFRESH_TIMEOUT, nothing)
        content = await fetch(hass, entity_id)
    finally:
        if started:
            await hass.services.async_call(
                "eufy_security",
                "stop_p2p_livestream",
                target={"entity_id": entity_id},
                blocking=True,
            )
    if live:
        return content, {"new_picture": True, "how": "a short P2P livestream"}
    return content, {
        "new_picture": False,
        "how": "a short P2P livestream",
        "detail": (
            f"the camera didn't start streaming within {REFRESH_TIMEOUT} s - "
            "this is its last picture"
        ),
    }


REFRESHABLE = ("blink", "eufy_security")


def refresh_problem(entity_id: str, platform: str | None) -> str | None:
    """Why `refresh` can't be done for this entity, or None."""
    if entity_id.startswith("camera.") and platform in REFRESHABLE:
        return None
    return (
        f"refresh isn't supported for {platform or 'this'} "
        f"{entity_id.split('.')[0]} entities - only Blink and eufy_security "
        "cameras; call without refresh for the picture Home Assistant holds"
    )


async def get_picture(
    hass: HomeAssistant, entity_id: str, *, refresh: bool
) -> tuple[bytes, dict[str, Any] | None]:
    """The raw picture, refreshed first if asked (and possible - checked by
    the caller with refresh_problem), and what the refresh did."""
    if not refresh:
        return await fetch(hass, entity_id), None
    if platform_of(hass, entity_id) == "eufy_security":
        return await _with_eufy_stream(hass, entity_id)
    outcome = await _refresh_blink(hass, entity_id)
    return await fetch(hass, entity_id), outcome


def _held(hass: HomeAssistant) -> dict[str, tuple[float, Picture]]:
    held: dict[str, tuple[float, Picture]] = hass.data.setdefault(_STORE, {})
    now = time.monotonic()
    for image_id in [key for key, (expires, _) in held.items() if expires <= now]:
        del held[image_id]
    return held


def hold(hass: HomeAssistant, picture: Picture) -> str:
    """Keep `picture` for its URL until URL_TTL passes; its id."""
    held = _held(hass)
    while len(held) >= _MAX_HELD:
        del held[next(iter(held))]
    image_id = secrets.token_urlsafe(16)
    held[image_id] = (time.monotonic() + URL_TTL.total_seconds(), picture)
    return image_id


def signed_path(hass: HomeAssistant, image_id: str) -> str | None:
    """The image's path, signed for the calling user - None without HA's
    http component (no URL to serve it at)."""
    if "http" not in hass.config.components:
        return None
    from homeassistant.components.http.auth import async_sign_path

    if not hass.data.get(_VIEW_REGISTERED):
        hass.http.register_view(CameraImageView())
        hass.data[_VIEW_REGISTERED] = True
    return async_sign_path(hass, VIEW_URL.format(image_id=image_id), URL_TTL)


def absolute(hass: HomeAssistant, path: str) -> str | None:
    """`path` on the URL the caller reached HA at, if HA can tell."""
    from homeassistant.helpers.network import NoURLAvailableError, get_url

    try:
        return get_url(hass, require_current_request=True) + path
    except NoURLAvailableError:
        return None


def describe(
    hass: HomeAssistant,
    entity_id: str,
    picture: Picture,
    *,
    inline: bool,
    refreshed: dict[str, Any] | None,
) -> dict[str, Any]:
    """The tool's answer: the entity, how old its picture is, and where to
    fetch it (or the picture itself, with `inline`)."""
    state = hass.states.get(entity_id)
    platform = platform_of(hass, entity_id)
    when, source = taken_at(hass, entity_id, platform)
    if refreshed and refreshed["new_picture"] and platform == "eufy_security":
        when, source = dt_util.utcnow(), "a frame taken just now"
    path = signed_path(hass, hold(hass, picture))
    image: dict[str, Any] = {
        "content_type": "image/jpeg",
        "width": picture.width,
        "height": picture.height,
        "bytes": len(picture.content),
    }
    if path is not None:
        image["url"] = absolute(hass, path)
        image["path"] = path
        image["expires_at"] = (dt_util.utcnow() + URL_TTL).isoformat()
    if inline:
        image["base64"] = base64.b64encode(picture.content).decode()
    answer: dict[str, Any] = {
        "entity_id": entity_id,
        "name": state.name if state else None,
        "integration": platform,
        "state": state.state if state else None,
        "taken_at": when.isoformat() if when else None,
        "age_seconds": (
            int((dt_util.utcnow() - when).total_seconds()) if when else None
        ),
        "taken_at_source": source
        or "unknown - this integration doesn't say when its picture was taken",
        "image": image,
    }
    if refreshed is not None:
        answer["refresh"] = refreshed
    if path is not None:
        answer["how_to_view"] = (
            "MCP here returns text only: download image.url (or image.path on "
            "the Home Assistant URL you use) within 5 minutes, e.g. curl -o "
            "picture.jpg '<url>', and open the file"
        )
    return answer


class CameraImageView(HomeAssistantView):
    """Serves a picture get_camera_image held, at its signed path."""

    url = VIEW_URL
    name = "api:dev_tools:camera_image"
    requires_auth = True

    async def get(self, request: web.Request, image_id: str) -> web.Response:
        """The held picture, or 404 once it expired."""
        held = _held(request.app[KEY_HASS]).get(image_id)
        if held is None:
            return web.Response(status=404)
        return web.Response(
            body=held[1].content,
            content_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )
