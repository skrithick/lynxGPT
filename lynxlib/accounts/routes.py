"""The account routes: sign up, sign in and out, and the signed-in user's own account."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from lynxlib.accounts.guards import AccountsDep, BearerToken, CurrentUser, limit_auth
from lynxlib.accounts.service import AuthUser
from lynxlib.web.guards import limited_body

BODY_BYTES = 65_536  # more than the largest profile needs, however it is escaped


class Credentials(BaseModel):
    email: str
    password: str


class ProfileChange(BaseModel):
    profile: dict[str, Any]


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


class PasswordCheck(BaseModel):
    password: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    profile: dict[str, Any]
    is_admin: bool


class SignedIn(BaseModel):
    token: str
    user: UserOut


def _signed_in(token: str, user: AuthUser) -> SignedIn:
    return SignedIn(token=token, user=UserOut.model_validate(user))


def router() -> APIRouter:
    """The routes, for a server to mount once for all its apps, under `auth`."""
    routes = APIRouter(tags=["accounts"], route_class=limited_body(BODY_BYTES))

    @routes.post("/register", status_code=201, dependencies=[Depends(limit_auth)])
    async def register(body: Credentials, accounts: AccountsDep) -> SignedIn:
        return _signed_in(*await accounts.register(body.email, body.password))

    @routes.post("/login", dependencies=[Depends(limit_auth)])
    async def login(body: Credentials, accounts: AccountsDep) -> SignedIn:
        return _signed_in(*await accounts.login(body.email, body.password))

    @routes.post("/logout", status_code=204)
    async def logout(accounts: AccountsDep, _: CurrentUser, token: BearerToken) -> None:
        await accounts.logout(token)

    @routes.get("/me", response_model=UserOut)
    async def me(user: CurrentUser) -> AuthUser:
        return user

    @routes.patch("/me", response_model=UserOut)
    async def change_profile(
        body: ProfileChange, accounts: AccountsDep, user: CurrentUser
    ) -> AuthUser:
        return replace(user, profile=await accounts.update_profile(user.id, body.profile))

    @routes.post("/me/password", status_code=204)
    async def change_password(
        body: PasswordChange, accounts: AccountsDep, user: CurrentUser, token: BearerToken
    ) -> None:
        await accounts.change_password(user.id, body.current_password, body.new_password, token)

    @routes.delete("/me", status_code=204)
    async def delete_account(body: PasswordCheck, accounts: AccountsDep, user: CurrentUser) -> None:
        await accounts.delete_account(user.id, body.password)

    return routes
