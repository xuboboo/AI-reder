from types import SimpleNamespace

from app.config import Settings
from app.models import UserRole
from app.security import (
    create_access_token,
    decode_access_token,
    decrypt_secret,
    encrypt_secret,
    hash_api_key,
    hash_password,
    verify_password,
)


def test_password_hash_and_verify():
    hashed = hash_password("correct horse battery staple")
    assert hashed != "correct horse battery staple"
    assert verify_password("correct horse battery staple", hashed)
    assert not verify_password("wrong", hashed)


def test_token_roundtrip():
    settings = Settings(app_secret_key="a" * 48)
    user = SimpleNamespace(id="user-1", workspace_id="workspace-1", role=UserRole.OWNER)
    token = create_access_token(user, settings)
    payload = decode_access_token(token, settings)
    assert payload["sub"] == "user-1"
    assert payload["wid"] == "workspace-1"


def test_encrypted_channel_secret_roundtrip():
    settings = Settings(app_secret_key="b" * 48, field_encryption_key="c" * 48)
    ciphertext = encrypt_secret('{"webhook_url":"https://example.test/hook"}', settings)
    assert "example.test" not in ciphertext
    assert decrypt_secret(ciphertext, settings) == '{"webhook_url":"https://example.test/hook"}'


def test_api_key_hash_is_deterministic_and_non_plaintext():
    result = hash_api_key("radar_live_example")
    assert result == hash_api_key("radar_live_example")
    assert result != "radar_live_example"
    assert len(result) == 64
