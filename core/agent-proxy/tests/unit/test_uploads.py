import errno
import hashlib
import logging
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO
from unittest import mock

import pytest

from agent_proxy.errors import ProxyError
from agent_proxy.uploads import (
    UPLOAD_ID_PATTERN,
    UPLOAD_LIFETIME,
    UPLOAD_SWEEP_INTERVAL,
    CreatedUpload,
    UploadError,
    UploadFilledError,
    UploadNotFoundError,
    UploadStore,
    UploadSweeper,
    UploadTooLargeError,
)

CREATED_AT = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
AFTER_EXPIRY = CREATED_AT + UPLOAD_LIFETIME
MAX_BYTES = 16
MAX_LIVE = 20
UNKNOWN_ID = "upl_" + "A" * 22
FILE_BYTES = b"report figure"


class Clock:
    """A settable clock the store reads through its now argument."""

    def __init__(self, moment: datetime) -> None:
        """Start the clock at moment."""
        self.moment = moment

    def __call__(self) -> datetime:
        """Return the current moment."""
        return self.moment


@pytest.fixture
def clock() -> Clock:
    """Return a clock stopped at CREATED_AT."""
    return Clock(CREATED_AT)


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> UploadStore:
    """Return a store over a new state directory that reads the fixed clock."""
    return UploadStore(tmp_path, clock)


@pytest.fixture
def uploads_dir(tmp_path: Path, store: UploadStore) -> Path:
    """Return the store's uploads directory."""
    return tmp_path / "uploads"


def _create(store: UploadStore, holder: str = "ci-bot") -> CreatedUpload:
    return store.create(holder, "ci", MAX_LIVE)


def _fill(store: UploadStore, upload: CreatedUpload, data: bytes = FILE_BYTES) -> None:
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(data)
    writer.commit()


def _parts(uploads_dir: Path) -> list[Path]:
    return sorted(uploads_dir.glob("*.part-*"))


def _wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail("condition not met within 5 seconds")
        time.sleep(0.01)


def test_constants_hold_the_lifetime_the_interval_and_the_id_pattern() -> None:
    """Uploads live one hour, the sweep runs every five minutes, IDs are upl_ + 22."""
    assert UPLOAD_LIFETIME == timedelta(hours=1)
    assert UPLOAD_SWEEP_INTERVAL == timedelta(minutes=5)
    assert UPLOAD_ID_PATTERN == r"^upl_[A-Za-z0-9_-]{22}$"


def test_upload_errors_are_proxy_errors_with_one_subclass_per_answer() -> None:
    """Each refusal is an UploadError, itself a ProxyError."""
    assert issubclass(UploadError, ProxyError)
    assert issubclass(UploadNotFoundError, UploadError)
    assert issubclass(UploadFilledError, UploadError)
    assert issubclass(UploadTooLargeError, UploadError)


def test_store_creates_its_database_owner_only(
    tmp_path: Path, store: UploadStore
) -> None:
    """The database file under the state directory has mode 0o600."""
    database = tmp_path / "uploads.sqlite3"

    assert stat.S_IMODE(database.stat().st_mode) == 0o600


def test_store_creates_its_uploads_directory_owner_only(uploads_dir: Path) -> None:
    """The uploads directory has mode 0o700."""
    assert stat.S_IMODE(uploads_dir.stat().st_mode) == 0o700


def test_store_names_its_uploads_directory(
    store: UploadStore, uploads_dir: Path
) -> None:
    """The store's directory is uploads/ under the state directory."""
    assert store.directory == uploads_dir


def test_store_narrows_an_existing_uploads_directory(
    tmp_path: Path, clock: Clock
) -> None:
    """An uploads directory left wider than 0o700 is narrowed on open."""
    (tmp_path / "uploads").mkdir(mode=0o755)

    UploadStore(tmp_path, clock)

    assert stat.S_IMODE((tmp_path / "uploads").stat().st_mode) == 0o700


def test_uploads_survive_a_reopened_store(tmp_path: Path, clock: Clock) -> None:
    """A store opened again over the state directory resolves an earlier upload."""
    first = UploadStore(tmp_path, clock)
    upload = _create(first)
    _fill(first, upload)

    second = UploadStore(tmp_path, clock)

    assert second.resolve("ci-bot", upload.upload_id).read_bytes() == FILE_BYTES


def test_create_returns_an_id_a_secret_and_an_expiry(store: UploadStore) -> None:
    """The ID matches the pattern, the secret is 43 characters, expiry is +1 hour."""
    upload = _create(store)

    assert re.fullmatch(UPLOAD_ID_PATTERN, upload.upload_id)
    assert len(upload.secret) == 43
    assert upload.expires_at == CREATED_AT + UPLOAD_LIFETIME


def test_create_returns_a_fresh_id_and_secret_each_time(store: UploadStore) -> None:
    """Two creates share neither ID nor secret."""
    first = _create(store)
    second = _create(store)

    assert first.upload_id != second.upload_id
    assert first.secret != second.secret


def test_create_refuses_a_token_at_its_live_limit(store: UploadStore) -> None:
    """A token holding max_live uploads is refused, with its name and the limit."""
    store.create("ci-bot", "ci", 2)
    store.create("ci-bot", "ci", 2)

    with pytest.raises(UploadError) as raised:
        store.create("ci-bot", "ci", 2)

    assert type(raised.value) is UploadError
    assert "'ci-bot'" in str(raised.value)
    assert "2" in str(raised.value)


def test_create_counts_filled_uploads_against_the_limit(store: UploadStore) -> None:
    """A filled upload holds its slot as an empty one does."""
    upload = store.create("ci-bot", "ci", 1)
    _fill(store, upload)

    with pytest.raises(UploadError):
        store.create("ci-bot", "ci", 1)


def test_create_counts_only_the_token_s_own_uploads(store: UploadStore) -> None:
    """Another token's uploads take none of this token's slots."""
    store.create("other-bot", "ci", 1)

    store.create("ci-bot", "ci", 1)


def test_create_frees_a_slot_on_expiry(store: UploadStore, clock: Clock) -> None:
    """An expired upload no longer counts, even before the sweep removes it."""
    store.create("ci-bot", "ci", 1)
    clock.moment = AFTER_EXPIRY

    store.create("ci-bot", "ci", 1)


def test_create_frees_a_slot_on_delete(store: UploadStore) -> None:
    """A deleted upload no longer counts."""
    upload = store.create("ci-bot", "ci", 1)
    store.delete("ci-bot", upload.upload_id)

    store.create("ci-bot", "ci", 1)


def test_create_counts_under_the_write_lock(tmp_path: Path, store: UploadStore) -> None:
    """The count waits for a writer, so it never reads a slot another create took.

    The holder frees the only slot inside an open write transaction. A count
    taken before the write lock would see the slot held and refuse at once; a
    count under the lock waits, then sees the slot free.
    """
    store.create("ci-bot", "ci", 1)
    outcome: list[object] = []
    with closing(
        sqlite3.connect(tmp_path / "uploads.sqlite3", isolation_level=None)
    ) as holder:
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("DELETE FROM uploads")
        creating = threading.Thread(
            target=lambda: outcome.append(store.create("ci-bot", "ci", 1))
        )
        creating.start()
        time.sleep(0.2)
        waited = creating.is_alive()
        holder.execute("COMMIT")
    creating.join()

    assert waited
    assert isinstance(outcome[0], CreatedUpload)


def test_concurrent_creates_never_pass_the_limit(store: UploadStore) -> None:
    """Of eight creates at once against a limit of three, exactly three succeed."""
    barrier = threading.Barrier(8)

    def create() -> bool:
        barrier.wait()
        try:
            store.create("ci-bot", "ci", 3)
        except UploadError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: create(), range(8)))

    assert results.count(True) == 3


@pytest.mark.parametrize(
    "upload_id", ["upl_short", "upl_" + "A" * 22 + "\n", "../tokens.sqlite3", ""]
)
def test_open_fill_refuses_an_id_that_fails_the_pattern(
    store: UploadStore, upload_id: str
) -> None:
    """An ID outside the pattern is not found."""
    with pytest.raises(UploadNotFoundError):
        store.open_fill(upload_id, "secret", MAX_BYTES)


def test_open_fill_refuses_an_unknown_id(store: UploadStore) -> None:
    """An ID with no record is not found."""
    with pytest.raises(UploadNotFoundError):
        store.open_fill(UNKNOWN_ID, "secret", MAX_BYTES)


def test_open_fill_refuses_a_wrong_secret(store: UploadStore) -> None:
    """A known ID with another secret is not found."""
    upload = _create(store)

    with pytest.raises(UploadNotFoundError):
        store.open_fill(upload.upload_id, upload.secret + "x", MAX_BYTES)


def test_open_fill_refuses_an_expired_upload(store: UploadStore, clock: Clock) -> None:
    """An upload at its expiry is not found."""
    upload = _create(store)
    clock.moment = AFTER_EXPIRY

    with pytest.raises(UploadNotFoundError):
        store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)


def test_open_fill_refuses_a_deleted_upload(store: UploadStore) -> None:
    """A deleted upload is not found."""
    upload = _create(store)
    store.delete("ci-bot", upload.upload_id)

    with pytest.raises(UploadNotFoundError):
        store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)


def test_open_fill_refuses_an_upload_that_holds_a_file(store: UploadStore) -> None:
    """A second fill of a filled upload is refused as filled, naming the upload."""
    upload = _create(store)
    _fill(store, upload)

    with pytest.raises(UploadFilledError, match=upload.upload_id):
        store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)


def test_open_fill_opens_a_temporary_file_per_writer(
    store: UploadStore, uploads_dir: Path
) -> None:
    """Each writer has its own <upload_id>.part-<hex> file in the uploads directory."""
    upload = _create(store)

    writers = [
        store.open_fill(upload.upload_id, upload.secret, MAX_BYTES) for _ in range(2)
    ]

    parts = _parts(uploads_dir)
    for writer in writers:
        writer.abort()
    assert len(parts) == 2
    for part in parts:
        assert re.fullmatch(
            re.escape(upload.upload_id) + r"\.part-[0-9a-f]+", part.name
        )
    assert _parts(uploads_dir) == []


def test_open_fill_creates_the_temporary_file_owner_only(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A temporary file has mode 0o600."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)

    (part,) = _parts(uploads_dir)
    mode = stat.S_IMODE(part.stat().st_mode)
    writer.abort()

    assert mode == 0o600


def test_commit_stores_the_file_and_reports_its_size_and_digest(
    store: UploadStore, uploads_dir: Path
) -> None:
    """The chunks land at uploads/<upload_id>, and no temporary file remains."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"report ")
    writer.write(b"figure")

    filled = writer.commit()

    assert filled.upload_id == upload.upload_id
    assert filled.size == len(b"report figure")
    assert filled.sha256 == hashlib.sha256(b"report figure").hexdigest()
    assert filled.expires_at == upload.expires_at
    assert (uploads_dir / upload.upload_id).read_bytes() == b"report figure"
    assert _parts(uploads_dir) == []


def test_commit_takes_a_body_of_exactly_max_bytes(store: UploadStore) -> None:
    """A body at the cap is not over it."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"x" * MAX_BYTES)

    assert writer.commit().size == MAX_BYTES


def test_commit_takes_an_empty_body(store: UploadStore) -> None:
    """A body with no bytes stores an empty file."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)

    filled = writer.commit()

    assert filled.size == 0
    assert filled.sha256 == hashlib.sha256(b"").hexdigest()


def test_write_past_the_cap_leaves_no_partial_file(
    store: UploadStore, uploads_dir: Path
) -> None:
    """The chunk that passes the cap is refused, and the temporary file is gone."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"x" * (MAX_BYTES - 1))

    with pytest.raises(UploadTooLargeError, match=str(MAX_BYTES)):
        writer.write(b"xx")

    assert list(uploads_dir.iterdir()) == []


def test_write_past_the_cap_leaves_the_upload_without_a_file(
    store: UploadStore,
) -> None:
    """After a body over the cap, the upload still takes a fill."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    with pytest.raises(UploadTooLargeError):
        writer.write(b"x" * (MAX_BYTES + 1))

    _fill(store, upload)

    assert store.resolve("ci-bot", upload.upload_id).read_bytes() == FILE_BYTES


def test_abort_removes_the_temporary_file(
    store: UploadStore, uploads_dir: Path
) -> None:
    """An aborted body leaves nothing in the uploads directory, and no file."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"half")

    writer.abort()

    assert list(uploads_dir.iterdir()) == []
    with pytest.raises(UploadNotFoundError, match="no file yet"):
        store.resolve("ci-bot", upload.upload_id)


def test_second_commit_leaves_the_first_file_and_record_intact(
    store: UploadStore, uploads_dir: Path
) -> None:
    """Of two writers on one upload, the second to commit is refused as filled."""
    upload = _create(store)
    first = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    second = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    first.write(b"first")
    second.write(b"second")
    filled = first.commit()

    with pytest.raises(UploadFilledError):
        second.commit()

    assert store.resolve("ci-bot", upload.upload_id).read_bytes() == b"first"
    assert filled.sha256 == hashlib.sha256(b"first").hexdigest()
    assert _parts(uploads_dir) == []


def test_commit_after_expiry_is_not_found(
    store: UploadStore, uploads_dir: Path, clock: Clock
) -> None:
    """A body that ends after expiry stores nothing and removes its own file."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"late")
    clock.moment = AFTER_EXPIRY

    with pytest.raises(UploadNotFoundError):
        writer.commit()

    assert list(uploads_dir.iterdir()) == []


def test_commit_after_delete_is_not_found(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A body that ends after its upload is deleted stores nothing."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"orphan")
    store.delete("ci-bot", upload.upload_id)

    with pytest.raises(UploadNotFoundError):
        writer.commit()

    assert list(uploads_dir.iterdir()) == []


def test_commit_after_the_sweep_removed_its_file_is_not_found(
    store: UploadStore, uploads_dir: Path, clock: Clock
) -> None:
    """The sweep removes an expired upload's temporary file; the commit then fails."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"swept")
    clock.moment = AFTER_EXPIRY
    store.sweep()

    with pytest.raises(UploadNotFoundError):
        writer.commit()

    assert list(uploads_dir.iterdir()) == []


def test_commit_whose_temporary_file_is_gone_rolls_back(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A rename that finds no temporary file leaves the upload without a file."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"gone")
    for part in _parts(uploads_dir):
        part.unlink()

    with pytest.raises(UploadNotFoundError):
        writer.commit()

    with pytest.raises(UploadNotFoundError, match="no file yet"):
        store.resolve("ci-bot", upload.upload_id)


def test_commit_whose_rename_fails_rolls_back(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A rename error passes out, the record stays unfilled, and no file remains."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"denied")

    with (
        mock.patch.object(Path, "replace", side_effect=PermissionError),
        pytest.raises(PermissionError),
    ):
        writer.commit()

    assert list(uploads_dir.iterdir()) == []
    _fill(store, upload)


class _FullDiskFile:
    """A file whose close flushes and closes, then fails as a full disk does."""

    def __init__(self, file: BinaryIO) -> None:
        """Wrap file."""
        self._file = file

    def write(self, chunk: bytes) -> int:
        """Write chunk to the wrapped file."""
        return self._file.write(chunk)

    def close(self) -> None:
        """Close the wrapped file, then raise ENOSPC."""
        self._file.close()
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def test_commit_whose_final_flush_fails_leaves_no_file(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A close error passes out, no temporary file remains, the upload stays empty."""
    upload = _create(store)
    real_fdopen = os.fdopen
    with mock.patch("os.fdopen", lambda fd, mode: _FullDiskFile(real_fdopen(fd, mode))):
        writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"no room")

    with pytest.raises(OSError, match="No space"):
        writer.commit()

    assert list(uploads_dir.iterdir()) == []
    _fill(store, upload)


def test_abort_whose_close_fails_still_removes_the_temporary_file(
    store: UploadStore, uploads_dir: Path
) -> None:
    """The close error passes out, and no temporary file remains."""
    upload = _create(store)
    real_fdopen = os.fdopen
    with mock.patch("os.fdopen", lambda fd, mode: _FullDiskFile(real_fdopen(fd, mode))):
        writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"no room")

    with pytest.raises(OSError, match="No space"):
        writer.abort()

    assert list(uploads_dir.iterdir()) == []


def test_resolve_returns_the_host_path_of_a_filled_upload(
    store: UploadStore, uploads_dir: Path
) -> None:
    """The path is uploads/<upload_id> under the state directory."""
    upload = _create(store)
    _fill(store, upload)

    assert store.resolve("ci-bot", upload.upload_id) == uploads_dir / upload.upload_id


def _unresolvable(store: UploadStore, clock: Clock) -> dict[str, str]:
    """Return an ID of each kind resolve refuses with the shared message."""
    foreign = _create(store, "other-bot")
    _fill(store, foreign)
    expired = _create(store)
    _fill(store, expired)
    clock.moment = AFTER_EXPIRY
    return {
        "pattern": "../uploads.sqlite3",
        "unknown": UNKNOWN_ID,
        "foreign": foreign.upload_id,
        "expired": expired.upload_id,
    }


def test_resolve_refuses_each_unusable_id_with_one_message(
    store: UploadStore, clock: Clock
) -> None:
    """A bad pattern, an unknown ID, another token's, an expired one: same refusal."""
    messages = set()
    for upload_id in _unresolvable(store, clock).values():
        with pytest.raises(UploadNotFoundError) as raised:
            store.resolve("ci-bot", upload_id)
        messages.add(str(raised.value).replace(repr(upload_id), "<id>"))

    assert len(messages) == 1


def test_resolve_refuses_an_upload_with_no_file_yet(store: UploadStore) -> None:
    """An unfilled upload is refused with its own message, naming the upload."""
    upload = _create(store)

    with pytest.raises(UploadNotFoundError, match="no file yet") as raised:
        store.resolve("ci-bot", upload.upload_id)

    assert upload.upload_id in str(raised.value)


def test_delete_removes_the_record_and_the_file(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A deleted upload no longer resolves, and its file is gone."""
    upload = _create(store)
    _fill(store, upload)

    store.delete("ci-bot", upload.upload_id)

    assert list(uploads_dir.iterdir()) == []
    with pytest.raises(UploadNotFoundError):
        store.resolve("ci-bot", upload.upload_id)


def test_delete_removes_an_upload_with_no_file(store: UploadStore) -> None:
    """An upload never filled deletes too."""
    upload = _create(store)

    store.delete("ci-bot", upload.upload_id)

    assert store.owner(upload.upload_id) is None


def test_delete_refuses_another_token_s_upload_and_keeps_it(
    store: UploadStore,
) -> None:
    """Another token's upload is not found, and it still resolves for its owner."""
    upload = _create(store, "other-bot")
    _fill(store, upload)

    with pytest.raises(UploadNotFoundError) as foreign:
        store.delete("ci-bot", upload.upload_id)
    with pytest.raises(UploadNotFoundError) as unknown:
        store.delete("ci-bot", UNKNOWN_ID)

    assert str(foreign.value).replace(upload.upload_id, "<id>") == str(
        unknown.value
    ).replace(UNKNOWN_ID, "<id>")
    assert store.resolve("other-bot", upload.upload_id).read_bytes() == FILE_BYTES


@pytest.mark.parametrize("upload_id", [UNKNOWN_ID, "../uploads.sqlite3"])
def test_delete_refuses_an_unknown_or_malformed_id(
    store: UploadStore, upload_id: str
) -> None:
    """An ID with no record, or outside the pattern, is not found."""
    with pytest.raises(UploadNotFoundError):
        store.delete("ci-bot", upload_id)


def test_delete_refuses_an_expired_upload(store: UploadStore, clock: Clock) -> None:
    """An expired upload is gone to its owner, as resolve treats it."""
    upload = _create(store)
    clock.moment = AFTER_EXPIRY

    with pytest.raises(UploadNotFoundError):
        store.delete("ci-bot", upload.upload_id)


def test_owner_returns_the_token_name_and_scope(store: UploadStore) -> None:
    """A live record's owner is the creating token's name and scope."""
    upload = store.create("ci-bot", "deploy", MAX_LIVE)

    assert store.owner(upload.upload_id) == ("ci-bot", "deploy")


def test_owner_is_none_for_an_expired_upload(store: UploadStore, clock: Clock) -> None:
    """An expired record has no owner."""
    upload = _create(store)
    clock.moment = AFTER_EXPIRY

    assert store.owner(upload.upload_id) is None


@pytest.mark.parametrize("upload_id", [UNKNOWN_ID, "../uploads.sqlite3"])
def test_owner_is_none_for_an_unknown_or_malformed_id(
    store: UploadStore, upload_id: str
) -> None:
    """An ID with no record, or outside the pattern, has no owner."""
    assert store.owner(upload_id) is None


def test_sweep_removes_an_expired_upload_and_its_file(
    store: UploadStore, uploads_dir: Path, clock: Clock
) -> None:
    """An expired record and its file are both gone after a sweep."""
    upload = _create(store)
    _fill(store, upload)
    clock.moment = AFTER_EXPIRY

    store.sweep()

    assert list(uploads_dir.iterdir()) == []
    clock.moment = CREATED_AT
    assert store.owner(upload.upload_id) is None


def test_sweep_keeps_a_live_upload_and_its_file(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A filled upload before its expiry survives the sweep."""
    upload = _create(store)
    _fill(store, upload)

    store.sweep()

    assert store.resolve("ci-bot", upload.upload_id).read_bytes() == FILE_BYTES


def test_sweep_removes_a_file_with_no_record(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A file whose upload has no record is removed."""
    (uploads_dir / UNKNOWN_ID).write_bytes(b"stray")

    store.sweep()

    assert list(uploads_dir.iterdir()) == []


def test_sweep_keeps_a_live_upload_s_temporary_file(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A PUT may be writing a live upload's temporary file, so it stays."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"in flight")

    store.sweep()

    assert len(_parts(uploads_dir)) == 1
    assert writer.commit().size == len(b"in flight")


def test_sweep_removes_a_temporary_file_with_no_live_record(
    store: UploadStore, uploads_dir: Path
) -> None:
    """A temporary file is judged by the ID before .part-, and removed without one."""
    (uploads_dir / f"{UNKNOWN_ID}.part-0123abcd").write_bytes(b"stray")

    store.sweep()

    assert list(uploads_dir.iterdir()) == []


def test_sweep_at_start_removes_every_temporary_file(
    store: UploadStore, uploads_dir: Path
) -> None:
    """Before the instance serves no writer exists, so a live upload's part goes."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"cut off")

    store.sweep_at_start()

    writer.abort()
    assert _parts(uploads_dir) == []


def test_sweep_at_start_sweeps_expired_uploads_and_keeps_live_files(
    store: UploadStore, uploads_dir: Path, clock: Clock
) -> None:
    """The start sweep removes what sweep removes, and keeps a live upload's file."""
    expired = _create(store)
    _fill(store, expired)
    clock.moment = CREATED_AT + timedelta(minutes=30)
    live = _create(store)
    _fill(store, live)
    clock.moment = AFTER_EXPIRY

    store.sweep_at_start()

    assert [path.name for path in uploads_dir.iterdir()] == [live.upload_id]


class FakeStore:
    """A store that records each sweep, and raises error from each when set."""

    def __init__(self, error: Exception | None = None) -> None:
        """Start with no sweeps recorded."""
        self.sweeps: list[str] = []
        self.error = error

    def sweep(self) -> None:
        """Record a sweep."""
        self._record("sweep")

    def sweep_at_start(self) -> None:
        """Record a start sweep."""
        self._record("sweep_at_start")

    def _record(self, kind: str) -> None:
        self.sweeps.append(kind)
        if self.error is not None:
            raise self.error


def test_upload_sweeper_start_runs_the_start_sweep_before_it_returns() -> None:
    """The start sweep runs on the caller's thread; the thread waits an interval."""
    store = FakeStore()
    sweeper = UploadSweeper(store)

    sweeper.start()
    try:
        sweeps_at_return = list(store.sweeps)
    finally:
        sweeper.stop()

    assert sweeps_at_return == ["sweep_at_start"]
    assert store.sweeps == ["sweep_at_start"]


def test_upload_sweeper_sweeps_at_start_then_each_interval() -> None:
    """The first sweep is the start sweep; each later one is a plain sweep."""
    store = FakeStore()
    sweeper = UploadSweeper(store, interval=timedelta(milliseconds=10))

    sweeper.start()
    try:
        _wait_until(lambda: len(store.sweeps) >= 3)
    finally:
        sweeper.stop()

    assert store.sweeps[0] == "sweep_at_start"
    assert set(store.sweeps[1:]) == {"sweep"}


def test_upload_sweeper_stop_wakes_and_joins_the_thread() -> None:
    """stop() returns without waiting out the five-minute interval."""
    store = FakeStore()
    threads_before = set(threading.enumerate())
    sweeper = UploadSweeper(store)
    sweeper.start()

    started = time.monotonic()
    sweeper.stop()

    assert time.monotonic() - started < 5
    assert set(threading.enumerate()) - threads_before == set()


@pytest.mark.parametrize(
    "error", [OSError("uploads gone"), sqlite3.OperationalError("database locked")]
)
def test_upload_sweeper_logs_a_failed_sweep_and_keeps_running(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """A sweep that raises OSError or sqlite3.Error is a warning, and sweeps go on.

    A failed start sweep is a warning too, and the thread still starts.
    """
    store = FakeStore(error)
    caplog.set_level(logging.WARNING, logger="agent_proxy.uploads")
    sweeper = UploadSweeper(store, interval=timedelta(milliseconds=10))

    sweeper.start()
    try:
        _wait_until(lambda: len(store.sweeps) >= 3)
    finally:
        sweeper.stop()

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert len(warnings) >= 3
    assert all(str(error) in warning for warning in warnings)


def test_upload_sweeper_sweeps_a_real_store_before_start_returns(
    store: UploadStore, uploads_dir: Path
) -> None:
    """Over a real store, start removes a temporary file left from before."""
    upload = _create(store)
    writer = store.open_fill(upload.upload_id, upload.secret, MAX_BYTES)
    writer.write(b"cut off")
    sweeper = UploadSweeper(store)

    sweeper.start()
    try:
        parts_at_return = _parts(uploads_dir)
    finally:
        sweeper.stop()
        writer.abort()

    assert parts_at_return == []
