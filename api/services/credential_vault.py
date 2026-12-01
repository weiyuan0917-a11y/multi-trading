"""Local credential protection for customer account records."""
from __future__ import annotations

import base64
import ctypes
import getpass
import hashlib
import json
import os
import socket
from ctypes import wintypes
from typing import Any

_DPAPI_PREFIX = "dpapi:v1:"
_AES_PREFIX = "aesgcm:v1:"


def _portable_key() -> bytes:
    configured = str(os.getenv("LOCAL_AGENT_CREDENTIALS_KEY", "") or "").strip()
    material = configured or f"multitrading:{getpass.getuser()}:{socket.gethostname()}:{os.path.abspath(os.getenv('MULTITRADING_ROOT', '.'))}"
    return hashlib.sha256(material.encode("utf-8")).digest()


def _dpapi(raw: bytes, *, unprotect: bool = False) -> bytes:
    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    dll = ctypes.windll.crypt32
    fn = dll.CryptUnprotectData if unprotect else dll.CryptProtectData
    if unprotect:
        fn.argtypes = [ctypes.POINTER(DataBlob), ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(DataBlob), wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    else:
        fn.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_wchar_p, ctypes.POINTER(DataBlob), wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    fn.restype = wintypes.BOOL
    source = ctypes.create_string_buffer(raw)
    inp = DataBlob(len(raw), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
    out = DataBlob()
    description = ctypes.c_wchar_p()
    args = [ctypes.byref(inp), ctypes.byref(description) if unprotect else "MultiTrading account credentials", None, None, None, 0, ctypes.byref(out)]
    if not fn(*args):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _aes(raw: bytes, *, decrypt: bool = False) -> bytes:
    from Crypto.Cipher import AES

    if decrypt:
        if len(raw) < 28:
            raise ValueError("invalid encrypted credential payload")
        nonce, tag, ciphertext = raw[:12], raw[12:28], raw[28:]
        cipher = AES.new(_portable_key(), AES.MODE_GCM, nonce=nonce)
        return cipher.decrypt_and_verify(ciphertext, tag)
    nonce = os.urandom(12)
    cipher = AES.new(_portable_key(), AES.MODE_GCM, nonce=nonce)
    ciphertext, tag = cipher.encrypt_and_digest(raw)
    return nonce + tag + ciphertext


def encrypt_credentials(value: dict[str, Any]) -> str:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if os.name == "nt":
        payload, prefix = _dpapi(raw), _DPAPI_PREFIX
    else:
        payload, prefix = _aes(raw), _AES_PREFIX
    return prefix + base64.b64encode(payload).decode("ascii")


def decrypt_credentials(value: Any) -> tuple[dict[str, Any], bool]:
    """Return decoded credentials and whether the input was legacy plaintext."""
    if isinstance(value, dict):
        return dict(value), True
    text = str(value or "")
    if not text:
        return {}, False
    if text.startswith(_DPAPI_PREFIX):
        raw = _dpapi(base64.b64decode(text[len(_DPAPI_PREFIX):]), unprotect=True)
    elif text.startswith(_AES_PREFIX):
        raw = _aes(base64.b64decode(text[len(_AES_PREFIX):]), decrypt=True)
    else:
        raise ValueError("unsupported credential storage format")
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("invalid credential payload")
    return decoded, False
