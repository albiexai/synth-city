"""The rule for the factory's public address."""

from urllib.parse import urlsplit


def public_https_url(raw: str) -> str | None:
    """The configured public URL when it is a plain HTTPS address (host, optional port and path), else None."""
    url = raw.strip()
    if any(not char.isprintable() or char.isspace() for char in url):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a port that is not a number
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None:
        return None
    if "?" in url or "#" in url:
        return None
    return url.rstrip("/")
