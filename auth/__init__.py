"""Auth package: Fastapi-users-based identity for the unthread web app.

Operator-only: A single Google account (config.OPERATOR_EMAIL) may sign in.
Every other account is rejected at the OAuth callback (see auth.users).

Public surface:
- ``current_active_user``: FastAPI dependency requiring a logged-in user.
- ``optional_current_user``: Same, but returns ``None`` when anonymous.
- ``User``: The SQLAlchemy user model.
- ``create_db_and_tables``: Startup hook to ensure auth.db schema.
- ``bootstrap_operator``: Startup hook that pre-creates the operator row.
- ``include_auth_routes(app)``: Mounts the login / logout / OAuth routers.
"""

from __future__ import annotations

from fastapi import FastAPI

from config import (
    GOOGLE_OAUTH_CLIENT_ID,
    GOOGLE_OAUTH_CLIENT_SECRET,
    GOOGLE_OAUTH_REDIRECT_URL,
    SESSION_SECRET,
)
from auth.db import User, create_db_and_tables
from auth.users import (
    auth_backend,
    bootstrap_operator,
    current_active_user,
    fastapi_users,
    google_oauth_client,
    optional_current_user,
)

__all__ = [
    "User",
    "current_active_user",
    "optional_current_user",
    "create_db_and_tables",
    "bootstrap_operator",
    "include_auth_routes",
]


def include_auth_routes(app: FastAPI) -> None:
    """Mount the auth routers under ``/auth``.

    - ``POST /auth/login`` / ``POST /auth/logout`` (cookie backend, logout is
      the one we use, since login is via Google OAuth).
    - ``GET /auth/google/authorize`` → consent → ``GET /auth/google/callback``
      (only mounted when the Google web client is configured).
    """
    # Login/logout for the cookie session backend.
    app.include_router(
        fastapi_users.get_auth_router(auth_backend),
        prefix="/auth",
        tags=["auth"],
    )

    # Google OAuth login: Only if the web client is configured (keeps local
    # dev without secrets from 500ing at import/mount time).
    if GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET:
        app.include_router(
            fastapi_users.get_oauth_router(
                google_oauth_client,
                auth_backend,
                SESSION_SECRET,
                redirect_url=GOOGLE_OAUTH_REDIRECT_URL or None,
                associate_by_email=True,      # link Google email → operator row
                is_verified_by_default=True,  # Google already verified the email
            ),
            prefix="/auth/google",
            tags=["auth"],
        )
