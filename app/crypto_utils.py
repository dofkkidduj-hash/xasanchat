import base64
import os
import re
import uuid
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from app.config import MAX_MEDIA_BYTES, get_settings

settings = get_settings()


def _media_path(stored_filename: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}\.bin", stored_filename):
        raise ValueError("Fayl nomi yaroqsiz.")
    return Path(settings.MEDIA_DIR, stored_filename)


def remove_stored_media(stored_filename: str) -> None:
    _media_path(stored_filename).unlink(missing_ok=True)


def encrypt_media_for_storage(plaintext_bytes: bytes) -> tuple[str, bytes, str]:
    """
    Har bir media fayl uchun alohida 256-bit AES kalit yaratadi,
    faylni AES-GCM bilan shifrlaydi va fayl kalitini ADMIN_MASTER_KEY bilan o'raydi.
    """
    file_key = AESGCM.generate_key(bit_length=256)
    file_nonce = os.urandom(12)
    ciphertext = AESGCM(file_key).encrypt(file_nonce, plaintext_bytes, None)

    wrap_nonce = os.urandom(12)
    wrapped_key = AESGCM(settings.media_master_key).encrypt(wrap_nonce, file_key, None)
    wrapped_b64 = base64.b64encode(wrap_nonce + wrapped_key).decode("utf-8")

    stored_filename = f"{uuid.uuid4().hex}.bin"
    full_path = _media_path(stored_filename)
    with full_path.open("xb") as encrypted_file:
        try:
            encrypted_file.write(file_nonce)
            encrypted_file.write(ciphertext)
            encrypted_file.flush()
            os.fsync(encrypted_file.fileno())
        except OSError:
            encrypted_file.close()
            full_path.unlink(missing_ok=True)
            raise

    return stored_filename, file_key, wrapped_b64


def decrypt_media_with_key(stored_filename: str, file_key: bytes) -> bytes:
    with _media_path(stored_filename).open("rb") as encrypted_file:
        blob = encrypted_file.read(MAX_MEDIA_BYTES + 12 + 16 + 1)
    if not 28 < len(blob) <= MAX_MEDIA_BYTES + 28:
        raise ValueError("Fayl hajmi yaroqsiz.")
    nonce, ciphertext = blob[:12], blob[12:]
    return AESGCM(file_key).decrypt(nonce, ciphertext, None)


def unwrap_key_for_admin(wrapped_key_b64: str) -> bytes:
    raw = base64.b64decode(wrapped_key_b64, validate=True)
    wrap_nonce, wrapped_key = raw[:12], raw[12:]
    return AESGCM(settings.media_master_key).decrypt(wrap_nonce, wrapped_key, None)


def read_stored_media(stored_filename: str, wrapped_key_b64: str, size_bytes: int) -> bytes:
    file_key = unwrap_key_for_admin(wrapped_key_b64)
    result = decrypt_media_with_key(stored_filename, file_key)
    if len(result) != size_bytes:
        raise ValueError("Fayl hajmi mos kelmadi.")
    return result
