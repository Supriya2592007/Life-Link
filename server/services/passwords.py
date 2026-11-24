import hashlib
import hmac
import secrets


_HASH_ALGORITHM = "pbkdf2_sha256"
_HASH_ITERATIONS = 310_000


def hash_password(password: str) -> str:
    if not password:
        raise ValueError("Password must not be empty")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("ascii"),
        _HASH_ITERATIONS,
    ).hex()
    return f"{_HASH_ALGORITHM}${_HASH_ITERATIONS}${salt}${digest}"


def is_password_hash(value: str) -> bool:
    return isinstance(value, str) and value.startswith(f"{_HASH_ALGORITHM}$")


def verify_password(password: str, stored_password: str) -> bool:
    if not isinstance(stored_password, str) or not stored_password:
        return False
    if not is_password_hash(stored_password):
        return hmac.compare_digest(password, stored_password)

    try:
        algorithm, iterations, salt, expected_digest = stored_password.split("$", 3)
        if algorithm != _HASH_ALGORITHM:
            return False
        iteration_count = int(iterations)
        if not 1 <= iteration_count <= 1_000_000:
            return False
        actual_digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("ascii"),
            iteration_count,
        ).hex()
    except (TypeError, ValueError):
        return False

    return hmac.compare_digest(actual_digest, expected_digest)
