"""The grant's settings: the inboxes a scope may use and the addresses it may mail."""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from agentmail_plugin.errors import RefusalError

INBOXES_ENV_NAME = "AGENTMAIL_INBOXES"
RECIPIENTS_ENV_NAME = "AGENTMAIL_RECIPIENTS"
MAX_ADDRESS_CHARACTERS = 254
LOCAL_PART = r"[A-Za-z0-9._%+'-]+"
DOMAIN_PART = (
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
)
# The input schemas use this string, anchored. A match here is fullmatch, which
# unlike the schema's search refuses a trailing newline.
ADDRESS_PATTERN = f"^{LOCAL_PART}@{DOMAIN_PART}$"
ADDRESS = re.compile(ADDRESS_PATTERN)
DOMAIN = re.compile(DOMAIN_PART)
DOMAIN_ENTRY_PREFIX = "*@"


@dataclass(frozen=True)
class Settings:
    inboxes: frozenset[str]
    recipient_addresses: frozenset[str]
    recipient_domains: frozenset[str]

    def check_inbox(self, inbox: str) -> None:
        """Return when inbox is one of the grant's inboxes, ignoring case.

        Raises:
            RefusalError: inbox is not an address, or is not in the grant.
        """
        _require_address(inbox)
        if inbox.lower() not in self.inboxes:
            raise RefusalError(f"inbox '{inbox}' is not in {INBOXES_ENV_NAME}")

    def check_recipient(self, address: str) -> None:
        """Return when address is a grant recipient, ignoring case.

        An address is a recipient when an entry equals it, or a *@domain entry
        names its domain.

        Raises:
            RefusalError: address is not an address, or is not in the grant.
        """
        _require_address(address)
        lowered = address.lower()
        if (
            lowered not in self.recipient_addresses
            and lowered.rpartition("@")[2] not in self.recipient_domains
        ):
            raise RefusalError(f"recipient '{address}' is not in {RECIPIENTS_ENV_NAME}")

    def has_inbox(self, value: str) -> bool:
        """Return whether an inbox entry equals value, ignoring case."""
        return value.lower() in self.inboxes


def is_address(value: str) -> bool:
    """Return whether value is one bare address the input schemas admit."""
    return len(value) <= MAX_ADDRESS_CHARACTERS and bool(ADDRESS.fullmatch(value))


def load(environ: Mapping[str, str]) -> Settings:
    """Return the grant's settings that environ holds, lower-cased.

    Raises:
        RefusalError: a setting names no entry, or an entry is malformed.
    """
    inboxes = _entries(environ, INBOXES_ENV_NAME, "inbox")
    for entry in inboxes:
        if not is_address(entry):
            raise RefusalError(f"{INBOXES_ENV_NAME} entry '{entry}' is not an address")
    recipients = _entries(environ, RECIPIENTS_ENV_NAME, "recipient")
    for entry in recipients:
        if not _is_recipient_entry(entry):
            raise RefusalError(
                f"{RECIPIENTS_ENV_NAME} entry '{entry}' is not an address or *@<domain>"
            )
    domains = [
        entry.removeprefix(DOMAIN_ENTRY_PREFIX)
        for entry in recipients
        if entry.startswith(DOMAIN_ENTRY_PREFIX)
    ]
    addresses = [
        entry for entry in recipients if not entry.startswith(DOMAIN_ENTRY_PREFIX)
    ]
    return Settings(
        inboxes=frozenset(entry.lower() for entry in inboxes),
        recipient_addresses=frozenset(entry.lower() for entry in addresses),
        recipient_domains=frozenset(domain.lower() for domain in domains),
    )


def _entries(environ: Mapping[str, str], name: str, noun: str) -> list[str]:
    """Return the stripped, non-empty comma-separated entries of the setting name.

    Raises:
        RefusalError: the setting is unset or holds no entry.
    """
    entries = [entry.strip() for entry in environ.get(name, "").split(",")]
    named = [entry for entry in entries if entry]
    if not named:
        raise RefusalError(
            f"{name} is not set or names no {noun}; the grant's env sets it"
        )
    return named


def _is_recipient_entry(entry: str) -> bool:
    """Return whether entry is an address or a *@domain entry."""
    if entry.startswith(DOMAIN_ENTRY_PREFIX):
        return bool(DOMAIN.fullmatch(entry.removeprefix(DOMAIN_ENTRY_PREFIX)))
    return is_address(entry)


def _require_address(value: str) -> None:
    """Return when value is an address.

    Raises:
        RefusalError: value is not an address.
    """
    if not is_address(value):
        raise RefusalError(f"'{value}' is not an address")
