"""The factory's own keys for phone notifications (#3526).

One file holds them: the key that signs messages for the push services (RFC 8292), and the key that encrypts the
registration secrets in the database. It is made at the first use. It is not in `~/.albiex-synth-city`, which the guide
packs as a backup: a restored database must not open the registrations of its past.

Errors never carry a key, a value or the path. They are raised outside the handler of the first error, because that one
can hold the content of the file.
"""
import base64
import errno
import fcntl
import json
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from secrets import token_bytes
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

_FOLDER = (".local", "state", "albiex-synth-city")
_VERSION = 1
_MAX_BYTES = 4096
_NONCE_BYTES = 12
_SEALED = "1."


class PushKeyError(RuntimeError):
    """The key file cannot be used. Its text is safe to show."""

    def __init__(self, problem: str, remedy: str = "Delete it on the factory's computer. Then the factory makes a new "
                                                   "one, and the phones register again.") -> None:
        super().__init__(f"The key file of the phone notifications {problem}. {remedy}")


class SealedValueError(ValueError):
    def __init__(self) -> None:
        super().__init__("This value was not sealed for this place with the present key.")


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def decode(text: str) -> bytes | None:
    """None for everything that is not base64url. The errors of the library can carry the text."""
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except ValueError:
        return None


@dataclass(frozen=True)
class PushKeys:
    signing: ec.EllipticCurvePrivateKey = field(repr=False)
    storage: bytes = field(repr=False)

    @property
    def public_key(self) -> str:
        return encode(self.signing.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))

    def seal(self, value: str, context: str) -> str:
        """Encrypt a value for the database. It opens only with the same context, so name the row and the field."""
        nonce = token_bytes(_NONCE_BYTES)
        return _SEALED + encode(nonce + AESGCM(self.storage).encrypt(nonce, value.encode(), context.encode()))

    def open(self, sealed: str, context: str) -> str:
        data = decode(sealed.removeprefix(_SEALED)) if sealed.startswith(_SEALED) else None
        if data is not None and len(data) > _NONCE_BYTES:
            try:
                return AESGCM(self.storage).decrypt(data[:_NONCE_BYTES], data[_NONCE_BYTES:], context.encode()).decode()
            except InvalidTag:
                pass
        raise SealedValueError


def key_path(factory_id: UUID) -> Path:
    """Two factories of one user have two files."""
    return Path.home().joinpath(*_FOLDER, f"push-{factory_id.hex}.key")


def load_keys(factory_id: UUID) -> PushKeys:
    """Read the keys, or make them when there is no file. It waits for the disk: call it in a thread."""
    path = key_path(factory_id)
    try:
        with _open_folder(path.parent) as folder:
            content = _read(folder, path.name)
            if content is None:
                fcntl.flock(folder, fcntl.LOCK_EX)  # until the folder is closed
                content = _read(folder, path.name)
            if content is None:
                content = _make(folder, path.name)
    except OSError as error:
        refusal = PushKeyError(f"cannot be read or made ({errno.errorcode.get(error.errno, 'unknown')})",
                               "An admin must look at the factory's computer.")
    else:
        if keys := _parse(content):
            return keys
        refusal = PushKeyError("is damaged")
    raise refusal


@contextmanager
def _open_folder(path: Path):
    for place in (path.parent.parent, path.parent, path):
        place.mkdir(mode=0o700, exist_ok=True)
    folder = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(folder)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise PushKeyError("is not private, because others can change its folder. Make the folder private first")
        yield folder
    finally:
        os.close(folder)


def _read(folder: int, name: str) -> bytes | None:
    """The checks are for the file that is open, so nobody can exchange it after them."""
    try:
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(file)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise PushKeyError("is not private")
        return os.read(file, _MAX_BYTES + 1)
    finally:
        os.close(file)


def _make(folder: int, name: str) -> bytes:
    """Only with the lock of the folder. The file gets its name when it is complete and on the disk."""
    signing = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32)
    values = {"version": _VERSION, "signing_key": encode(signing), "storage_key": encode(token_bytes(32))}
    content = json.dumps(values | {"checksum": _checksum(values)}).encode()
    unfinished = f"{name}.new"
    try:
        os.unlink(unfinished, dir_fd=folder)  # left by a crash
    except FileNotFoundError:
        pass
    file = os.open(unfinished, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    with os.fdopen(file, "wb") as stream:
        os.fchmod(file, 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(file)
    os.rename(unfinished, name, src_dir_fd=folder, dst_dir_fd=folder)
    os.fsync(folder)
    return content


def _checksum(values: dict) -> str:
    return sha256(json.dumps([values["version"], values["signing_key"], values["storage_key"]]).encode()).hexdigest()


def _parse(content: bytes) -> PushKeys | None:
    """None: damaged. A wrong key would only show later, as registrations that do not open."""
    try:
        values = json.loads(content)
        if len(content) > _MAX_BYTES or values["version"] != _VERSION or values["checksum"] != _checksum(values):
            return None
        return PushKeys(ec.derive_private_key(int.from_bytes(decode(values["signing_key"])), ec.SECP256R1()),
                        decode(values["storage_key"]))
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
