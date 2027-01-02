"""Encryption and signature of phone notifications (#3526). Every key here is a published example or made for the test."""
import base64
import traceback

import jwt
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.services import push_messages
from app.services.push_keys import PushKeys

# RFC 8291, section 5 and appendix A.
RFC_CONTENT = b"When I grow up, I want to be a watermelon"
RFC_PHONE_PRIVATE = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"
RFC_PHONE_KEY = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
RFC_PHONE_SECRET = "BTBZMqHH6r4Tts7J_aSIgg"
RFC_SENDER_PRIVATE = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
RFC_SALT = "DGv6ra1nlYgDCS1FRnbzlw"
RFC_BODY = ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
            "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
            "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


def raw(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encoded(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def private_key(text):
    return ec.derive_private_key(int.from_bytes(raw(text)), ec.SECP256R1())


def open_on_the_phone(body, phone_private=RFC_PHONE_PRIVATE):
    """What the phone does, written from the RFC and without the code of the factory."""
    salt, sender_key, encrypted = body[:16], body[21:86], body[86:]
    assert (int.from_bytes(body[16:20]), body[20]) == (4096, 65)

    def derive(secret, salt, info, length):
        return HKDF(hashes.SHA256(), length, salt, info).derive(secret)

    shared = private_key(phone_private).exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender_key))
    secret = derive(shared, raw(RFC_PHONE_SECRET), b"WebPush: info\0" + raw(RFC_PHONE_KEY) + sender_key, 32)
    record = AESGCM(derive(secret, salt, b"Content-Encoding: aes128gcm\0", 16)).decrypt(
        derive(secret, salt, b"Content-Encoding: nonce\0", 12), encrypted, None)
    content, end, padding = record.rpartition(b"\x02")
    assert end and not padding.strip(b"\0")
    return content


def assert_keeps(secrets, error, *more):
    """No secret in the error, in what it carries or in what came before it."""
    shown = ["".join(traceback.format_exception(error)), *more]
    while error is not None:
        shown += [repr(error), repr(vars(error)), repr([getattr(error, name, None) for name in ("doc", "object")])]
        error = error.__cause__ or error.__context__
    for secret in secrets:
        assert not [text for text in shown if secret in text]


def test_the_example_of_rfc_8291():
    phone = push_messages.PhoneKeys.parse(RFC_PHONE_KEY, RFC_PHONE_SECRET)
    body = push_messages._encrypt(RFC_CONTENT + b"\x02", phone, private_key(RFC_SENDER_PRIVATE), raw(RFC_SALT))
    assert encoded(body) == RFC_BODY
    assert open_on_the_phone(body) == RFC_CONTENT


def test_every_message_has_one_size_and_keys_of_its_own():
    phone = push_messages.PhoneKeys.parse(RFC_PHONE_KEY, RFC_PHONE_SECRET)
    contents = [b"", b'{"kind":"test"}', b'{"kind":"test"}', b"x" * push_messages.CONTENT_BYTES]
    bodies = [push_messages.encrypt(content, phone) for content in contents]
    assert [open_on_the_phone(body) for body in bodies] == contents
    assert len({len(body) for body in bodies}) == 1
    assert len({body[:16] for body in bodies}) == len({body[21:86] for body in bodies}) == len(bodies)

    too_long = b"z" * (push_messages.CONTENT_BYTES + 1)
    with pytest.raises(ValueError) as refused:
        push_messages.encrypt(too_long, phone)
    assert_keeps(["zzz", RFC_PHONE_KEY, RFC_PHONE_SECRET], refused.value, repr(phone))


@pytest.mark.parametrize("key, secret", [
    (encoded(raw(RFC_PHONE_KEY)[:-1] + b"\0"), RFC_PHONE_SECRET),  # not on the curve
    (encoded(ec.derive_private_key(7, ec.SECP256R1()).public_key().public_bytes(
        Encoding.X962, PublicFormat.CompressedPoint)), RFC_PHONE_SECRET),
    (RFC_PHONE_KEY[:-4], RFC_PHONE_SECRET), (RFC_PHONE_KEY + "!", RFC_PHONE_SECRET), ("", RFC_PHONE_SECRET),
    (RFC_PHONE_KEY, encoded(b"fifteen-bytes.1")), (RFC_PHONE_KEY, encoded(b"seventeen-bytes.1")),
    (RFC_PHONE_KEY, RFC_PHONE_SECRET + "é"), (RFC_PHONE_KEY, ""),
])
def test_wrong_keys_of_a_phone_are_refused(key, secret):
    with pytest.raises(ValueError) as refused:
        push_messages.PhoneKeys.parse(key, secret)
    assert_keeps([value for value in (key, secret) if value], refused.value)


def test_the_signature_names_only_the_origin():
    keys = PushKeys(private_key(RFC_SENDER_PRIVATE), b"s" * 32)
    header = push_messages.authorization(keys, "https://Push.example:8443/synthetic-topic?up=1", now=1_800_000_000)
    scheme, _, fields = header.partition(" ")
    token, public = (field.partition("=")[2] for field in fields.split(", "))
    assert (scheme, [field.partition("=")[0] for field in fields.split(", ")]) == ("vapid", ["t", "k"])
    assert public == keys.public_key == encoded(private_key(RFC_SENDER_PRIVATE).public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint))
    verifier = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw(public))
    assert jwt.decode(token, verifier, algorithms=["ES256"], options={"verify_aud": False, "verify_exp": False}) == {
        "aud": "https://push.example:8443", "exp": 1_800_000_000 + 12 * 3600,
        "sub": "https://github.com/albiexai/synth-city"}
    for address, origin in (("https://push.example:443/t", "https://push.example"), ("https://[fd12::1]/t", "https://[fd12::1]")):
        token = push_messages.authorization(keys, address, now=1).split("t=")[1].split(",")[0]
        assert jwt.decode(token, options={"verify_signature": False})["aud"] == origin

    for address in ("http://push.example/synthetic-topic", "https:///synthetic-topic", "https://[synthetic-topic",
                    "https://push.example:synthetic-topic/", "https://püsh.example/synthetic-topic"):
        with pytest.raises(ValueError) as refused:
            push_messages.authorization(keys, address, now=1)
        assert_keeps(["synthetic-topic", RFC_SENDER_PRIVATE], refused.value)
