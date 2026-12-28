"""backend/login_limiter.py
Limits login attempts per (client IP + email).

The IP is the visitor's real one, also behind Nginx: main.py takes it from the
X-Forwarded-For header, but only if one of TRUSTED_PROXIES sent the request.
Anyone else could write anything in that header to dodge the limit. Counts live in memory, so they
reset on restart and are not shared between server processes.
"""

import time

from fastapi import HTTPException, Request, status

MAX_ATTEMPTS = 5
WINDOW_SECONDS = 60.0

_attempts: dict[tuple[str, str], list[float]] = {}


def check_login_rate(request: Request, email: str) -> None:
    """Count this attempt. Raises 429 once the limit is exceeded."""
    now = time.monotonic()

    # Forget expired attempts so the dict cannot grow forever.
    for key in list(_attempts):
        _attempts[key] = [t for t in _attempts[key] if now - t < WINDOW_SECONDS]
        if not _attempts[key]:
            del _attempts[key]

    ip = request.client.host if request.client else "unknown"
    recent = _attempts.setdefault((ip, email.strip().lower()), [])
    if len(recent) >= MAX_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts. Please wait a minute and try again.",
        )
    recent.append(now)
