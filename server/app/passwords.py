from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

ALGORITHM = "pbkdf2_sha256"
ITERATIONS = 260_000
INITIAL_PASSWORD = "263"
MIN_LENGTH = 3
MAX_LENGTH = 64


def hash_password(password: Any) -> str:
    value = str(password)
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", value.encode("utf-8"), salt.encode("ascii"), ITERATIONS
    )
    return "%s$%d$%s$%s" % (ALGORITHM, ITERATIONS, salt, digest.hex())


def verify_password(password: Any, stored: Any) -> bool:
    text = str(stored or "")
    try:
        algorithm, iterations, salt, expected = text.split("$", 3)
        rounds = int(iterations)
    except (TypeError, ValueError):
        return False
    if algorithm != ALGORITHM or rounds < 10_000:
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", str(password).encode("utf-8"), salt.encode("ascii"), rounds
    )
    return hmac.compare_digest(digest.hex(), expected)


def validate_new_password(password: Any) -> str:
    value = str(password or "")
    if not value:
        return "请输入新密码"
    if len(value) < MIN_LENGTH:
        return "新密码至少 %d 位" % MIN_LENGTH
    if len(value) > MAX_LENGTH:
        return "新密码不能超过 %d 位" % MAX_LENGTH
    if not value.strip():
        return "新密码不能全是空格"
    return ""


def is_initial_password(value: Any) -> bool:
    return hmac.compare_digest(
        str(value or "").encode("utf-8"), INITIAL_PASSWORD.encode("utf-8")
    )
