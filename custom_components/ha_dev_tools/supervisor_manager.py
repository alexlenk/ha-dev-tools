"""Home Assistant Supervisor add-on info and logs - HA OS/Supervised only.

The Supervisor is a separate subsystem, only present on Home Assistant OS
and Supervised installs, reached through the `hassio` integration - never
on Core-only installs. Whether this is such an install is decided by HA's
own `is_hassio` (the hassio integration is loaded), not by what hassio
keeps in hass.data: from HA 2026.12 on, its `HassIO` passthrough client
is only created the first time something asks for it
(`handler.get_supervisor_passthrough_client`), so the hass.data key this
used to check stays empty after a restart until e.g. the UI opens an
add-on log - every add-on tool then claimed this wasn't HA OS (#206).

Add-on logs: the typed `aiohasupervisor` client reads them itself from
0.11 on (HA 2026.12+, `addons.addon_logs`). The client HA 2026.10/11
ships (0.6) has no logs method - checked directly - so there this goes
through the lower-level `HassIO` REST wrapper HA's own frontend log
viewer proxies through (`homeassistant/components/hassio/http.py`'s
forwarded `/addons/{slug}/logs` paths), which those versions keep in
hass.data from setup on.

Can't be verified end-to-end in this environment - there's no way to
stand up a real Supervisor in a test sandbox, only under actual HA OS/
Supervised. Tests here check our own logic (the not-available/not-ready
guard, which log path is taken, and the shape built from a client
response) against mocks, not a real round-trip.
"""

from __future__ import annotations

import os
import re
from typing import Any

from aiohasupervisor import SupervisorError
from homeassistant.components.hassio import const as hassio_const
from homeassistant.components.hassio.handler import (
    HassioAPIError,
    get_supervisor_client,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.hassio import is_hassio

# Where HA 2026.10/11 keep the HassIO passthrough client from setup on: a
# HassKey named DATA_COMPONENT (plain DOMAIN, "hassio", in older releases
# and as handler.KEY_SUPERVISOR_PASSTHROUGH_CLIENT from 2026.12 on - where
# it's only filled lazily, see the module docstring). Only read on
# versions whose typed client can't fetch add-on logs itself.
_HASSIO_DATA_KEY = getattr(hassio_const, "DATA_COMPONENT", hassio_const.DOMAIN)


# The Supervisor's own add-on slug format.
_SLUG = re.compile(r"[A-Za-z0-9][-_.A-Za-z0-9]*")


class SupervisorNotAvailableError(Exception):
    """Raised when this isn't a Home Assistant OS/Supervised install."""


class SupervisorNotReadyError(SupervisorNotAvailableError):
    """Raised on HA OS/Supervised while the hassio integration is still starting."""


def _require_supervisor(hass: HomeAssistant) -> None:
    """Raise unless the hassio integration is loaded.

    Checked on every call, never cached. The Supervisor sets the
    SUPERVISOR environment variable for the Core container it runs, and
    hassio refuses to set up without it - so with it set but hassio not
    (yet) loaded, this is HA OS/Supervised still starting up, not a
    Core-only install.
    """
    if is_hassio(hass):
        return
    if os.environ.get("SUPERVISOR"):
        raise SupervisorNotReadyError(
            "Home Assistant's Supervisor integration (hassio) isn't loaded "
            "yet - it is probably still starting. Try again in a minute; if "
            "this persists, check Settings > System > Logs for hassio errors"
        )
    raise SupervisorNotAvailableError(
        "Supervisor isn't available - add-ons only exist on Home "
        "Assistant OS or Supervised installs"
    )


async def list_addons(hass: HomeAssistant) -> list[dict[str, Any]]:
    """List installed add-ons."""
    _require_supervisor(hass)
    client = get_supervisor_client(hass)
    addons = await client.addons.list()
    return [
        {
            "slug": addon.slug,
            "name": addon.name,
            "state": addon.state.value,
            "version": addon.version,
            "version_latest": addon.version_latest,
            "update_available": addon.update_available,
        }
        for addon in addons
    ]


async def get_addon_logs(
    hass: HomeAssistant, slug: str, *, lines: int | None = None
) -> dict[str, Any]:
    """Get an add-on's raw log output (plain text, oldest first - same as HA's own log viewer).

    `lines`, if given, is the number of most recent lines - passed to the
    Supervisor as its `lines` query parameter (without it, the Supervisor
    returns only its own default of the last 100), and trimmed again
    here because the Supervisor returns at least 2.
    """
    _require_supervisor(hass)
    if not _SLUG.fullmatch(slug) or ".." in slug:
        # Interpolated into the Supervisor API path below: a `/` would
        # reach other endpoints under /addons/ with HA core's own token.
        return {"error": f"{slug!r} isn't an add-on slug (list_addons shows them)"}

    addons_client = get_supervisor_client(hass).addons
    addon_logs = getattr(addons_client, "addon_logs", None)
    if addon_logs is not None:
        # aiohasupervisor 0.11+ (HA 2026.12+). LogsOptions is imported
        # here, not at module level: 0.6 (HA 2026.10/11) doesn't have it.
        # The ignore covers type-checking against 0.6, which lacks it.
        from aiohasupervisor.models import (  # type: ignore[attr-defined,unused-ignore]
            LogsOptions,
        )

        try:
            line_iter = await addon_logs(slug, LogsOptions(lines=lines))
            try:
                log_lines = [line async for line in line_iter]
            finally:
                line_iter.close()  # releases the connection on a mid-read error too
        except SupervisorError as err:
            return {"error": str(err) or type(err).__name__}
    else:
        hassio = hass.data.get(_HASSIO_DATA_KEY)
        if hassio is None:
            raise SupervisorNotReadyError(
                "Home Assistant's Supervisor integration (hassio) hasn't "
                "finished starting - try again in a minute"
            )
        try:
            text = await hassio.send_command(
                f"/addons/{slug}/logs",
                method="get",
                return_text=True,
                params=None if lines is None else {"lines": lines},
            )
        except HassioAPIError as err:
            return {"error": str(err)}
        log_lines = text.splitlines()

    if lines is not None:
        log_lines = log_lines[-lines:]
    return {"slug": slug, "lines": log_lines}
