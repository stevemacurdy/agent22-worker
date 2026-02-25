"""
Agent #22 Worker — Token Encryption

AES-256-GCM encryption for Google Drive refresh tokens.
Key is stored ONLY in worker environment variables.
Encrypted blob format: base64url(iv[12] + ciphertext + authTag[16])
"""

import base64
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import config


def _get_key() -> bytes:
    """Get the 32-byte encryption key from env."""
    key_hex = config.DRIVE_TOKEN_ENCRYPTION_KEY
    key = bytes.fromhex(key_hex)
    if len(key) != 32:
        raise ValueError(f"DRIVE_TOKEN_ENCRYPTION_KEY must be 32 bytes (64 hex chars), got {len(key)}")
    return key


def decrypt_refresh_token(encrypted_b64: str) -> str:
    """
    Decrypt a refresh token stored in the database.
    
    Args:
        encrypted_b64: base64url encoded blob (iv + ciphertext + authTag)
    
    Returns:
        Plaintext refresh token
    """
    key = _get_key()
    packed = base64.urlsafe_b64decode(encrypted_b64 + "==")  # pad if needed

    # Unpack: first 12 bytes = IV, last 16 bytes = auth tag, middle = ciphertext
    iv = packed[:12]
    # AESGCM expects ciphertext + tag concatenated
    ciphertext_and_tag = packed[12:]

    aesgcm = AESGCM(key)
    plaintext = aesgcm.decrypt(iv, ciphertext_and_tag, None)
    return plaintext.decode("utf-8")


def encrypt_refresh_token(plaintext: str) -> str:
    """
    Encrypt a refresh token for storage.
    
    Returns:
        base64url encoded blob
    """
    import os as _os
    key = _get_key()
    iv = _os.urandom(12)

    aesgcm = AESGCM(key)
    ciphertext_and_tag = aesgcm.encrypt(iv, plaintext.encode("utf-8"), None)

    packed = iv + ciphertext_and_tag
    return base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")
