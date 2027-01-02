"""What the factory sends to a push service: an encrypted message and a signature (#3526). Nothing is sent here.

The push service sees the address of the phone, the time and the size. So every message has the same size.
"""
from dataclasses import dataclass, field
from secrets import token_bytes
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.services.push_keys import PushKeys, decode

CONTENT_BYTES = 256  # the longest content, and the size that shorter ones are filled up to
SIGNATURE_SECONDS = 12 * 3600  # RFC 8292 allows 24 hours at most
CONTACT = "https://github.com/albiexai/synth-city"  # the project, and nothing about this factory
_RECORD_BYTES = 4096
_POINT_BYTES, _SECRET_BYTES, _SALT_BYTES = 65, 16, 16
_LAST_RECORD = b"\x02"


@dataclass(frozen=True)
class PhoneKeys:
    """What a phone registers beside its address. Its errors never carry the values."""
    public: ec.EllipticCurvePublicKey = field(repr=False)
    secret: bytes = field(repr=False)

    @classmethod
    def parse(cls, public: str, secret: str) -> "PhoneKeys":
        point, authentication = decode(public), decode(secret)
        if (point is not None and len(point) == _POINT_BYTES
                and authentication is not None and len(authentication) == _SECRET_BYTES):
            try:
                return cls(ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point), authentication)
            except ValueError:  # RFC 8291: a point that is not on the curve could give away a key
                pass
        raise ValueError("The keys of the phone are not valid.")


def encrypt(content: bytes, phone: PhoneKeys) -> bytes:
    """The body of one message (RFC 8291). Only the phone can read it. Each message has a key and a salt of its own."""
    if len(content) > CONTENT_BYTES:
        raise ValueError("The content of a phone notification is too long.")
    record = (content + _LAST_RECORD).ljust(CONTENT_BYTES + len(_LAST_RECORD), b"\0")
    return _encrypt(record, phone, ec.generate_private_key(ec.SECP256R1()), token_bytes(_SALT_BYTES))


def _encrypt(record: bytes, phone: PhoneKeys, sender: ec.EllipticCurvePrivateKey, salt: bytes) -> bytes:
    sender_point, phone_point = _point(sender.public_key()), _point(phone.public)
    shared = _derive(sender.exchange(ec.ECDH(), phone.public), phone.secret,
                     b"WebPush: info\0" + phone_point + sender_point, 32)
    key = _derive(shared, salt, b"Content-Encoding: aes128gcm\0", 16)
    nonce = _derive(shared, salt, b"Content-Encoding: nonce\0", 12)
    header = salt + _RECORD_BYTES.to_bytes(4) + bytes([_POINT_BYTES]) + sender_point
    return header + AESGCM(key).encrypt(nonce, record, None)


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def _derive(secret: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(secret)


def authorization(keys: PushKeys, address: str, *, now: float) -> str:
    """The `Authorization` header for one push address (RFC 8292). It names only the origin, never the path."""
    claims = {"aud": _origin(address), "exp": int(now) + SIGNATURE_SECONDS, "sub": CONTACT}
    return f"vapid t={jwt.encode(claims, keys.signing, algorithm='ES256')}, k={keys.public_key}"


def _origin(address: str) -> str:
    try:
        parts = urlsplit(address)
        host, port = parts.hostname, parts.port
    except ValueError:  # its text can hold a part of the address
        host = None
    if not host or not host.isascii() or parts.scheme != "https":
        raise ValueError("The push address is not valid.")
    return f"https://{f'[{host}]' if ':' in host else host}{f':{port}' if port not in (None, 443) else ''}"
