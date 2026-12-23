"""FastAPI dependencies for signed-in users, and the rate limits around accounts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request

from lynxlib.accounts.service import Accounts, AuthUser
from lynxlib.core.errors import Forbidden, Unauthorized
from lynxlib.web.guards import DepsDep, client_ip, enforce


def get_accounts(deps: DepsDep) -> Accounts:
    return Accounts(deps.db, deps.cache, deps.clock, deps.settings)


AccountsDep = Annotated[Accounts, Depends(get_accounts)]


def bearer_token(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise Unauthorized("missing bearer token")
    return token.strip()


BearerToken = Annotated[str, Depends(bearer_token)]


async def current_user(accounts: AccountsDep, token: BearerToken) -> AuthUser:
    user = await accounts.authenticate(token)
    if user is None:
        raise Unauthorized("invalid or expired session")
    return user


CurrentUser = Annotated[AuthUser, Depends(current_user)]


async def require_admin(user: CurrentUser) -> AuthUser:
    if not user.is_admin:
        raise Forbidden("administrator access required")
    return user


AdminUser = Annotated[AuthUser, Depends(require_admin)]


async def limit_auth(request: Request, deps: DepsDep) -> None:
    """Login and register attempts per client IP. Failed logins per account are limited by
    `Accounts.login` itself."""
    s = deps.settings
    await enforce(
        deps, "auth_ip", client_ip(request, deps), s.rate_auth_per_ip, s.rate_auth_window_s
    )


def per_user_limit(bucket: str, limit: int, window_s: int) -> Callable[..., Awaitable[None]]:
    """A dependency that lets each signed-in user make `limit` calls per `window_s` seconds."""

    async def limit_user(deps: DepsDep, user: CurrentUser) -> None:
        await enforce(deps, bucket, str(user.id), limit, window_s)

    return limit_user
