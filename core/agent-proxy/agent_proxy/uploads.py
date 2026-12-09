"""Uploads: one-time upload URLs, their files under the state directory, the sweep."""

import contextlib
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, NamedTuple

from agent_proxy.errors import ProxyError

UPLOAD_LIFETIME = timedelta(hours=1)
UPLOAD_SWEEP_INTERVAL = timedelta(minutes=5)
UPLOAD_ID_PATTERN = r"^upl_[A-Za-z0-9_-]{22}$"

_PART_MARKER = ".part-"
_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS uploads (
    upload_id TEXT PRIMARY KEY,
    token_name TEXT NOT NULL,
    scope TEXT NOT NULL,
    secret_sha256 BLOB NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    size INTEGER,
    sha256 TEXT
)
"""

_logger = logging.getLogger(__name__)


class UploadError(ProxyError):
    """An upload request is refused; the message is the refusal text."""


class UploadNotFoundError(UploadError):
    """No live upload answers the request, or the upload holds no file yet."""


class UploadFilledError(UploadError):
    """The upload already holds a file."""


class UploadTooLargeError(UploadError):
    """The upload body passes its size cap."""


@dataclass(frozen=True)
class CreatedUpload:
    upload_id: str
    secret: str
    expires_at: datetime


@dataclass(frozen=True)
class FilledUpload:
    upload_id: str
    size: int
    sha256: str
    expires_at: datetime


class _Record(NamedTuple):
    token_name: str
    scope: str
    secret_sha256: bytes
    expires_at: str
    size: int | None


class UploadStore:
    def __init__(self, state_dir: Path, now: Callable[[], datetime]) -> None:
        """Open uploads.sqlite3 under state_dir, created 0o600, and uploads/, 0o700."""
        self._database = state_dir / "uploads.sqlite3"
        os.close(os.open(self._database, os.O_WRONLY | os.O_CREAT, 0o600))
        self._directory = state_dir / "uploads"
        self._directory.mkdir(exist_ok=True)
        self._directory.chmod(0o700)
        self._now = now
        with self._transaction() as connection:
            connection.execute(_CREATE_TABLE)

    @property
    def directory(self) -> Path:
        """The directory that holds each upload's file."""
        return self._directory

    def create(self, token_name: str, scope: str, max_live: int) -> CreatedUpload:
        """Store a new upload for the token and return its ID, secret, and expiry.

        Raises:
            UploadError: the token already holds max_live unexpired uploads.
            sqlite3.Error: the database cannot be read or written.
        """
        upload_id = "upl_" + secrets.token_urlsafe(16)
        secret = secrets.token_urlsafe(32)
        created_at = self._now()
        expires_at = created_at + UPLOAD_LIFETIME
        with self._transaction() as connection:
            (live,) = connection.execute(
                "SELECT COUNT(*) FROM uploads WHERE token_name = ? AND expires_at > ?",
                (token_name, _format_time(created_at)),
            ).fetchone()
            if live >= max_live:
                raise UploadError(
                    f"token {token_name!r} holds {live} live uploads, and the limit"
                    f" is {max_live}; delete one or wait for one to expire"
                )
            connection.execute(
                "INSERT INTO uploads VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)",
                (
                    upload_id,
                    token_name,
                    scope,
                    _digest(secret),
                    _format_time(created_at),
                    _format_time(expires_at),
                ),
            )
        return CreatedUpload(upload_id, secret, expires_at)

    def open_fill(self, upload_id: str, secret: str, max_bytes: int) -> "UploadWriter":
        """Return a writer that takes the upload's file, at most max_bytes long.

        Raises:
            UploadNotFoundError: the ID fails the pattern, or no live upload
                has it, or the secret is not the upload's.
            UploadFilledError: the upload already holds a file.
            OSError: the temporary file cannot be created.
            sqlite3.Error: the database cannot be read.
        """
        record = self._live_record(upload_id)
        if record is None or not hmac.compare_digest(
            _digest(secret), record.secret_sha256
        ):
            raise UploadNotFoundError(f"no live upload {upload_id!r} takes this URL")
        if record.size is not None:
            raise _filled(upload_id)
        part = self._directory / f"{upload_id}{_PART_MARKER}{secrets.token_hex(8)}"
        file = os.fdopen(os.open(part, _FILE_FLAGS, 0o600), "wb")
        return UploadWriter(
            self,
            upload_id,
            part,
            file,
            max_bytes,
            datetime.fromisoformat(record.expires_at),
        )

    def resolve(self, token_name: str, upload_id: str) -> Path:
        """Return the host path of a filled, unexpired upload the token owns.

        Raises:
            UploadNotFoundError: the ID fails the pattern, or no live upload of
                the token has it, or the upload holds no file yet.
            sqlite3.Error: the database cannot be read.
        """
        record = self._live_record(upload_id)
        if record is None or record.token_name != token_name:
            raise _not_owned(upload_id)
        if record.size is None:
            raise UploadNotFoundError(
                f"upload {upload_id!r} holds no file yet; send the file to its URL"
                " first"
            )
        return self._directory / upload_id

    def delete(self, token_name: str, upload_id: str) -> None:
        """Remove the record and the file of a live upload the token owns.

        Raises:
            UploadNotFoundError: the ID fails the pattern, or no live upload of
                the token has it.
            OSError: the file cannot be removed; the record is already gone.
            sqlite3.Error: the database cannot be read or written.
        """
        if not _is_upload_id(upload_id):
            raise _not_owned(upload_id)
        with self._transaction() as connection:
            deleted = connection.execute(
                "DELETE FROM uploads"
                " WHERE upload_id = ? AND token_name = ? AND expires_at > ?",
                (upload_id, token_name, _format_time(self._now())),
            ).rowcount
        if deleted == 0:
            raise _not_owned(upload_id)
        _remove(self._directory / upload_id)

    def owner(self, upload_id: str) -> tuple[str, str] | None:
        """Return the token name and scope of a live upload, or None.

        Raises:
            sqlite3.Error: the database cannot be read.
        """
        record = self._live_record(upload_id)
        if record is None:
            return None
        return record.token_name, record.scope

    def sweep(self) -> None:
        """Remove every expired upload, then every file with no live upload.

        A temporary file belongs to the upload whose ID precedes its part
        marker, so a live upload's temporary file stays.

        Raises:
            OSError: the uploads directory cannot be listed, or a file cannot
                be removed.
            sqlite3.Error: the database cannot be read or written.
        """
        # Listed before the records are read, so a file of an upload created
        # after the read is never in the list.
        files = list(self._directory.iterdir())
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM uploads WHERE expires_at <= ?",
                (_format_time(self._now()),),
            )
            live = {
                upload_id
                for (upload_id,) in connection.execute("SELECT upload_id FROM uploads")
            }
        for file in files:
            if file.name.partition(_PART_MARKER)[0] not in live:
                _remove(file)

    def sweep_at_start(self) -> None:
        """Sweep, then remove every temporary file, since no writer exists yet.

        Raises:
            OSError: the uploads directory cannot be listed, or a file cannot
                be removed.
            sqlite3.Error: the database cannot be read or written.
        """
        self.sweep()
        for file in self._directory.iterdir():
            if _PART_MARKER in file.name:
                _remove(file)

    def _fill(self, writer: "UploadWriter", size: int, sha256: str) -> FilledUpload:
        """Record the writer's file as the upload's, and move it into place.

        Raises:
            UploadFilledError: the upload holds a file already.
            UploadNotFoundError: the upload is gone or expired, or the
                writer's temporary file is gone.
            OSError: the rename fails; the record stays without a file.
            sqlite3.Error: the database cannot be read or written.
        """
        upload_id = writer.upload_id
        now = _format_time(self._now())
        with self._transaction() as connection:
            updated = connection.execute(
                "UPDATE uploads SET size = ?, sha256 = ?"
                " WHERE upload_id = ? AND expires_at > ? AND size IS NULL",
                (size, sha256, upload_id, now),
            ).rowcount
            if updated == 0:
                raise self._unfillable(connection, upload_id, now)
            try:
                writer.part.replace(self._directory / upload_id)
            except FileNotFoundError as error:
                raise _gone(upload_id) from error
        return FilledUpload(upload_id, size, sha256, writer.expires_at)

    @staticmethod
    def _unfillable(
        connection: sqlite3.Connection, upload_id: str, now: str
    ) -> UploadError:
        """Return the refusal for a fill that updated no row."""
        filled = connection.execute(
            "SELECT 1 FROM uploads"
            " WHERE upload_id = ? AND expires_at > ? AND size IS NOT NULL",
            (upload_id, now),
        ).fetchone()
        return _gone(upload_id) if filled is None else _filled(upload_id)

    def _live_record(self, upload_id: str) -> _Record | None:
        """Return the record of a live upload with a well-formed ID, or None."""
        if not _is_upload_id(upload_id):
            return None
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT token_name, scope, secret_sha256, expires_at, size"
                " FROM uploads WHERE upload_id = ? AND expires_at > ?",
                (upload_id, _format_time(self._now())),
            ).fetchone()
        return None if row is None else _Record(*row)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection inside one BEGIN IMMEDIATE transaction, then close it.

        The transaction commits when the block ends and rolls back when it raises.
        """
        with closing(
            sqlite3.connect(self._database, timeout=5, isolation_level=None)
        ) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")


class UploadWriter:
    """Takes one upload's body into its own temporary file.

    Each method is synchronous, so a caller on an event loop runs it on a
    worker thread.
    """

    def __init__(
        self,
        store: UploadStore,
        upload_id: str,
        part: Path,
        file: BinaryIO,
        max_bytes: int,
        expires_at: datetime,
    ) -> None:
        """Hold the open temporary file at part and the cap on its size."""
        self._store = store
        self.upload_id = upload_id
        self.part = part
        self._file = file
        self._max_bytes = max_bytes
        self.expires_at = expires_at
        self._size = 0
        self._sha256 = hashlib.sha256()

    def write(self, chunk: bytes) -> None:
        """Write, count, and hash chunk.

        Raises:
            UploadTooLargeError: the body passes max_bytes; the temporary file
                is removed.
            OSError: the chunk cannot be written.
        """
        self._size += len(chunk)
        if self._size > self._max_bytes:
            self.abort()
            raise UploadTooLargeError(
                f"the upload body passes the limit of {self._max_bytes} bytes"
            )
        self._file.write(chunk)
        self._sha256.update(chunk)

    def commit(self) -> FilledUpload:
        """Store the body as the upload's file, and return its size and SHA-256.

        The temporary file is removed on every failure.

        Raises:
            UploadFilledError: another writer filled the upload first.
            UploadNotFoundError: the upload expired or was deleted, or its
                temporary file was swept.
            OSError: the file cannot be flushed or moved into place.
            sqlite3.Error: the database cannot be read or written.
        """
        try:
            self._file.close()
            return self._store._fill(self, self._size, self._sha256.hexdigest())
        finally:
            _remove(self.part)

    def abort(self) -> None:
        """Close and remove the temporary file, for a body that ends in an error.

        Raises:
            OSError: the file cannot be closed; it is removed all the same.
        """
        try:
            self._file.close()
        finally:
            _remove(self.part)


def _is_upload_id(upload_id: str) -> bool:
    return re.fullmatch(UPLOAD_ID_PATTERN, upload_id) is not None


def _not_owned(upload_id: str) -> UploadNotFoundError:
    return UploadNotFoundError(
        f"no live upload {upload_id!r} belongs to this token; it may never have"
        " existed, or it expired or was deleted"
    )


def _gone(upload_id: str) -> UploadNotFoundError:
    return UploadNotFoundError(f"upload {upload_id!r} expired or was deleted")


def _filled(upload_id: str) -> UploadFilledError:
    return UploadFilledError(
        f"upload {upload_id!r} already holds a file; its URL takes one file"
    )


def _remove(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def _digest(secret: str) -> bytes:
    return hashlib.sha256(secret.encode()).digest()


def _format_time(moment: datetime) -> str:
    """Return moment as UTC ISO 8601 with microseconds, so the text sorts as time."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


class UploadSweeper:
    """Sweeps the upload store once at start, then on a daemon thread each interval."""

    def __init__(
        self, store: UploadStore, interval: timedelta = UPLOAD_SWEEP_INTERVAL
    ) -> None:
        """Hold the store to sweep and the time between sweeps."""
        self._store = store
        self._interval = interval
        self._stopping = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="upload-sweeper", daemon=True
        )

    def start(self) -> None:
        """Run the start sweep on the caller's thread, then start the thread.

        The start sweep removes every temporary file, so the caller starts the
        sweeper before any writer can exist.
        """
        self._sweep(self._store.sweep_at_start)
        self._thread.start()

    def stop(self) -> None:
        """Wake the thread and wait for it to end."""
        self._stopping.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stopping.wait(self._interval.total_seconds()):
            self._sweep(self._store.sweep)

    @staticmethod
    def _sweep(sweep: Callable[[], None]) -> None:
        try:
            sweep()
        except (OSError, sqlite3.Error) as exc:
            _logger.warning("upload sweep failed: %s", exc)
