"""API tokens: generation and hashing.

Tokens are long random strings, so a fast SHA-256 hash is enough to store them
safely; a slow password hash would only slow down every request.
"""

import hashlib
import secrets

TOKEN_PREFIX = "hm_"


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def display_prefix(token: str) -> str:
    """The part of a token that is safe to show again later (prefix + 8 characters)."""
    return token[: len(TOKEN_PREFIX) + 8]
