"""Auth database: Async SQLAlchemy models + engine for ``auth.db``.

Deliberately isolated from the app's raw-``sqlite3`` ``unthread.db`` layer
(the analysis pipeline never imports this). This is the *only* place SQLAlchemy /
async DB code lives. fastapi-users owns the table shapes (``user`` /
``oauth_account`` / ``access_token``). We only declare the concrete mapped
classes + the engine/session wiring.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator

from fastapi import Depends
from fastapi_users.db import (
    SQLAlchemyBaseOAuthAccountTableUUID,
    SQLAlchemyBaseUserTableUUID,
    SQLAlchemyUserDatabase,
)
from fastapi_users_db_sqlalchemy.access_token import (
    SQLAlchemyAccessTokenDatabase,
    SQLAlchemyBaseAccessTokenTableUUID,
)
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, relationship

from config import AUTH_DB_URL


class Base(DeclarativeBase):
    pass


class OAuthAccount(SQLAlchemyBaseOAuthAccountTableUUID, Base):
    """One external login identity (provider + account id) linked to a user.
    fastapi-users writes a row here on Google sign-in."""


class User(SQLAlchemyBaseUserTableUUID, Base):
    """Internal user. PK is a UUID. ``hashed_password`` is nullable for
    OAuth-only accounts. The column exists so email/password could land later
    without a schema change."""

    oauth_accounts: Mapped[list[OAuthAccount]] = relationship(
        "OAuthAccount", lazy="joined",
    )


class AccessToken(SQLAlchemyBaseAccessTokenTableUUID, Base):
    """Server-side session token (the revocable DB session strategy). Deleting
    a row = revoking that session = logout."""


# Async engine + session factory on auth.db (aiosqlite).
engine = create_async_engine(AUTH_DB_URL)
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)


async def create_db_and_tables() -> None:
    """Create the auth.db schema if missing. Additive: Safe to call on every
    startup. SQLAlchemy ``create_all`` only creates what's absent."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        yield session


async def get_user_db(session: AsyncSession = Depends(get_async_session)):
    yield SQLAlchemyUserDatabase(session, User, OAuthAccount)


async def get_access_token_db(session: AsyncSession = Depends(get_async_session)):
    yield SQLAlchemyAccessTokenDatabase(session, AccessToken)


# Re-export for callers that want the UUID type without importing uuid.
UserID = uuid.UUID
