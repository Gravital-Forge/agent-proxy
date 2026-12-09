import pytest
from agentmail_plugin import settings
from agentmail_plugin.errors import RefusalError

GRANT_ENV = {
    "AGENTMAIL_INBOXES": "agent@agentmail.to",
    "AGENTMAIL_RECIPIENTS": "operator@example.com,*@team.example.test",
}
ADDRESS_PATTERN = (
    r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)
NOT_ADDRESSES = [
    "",
    "plain",
    "a@b",
    "@b.test",
    "a@.test",
    "a@b..test",
    "a@-b.test",
    "a@b-.test",
    "a b@c.test",
    "a@b.test\n",
    "a@b@c.test",
    "x@a.test, y@b.test",
    "Name <y@b.test>",
    "a,b@c.test",
    "a@b.test>",
    "a@é.test",
    f"{'a' * 250}@b.test",
]


def _environ(**changes: str | None) -> dict[str, str]:
    """Return GRANT_ENV with each change applied, a None value removing its key."""
    environ = dict(GRANT_ENV)
    for name, value in changes.items():
        if value is None:
            del environ[name]
        else:
            environ[name] = value
    return environ


def _refusal(environ: dict[str, str]) -> str:
    """Return the reason load refuses environ with."""
    with pytest.raises(RefusalError) as refused:
        settings.load(environ)
    return str(refused.value)


def test_the_address_pattern_is_the_schemas_pattern() -> None:
    """The pattern the input schemas use is the one the settings check."""
    assert settings.ADDRESS_PATTERN == ADDRESS_PATTERN
    assert settings.MAX_ADDRESS_CHARACTERS == 254


@pytest.mark.parametrize(
    "value",
    [
        "a@b.test",
        "Agent@AgentMail.to",
        "first.last+tag@sub.example.co.uk",
        "o'brien@example.com",
        "a_b%c@x-y.example",
        f"{'a' * 64}@{'b' * 63}.test",
    ],
)
def test_is_address_accepts_a_bare_address(value: str) -> None:
    """A bare local@domain address with a dotted domain is an address."""
    assert settings.is_address(value)


@pytest.mark.parametrize("value", NOT_ADDRESSES)
def test_is_address_refuses_anything_else(value: str) -> None:
    """A display name, a list, a second '@', or a malformed part is no address."""
    assert not settings.is_address(value)


def test_is_address_refuses_an_address_over_254_characters() -> None:
    """An address longer than the schema's maxLength is no address."""
    domain = ".".join(["b" * 60] * 3)
    longest = f"{'a' * (254 - len(domain) - 1)}@{domain}"
    assert len(longest) == 254
    assert settings.is_address(longest)
    assert not settings.is_address(f"a{longest}")


def test_load_returns_the_inboxes_and_the_recipients() -> None:
    """A complete grant env loads into one Settings value, lower-cased."""
    loaded = settings.load(
        _environ(
            AGENTMAIL_INBOXES="Agent@AgentMail.to",
            AGENTMAIL_RECIPIENTS="Operator@Example.com,*@Team.Example.test",
        )
    )

    assert loaded == settings.Settings(
        inboxes=frozenset({"agent@agentmail.to"}),
        recipient_addresses=frozenset({"operator@example.com"}),
        recipient_domains=frozenset({"team.example.test"}),
    )


def test_settings_are_frozen() -> None:
    """A loaded Settings value cannot change."""
    loaded = settings.load(GRANT_ENV)

    with pytest.raises(AttributeError):
        loaded.inboxes = frozenset()


def test_load_splits_on_commas_strips_and_drops_empty_entries() -> None:
    """Space around an entry and empty entries between commas do not count."""
    loaded = settings.load(
        _environ(
            AGENTMAIL_INBOXES=" a@x.test ,, b@x.test,",
            AGENTMAIL_RECIPIENTS="\n c@y.test\t,*@z.test , ",
        )
    )

    assert loaded.inboxes == {"a@x.test", "b@x.test"}
    assert loaded.recipient_addresses == {"c@y.test"}
    assert loaded.recipient_domains == {"z.test"}


@pytest.mark.parametrize("value", [None, "", " ", ",", " , ,"])
def test_load_refuses_no_inbox(value: str | None) -> None:
    """An unset setting, or one with no entry left, names no inbox."""
    assert _refusal(_environ(AGENTMAIL_INBOXES=value)) == (
        "AGENTMAIL_INBOXES is not set or names no inbox; the grant's env sets it"
    )


@pytest.mark.parametrize("value", [None, "", " ", ",", " , ,"])
def test_load_refuses_no_recipient(value: str | None) -> None:
    """An unset setting, or one with no entry left, names no recipient."""
    assert _refusal(_environ(AGENTMAIL_RECIPIENTS=value)) == (
        "AGENTMAIL_RECIPIENTS is not set or names no recipient; the grant's env sets it"
    )


@pytest.mark.parametrize(
    "entry",
    ["plain", "a@b", "a b@c.test", "a@b@c.test", "Name <y@b.test>", "*@b.test", "*@"],
)
def test_load_refuses_an_inbox_that_is_not_an_address(entry: str) -> None:
    """An inbox entry that is no address is refused, quoting the entry."""
    assert _refusal(_environ(AGENTMAIL_INBOXES=f"ok@x.test,{entry}")) == (
        f"AGENTMAIL_INBOXES entry '{entry}' is not an address"
    )


@pytest.mark.parametrize(
    "entry",
    [
        "plain",
        "a@b",
        "*@b",
        "*@",
        "*@.test",
        "*@b..test",
        "**@b.test",
        "*@b.test@c.test",
        "x*@b.test",
        "*@é.test",
        "Name <y@b.test>",
    ],
)
def test_load_refuses_a_recipient_that_is_not_an_address_or_domain(entry: str) -> None:
    """A recipient entry that is no address and no *@domain is refused."""
    assert _refusal(_environ(AGENTMAIL_RECIPIENTS=f"ok@x.test,{entry}")) == (
        f"AGENTMAIL_RECIPIENTS entry '{entry}' is not an address or *@<domain>"
    )


def test_a_domain_entry_is_not_an_inbox() -> None:
    """The inboxes take addresses only, so a *@domain entry is refused."""
    assert _refusal(_environ(AGENTMAIL_INBOXES="*@agentmail.to")) == (
        "AGENTMAIL_INBOXES entry '*@agentmail.to' is not an address"
    )


@pytest.mark.parametrize("value", ["agent@agentmail.to", "AGENT@AgentMail.To"])
def test_check_inbox_accepts_a_granted_inbox_in_any_case(value: str) -> None:
    """An inbox equal to an entry, ignoring case, passes."""
    settings.load(GRANT_ENV).check_inbox(value)


def test_check_inbox_refuses_an_inbox_outside_the_grant() -> None:
    """An address that no entry equals is refused, quoting it."""
    with pytest.raises(RefusalError) as refused:
        settings.load(GRANT_ENV).check_inbox("other@agentmail.to")

    assert (
        str(refused.value) == "inbox 'other@agentmail.to' is not in AGENTMAIL_INBOXES"
    )


@pytest.mark.parametrize(
    "value",
    [
        "agent@agentmail.to, other@agentmail.to",
        "Agent <agent@agentmail.to>",
        "agent@agentmail.to\n",
        "agent@agentmail.to@evil.test",
    ],
)
def test_check_inbox_refuses_a_value_that_is_not_an_address(value: str) -> None:
    """A display name, a list, or a second '@' never reaches the comparison."""
    grant = settings.load(_environ(AGENTMAIL_INBOXES="agent@agentmail.to"))

    with pytest.raises(RefusalError) as refused:
        grant.check_inbox(value)

    assert str(refused.value) == f"'{value}' is not an address"


@pytest.mark.parametrize(
    "address",
    ["operator@example.com", "OPERATOR@Example.COM", "anyone@team.example.test"],
)
def test_check_recipient_accepts_an_address_or_a_domain_match(address: str) -> None:
    """A recipient equal to an entry, or at a *@domain entry's domain, passes."""
    settings.load(GRANT_ENV).check_recipient(address)


@pytest.mark.parametrize(
    "address",
    [
        "stranger@example.com",
        "operator@example.com.evil.test",
        "operator@sub.team.example.test",
        "anyone@evil.test",
    ],
)
def test_check_recipient_refuses_an_address_outside_the_grant(address: str) -> None:
    """An address no entry and no *@domain entry covers is refused."""
    with pytest.raises(RefusalError) as refused:
        settings.load(GRANT_ENV).check_recipient(address)

    assert str(refused.value) == f"recipient '{address}' is not in AGENTMAIL_RECIPIENTS"


@pytest.mark.parametrize(
    "value",
    [
        "x@a.test, y@b.test",
        "Name <y@b.test>",
        "a@b.test\n",
        "operator@example.com@team.example.test",
    ],
)
def test_check_recipient_refuses_a_value_that_is_not_an_address(value: str) -> None:
    """A display name, a list, a trailing newline, or a second '@' is refused."""
    grant = settings.load(_environ(AGENTMAIL_RECIPIENTS="*@a.test,*@b.test"))

    with pytest.raises(RefusalError) as refused:
        grant.check_recipient(value)

    assert str(refused.value) == f"'{value}' is not an address"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("agent@agentmail.to", True),
        ("AGENT@AgentMail.to", True),
        ("other@agentmail.to", False),
        ("Agent <agent@agentmail.to>", False),
    ],
)
def test_has_inbox_compares_lower_case_without_refusing(
    value: str, expected: bool
) -> None:
    """has_inbox reports whether an entry equals the value, and never raises."""
    assert settings.load(GRANT_ENV).has_inbox(value) is expected
