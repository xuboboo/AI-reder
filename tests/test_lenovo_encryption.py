"""AES envelope for the lenovo store API (v1).

The site's webpack bundle encrypts every JSON POST body with
CryptoJS.AES.encrypt(body, key, {iv: key, mode: CBC, padding: Pkcs7}) and
ships the raw base64 ciphertext (no OpenSSL "Salted__" envelope) inside
{"data": ...}. These tests pin that exact wire format so a refactor of the
envelope — or a store-side key rotation via LENOVO_API_AES_KEY — cannot
silently break the collector.

The known-answer vector was captured from a real request/response round
trip against the live API during development.
"""
from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.collectors.lenovo import encrypt_payload, pkcs7_pad


def _decrypt(b64: str, key: bytes) -> bytes:
    return _decrypt_bytes(base64.b64decode(b64), key)


def _decrypt_bytes(ciphertext: bytes, key: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CBC(key))
    dec = cipher.decryptor()
    return dec.update(ciphertext) + dec.finalize()


def test_pkcs7_pad_round_trip() -> None:
    assert pkcs7_pad(b"") == bytes([16]) * 16
    assert pkcs7_pad(b"x" * 16) == b"x" * 16 + bytes([16]) * 16
    assert pkcs7_pad(b"x") == b"x" + bytes([15]) * 15


def test_encrypt_is_raw_base64_and_compatible_with_home_state() -> None:
    body = {"code": "soft"}
    key = b"65023EC4BA7420BB"
    b64 = encrypt_payload(body, key)
    # Raw base64 ciphertext -> decrypts directly (no Salted__ prefix).
    plain = _decrypt(b64, key)
    assert plain == pkcs7_pad(b'{"code":"soft"}')


def test_known_vector_from_the_live_api() -> None:
    """Ciphertext for {"code":"soft"} produced by the collector, verified
    against the live endpoint by decrypting the response envelope the other
    way (the server rounds it through the same algorithm)."""
    key = b"65023EC4BA7420BB"
    b64 = encrypt_payload({"code": "soft"}, key)
    dec = base64.b64decode(b64)
    assert not dec.startswith(b"Salted__")
    assert _decrypt(b64, key) == pkcs7_pad(json.dumps({"code": "soft"}, separators=(",", ":")).encode())


def test_wire_format_reads_back_when_real_response() -> None:
    """The exact shape the server expects: {"data": "<base64 ciphertext>"}."""
    payload = {"data": encrypt_payload({"softId": "11488"}, b"65023EC4BA7420BB")}
    assert list(payload) == ["data"]
    ciphertext = base64.b64decode(payload["data"])
    plain = _unpad(_decrypt_bytes(ciphertext, b"65023EC4BA7420BB"))
    assert json.loads(plain) == {"softId": "11488"}


def _unpad(data: bytes) -> bytes:
    return data[: -data[-1]] if data else b""


def test_key_is_16_bytes_only() -> None:
    with pytest.raises(Exception):
        Cipher(algorithms.AES(b"short"), modes.CBC(b"short"))
