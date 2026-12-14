"""The grant's settings: the Bright Data zones an action sends its requests to."""

import re
from collections.abc import Mapping

from brightdata_plugin.errors import RefusalError

SERP_ZONE_ENV_NAME = "BRIGHTDATA_SERP_ZONE"
UNLOCKER_ZONE_ENV_NAME = "BRIGHTDATA_UNLOCKER_ZONE"
ZONE_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
ZONE = re.compile(ZONE_PATTERN)


def serp_zone(environ: Mapping[str, str]) -> str:
    """Return the grant's SERP zone.

    Raises:
        RefusalError: the setting is unset, empty, or not a zone name.
    """
    return _zone(environ, SERP_ZONE_ENV_NAME)


def unlocker_zone(environ: Mapping[str, str]) -> str:
    """Return the grant's Web Unlocker zone.

    Raises:
        RefusalError: the setting is unset, empty, or not a zone name.
    """
    return _zone(environ, UNLOCKER_ZONE_ENV_NAME)


def _zone(environ: Mapping[str, str], name: str) -> str:
    """Return the setting name of environ without the whitespace around it.

    Raises:
        RefusalError: the setting is unset, empty, or not a zone name.
    """
    value = environ.get(name, "").strip()
    if not value:
        raise RefusalError(f"{name} is not set; the grant's env sets it")
    if not ZONE.fullmatch(value):
        raise RefusalError(f"{name} '{value}' is not a zone name")
    return value
