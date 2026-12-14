from collections.abc import Callable, Mapping

import pytest
from brightdata_plugin import settings
from brightdata_plugin.errors import RefusalError

SERP = "BRIGHTDATA_SERP_ZONE"
UNLOCKER = "BRIGHTDATA_UNLOCKER_ZONE"
BOTH = [
    (settings.serp_zone, SERP),
    (settings.unlocker_zone, UNLOCKER),
]

type Read = Callable[[Mapping[str, str]], str]


def _refusal(read: Read, environ: dict[str, str]) -> str:
    """Return the reason read refuses environ with."""
    with pytest.raises(RefusalError) as refused:
        read(environ)
    return str(refused.value)


def test_the_setting_names_and_the_zone_pattern() -> None:
    """The settings' names and the zone pattern are fixed values."""
    assert settings.SERP_ZONE_ENV_NAME == SERP
    assert settings.UNLOCKER_ZONE_ENV_NAME == UNLOCKER
    assert settings.ZONE_PATTERN == "^[A-Za-z0-9_-]{1,64}$"


@pytest.mark.parametrize(("read", "name"), BOTH)
@pytest.mark.parametrize("zone", ["web_unlocker1", "a", "A-b_9", "z" * 64])
def test_a_zone_name_is_returned(read: Read, name: str, zone: str) -> None:
    """A setting that holds a zone name is returned as it is."""
    assert read({name: zone}) == zone


@pytest.mark.parametrize(("read", "name"), BOTH)
@pytest.mark.parametrize("value", [" serp1\n", "\tserp1 ", "serp1\r\n"])
def test_the_space_around_a_zone_is_stripped(read: Read, name: str, value: str) -> None:
    """A setting stored with space around it is returned without that space."""
    assert read({name: value}) == "serp1"


@pytest.mark.parametrize(("read", "name"), BOTH)
@pytest.mark.parametrize("environ", [{}, {"X": "y"}])
def test_an_unset_zone_is_refused(
    read: Read, name: str, environ: dict[str, str]
) -> None:
    """A setting the grant leaves out is refused, naming the setting."""
    assert _refusal(read, environ) == f"{name} is not set; the grant's env sets it"


@pytest.mark.parametrize(("read", "name"), BOTH)
@pytest.mark.parametrize("value", ["", " ", " \t\n"])
def test_an_empty_zone_is_refused(read: Read, name: str, value: str) -> None:
    """A setting that is empty once stripped is refused as unset."""
    assert (
        _refusal(read, {name: value}) == f"{name} is not set; the grant's env sets it"
    )


@pytest.mark.parametrize(("read", "name"), BOTH)
@pytest.mark.parametrize(
    "value",
    ["a b", "a.b", "a/b", "a,b", "zoné", "z" * 65, "a\nb", "a;b"],
)
def test_a_value_that_is_not_a_zone_name_is_refused(
    read: Read, name: str, value: str
) -> None:
    """A value outside the zone pattern is refused, quoted."""
    assert _refusal(read, {name: value}) == f"{name} '{value}' is not a zone name"


@pytest.mark.parametrize("name", [SERP, UNLOCKER])
def test_each_action_reads_only_its_own_setting(name: str) -> None:
    """The SERP zone ignores the Unlocker setting, and the other way round."""
    other = UNLOCKER if name == SERP else SERP
    read = settings.serp_zone if name == SERP else settings.unlocker_zone

    assert read({name: "mine", other: "not a zone name"}) == "mine"
    assert _refusal(read, {other: "theirs"}) == (
        f"{name} is not set; the grant's env sets it"
    )
