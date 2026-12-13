"""fastapi-users wiring: User manager, cookie session backend, Google OAuth
client, and the dependency callables the app uses (``current_active_user``).

Session model: A **cookie transport** (HttpOnly / Secure / SameSite=Lax) backed
by the **database strategy**: Tokens live in ``auth.db`` and are revocable, so
logout (and admin revoke) genuinely invalidates the session, unlike a stateless
JWT.

Operator-only: ``UserManager.oauth_callback`` rejects any Google account whose
email isn't ``config.OPERATOR_EMAIL``, before a user row is created, so no
stranger can ever get an account.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import AsyncGenerator
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi_users import BaseUserManager, FastAPIUsers, UUIDIDMixin, schemas
from fastapi_users.authentication import (
    AuthenticationBackend,
    CookieTransport,
)
from fastapi_users.authentication.strategy.db import (
    AccessTokenDatabase,
    DatabaseStrategy,
)
from fastapi_users.password import PasswordHelper
from httpx_oauth.clients.google import GoogleOAuth2
from sqlalchemy import func, select
from starlette.responses import RedirectResponse, Response

from config import (
    GOOGLE_OAUTH_CLIENT_ID,
    GOOGLE_OAUTH_CLIENT_SECRET,
    LOGIN_REDIRECT_URL,
    OPERATOR_EMAIL,
    OPERATOR_USER_ID,
    SESSION_COOKIE_NAME,
    SESSION_COOKIE_SECURE,
    SESSION_LIFETIME_SECONDS,
    SESSION_SECRET,
)
from auth.db import AccessToken, User, async_session_maker, get_access_token_db, get_user_db

logger = logging.getLogger(__name__)


class UserManager(UUIDIDMixin, BaseUserManager[User, uuid.UUID]):
    """Token secrets reuse SESSION_SECRET: Fine for our scale. Split out if
    password-reset / email-verification tokens ever need separate rotation."""

    reset_password_token_secret = SESSION_SECRET
    verification_token_secret = SESSION_SECRET

    async def oauth_callback(  # type: ignore[override]
        self, oauth_name: str, access_token: str, account_id: str,
        account_email: str, *args, **kwargs,
    ):
        """Gate the OAuth login to the single operator account. Rejecting here,
        before super() creates/associates any user: Means a non-operator Google
        account never gets a row (defense in depth atop associate_by_email, which
        would otherwise mint a fresh random user for a stranger). With no
        OPERATOR_EMAIL set, every account is rejected."""
        if not OPERATOR_EMAIL or (account_email or "").lower() != OPERATOR_EMAIL.lower():
            logger.warning("auth: rejected non-operator Google login (%r)", account_email)
            raise HTTPException(status.HTTP_403_FORBIDDEN, "not authorized")
        return await super().oauth_callback(
            oauth_name, access_token, account_id, account_email, *args, **kwargs,
        )

    async def on_after_register(self, user: User, request: Optional[Request] = None) -> None:
        logger.info("auth: registered user %s (%s)", user.id, user.email)

    async def on_after_login(self, user: User, request=None, response=None) -> None:
        logger.info("auth: login %s (%s)", user.id, user.email)


async def get_user_manager(user_db=Depends(get_user_db)) -> AsyncGenerator[UserManager, None]:
    yield UserManager(user_db)


async def bootstrap_operator() -> None:
    """Ensure the operator's user row exists with the deterministic
    ``OPERATOR_USER_ID`` (config, a UUIDv5 of OPERATOR_EMAIL).

    Pre-creating it means that when the operator signs in with Google, the OAuth
    router (``associate_by_email=True``) links the Google identity to this
    existing user instead of minting a fresh random id. Idempotent: A no-op once
    the row exists (matched case-insensitively by email).

    The password is a throwaway random hash: Login is via Google OAuth, which
    never checks it (it exists only because the column is NOT NULL).
    """
    if not (OPERATOR_EMAIL and OPERATOR_USER_ID):
        return
    async with async_session_maker() as session:
        existing = (
            (
                await session.execute(
                    select(User).where(func.lower(User.email) == OPERATOR_EMAIL.lower())
                )
            )
            # The User model eager-loads the oauth_account collection, so the
            # Result carries joined collection rows. .unique() is required
            # before scalar extraction (else SQLAlchemy raises InvalidRequestError).
            .unique()
            .scalar_one_or_none()
        )
        if existing is not None:
            return
        session.add(
            User(
                id=uuid.UUID(OPERATOR_USER_ID),
                email=OPERATOR_EMAIL,
                hashed_password=PasswordHelper().hash(secrets.token_urlsafe(32)),
                is_active=True,
                is_superuser=True,
                is_verified=True,
            )
        )
        await session.commit()
        logger.info("auth: bootstrapped operator %s (%s)", OPERATOR_USER_ID, OPERATOR_EMAIL)


# --- Session backend: Cookie transport + revocable DB strategy --------------

class RedirectCookieTransport(CookieTransport):
    """Cookie transport that, on login, **redirects to the SPA** instead of
    returning fastapi-users' default 204. The only login path is the Google
    OAuth callback (a browser navigation) so the user lands back in the app
    with the session cookie set, rather than on a blank 204 page. Logout keeps
    the default 204 (we call it via fetch and navigate client-side)."""

    async def get_login_response(self, token: str) -> Response:
        response = RedirectResponse(
            url=LOGIN_REDIRECT_URL, status_code=status.HTTP_302_FOUND,
        )
        return self._set_login_cookie(response, token)


cookie_transport = RedirectCookieTransport(
    cookie_name=SESSION_COOKIE_NAME,
    cookie_max_age=SESSION_LIFETIME_SECONDS,
    cookie_secure=SESSION_COOKIE_SECURE,
    cookie_httponly=True,
    cookie_samesite="lax",
)


def get_database_strategy(
    access_token_db: AccessTokenDatabase[AccessToken] = Depends(get_access_token_db),
) -> DatabaseStrategy:
    return DatabaseStrategy(access_token_db, lifetime_seconds=SESSION_LIFETIME_SECONDS)


auth_backend = AuthenticationBackend(
    name="cookie",
    transport=cookie_transport,
    get_strategy=get_database_strategy,
)


# --- Google OAuth client (login scopes only: Openid email profile) ----------
# OpenID Connect userinfo endpoint. httpx_oauth's stock GoogleOAuth2 resolves the
# user's id+email via the People API (people.googleapis.com), which requires that
# API to be separately enabled in the GCP project (a 400 otherwise → the OAuth
# callback 500s). The OIDC userinfo endpoint is part of OpenID Connect itself,
# always available with the openid/email scopes we already request, no extra API
# to enable, and returns the stable `sub` subject + email directly. Using it
# keeps login self-contained and drops a manual GCP setup step.
GOOGLE_USERINFO_ENDPOINT = "https://www.googleapis.com/oauth2/v3/userinfo"


class _GoogleOAuth2OIDC(GoogleOAuth2):
    """GoogleOAuth2 that reads id+email from the OIDC userinfo endpoint."""

    async def get_id_email(self, token: str) -> tuple[str, Optional[str]]:
        async with self.get_httpx_client() as client:
            response = await client.get(
                GOOGLE_USERINFO_ENDPOINT,
                headers={"Authorization": f"Bearer {token}"},
            )
            if response.status_code >= 400:
                from httpx_oauth.exceptions import GetIdEmailError

                raise GetIdEmailError(response=response)
            data = response.json()
        return data["sub"], data.get("email")


google_oauth_client = _GoogleOAuth2OIDC(
    GOOGLE_OAUTH_CLIENT_ID,
    GOOGLE_OAUTH_CLIENT_SECRET,
)


fastapi_users = FastAPIUsers[User, uuid.UUID](get_user_manager, [auth_backend])

# The dependency the app injects to require a logged-in user (401 otherwise).
current_active_user = fastapi_users.current_user(active=True)
# Optional variant (returns None when unauthenticated) for routes that adapt.
optional_current_user = fastapi_users.current_user(active=True, optional=True)


# --- Pydantic schemas for the fastapi-users routers -------------------------

class UserRead(schemas.BaseUser[uuid.UUID]):
    pass


class UserCreate(schemas.BaseUserCreate):
    pass


class UserUpdate(schemas.BaseUserUpdate):
    pass
