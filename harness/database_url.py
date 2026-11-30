"""Shared validation for database URLs received from the operator."""


def valid_database_url(value):
    """Accept PostgreSQL URL strings or their ASCII byte representation."""
    if isinstance(value, bytes):
        encoded = value
    elif isinstance(value, str):
        try:
            encoded = value.encode("ascii")
        except UnicodeEncodeError:
            return False
    else:
        return False
    if not encoded or len(encoded) > 16_000 or any(byte <= 32 or byte > 126 for byte in encoded):
        return False
    return any(encoded.startswith(prefix) and len(encoded) > len(prefix)
               for prefix in (b"postgresql://", b"postgres://"))
