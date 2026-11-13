from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Iterator
from typing import Annotated, Any

import httpx
from fastapi import Cookie, Depends, Header, HTTPException
from psycopg import Connection

from app.database import get_pool, tenant_transaction
from app.domain import normalize_permissions
from app.license import get_authoritative_license_state
from app.settings import get_settings


@dataclass(frozen=True)
class UserContext:
    auth_user_id: str
    business_id: str
    membership_id: int
    login_id: str
    role: str
    permissions: dict[str, bool]
    is_active: bool
    license_grace: bool = False


async def require_user(
    authorization: Annotated[str | None, Header()] = None,
    x_business_id: Annotated[str | None, Header()] = None,
    pos_session: Annotated[str | None, Cookie()] = None,
) -> UserContext:
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif pos_session:
        token = pos_session.strip()
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")

    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get(
                f"{settings.supabase_url}/auth/v1/user",
                headers={
                    "apikey": settings.supabase_anon_key,
                    "Authorization": f"Bearer {token}",
                },
            )
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Authentication service is unavailable") from error
    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Session expired or invalid")
    auth_user = response.json()
    auth_user_id = auth_user.get("id")
    if not isinstance(auth_user_id, str):
        raise HTTPException(status_code=401, detail="Invalid authenticated user")

    with get_pool().connection() as connection:
        rows = connection.execute(
            """
            SELECT m.id, m.business_id, m.login_id, m.role, m.permissions, m.is_active,
                   b.license_id, b.owner_auth_user_id
            FROM public.memberships AS m
            JOIN public.businesses AS b ON b.id = m.business_id
            WHERE m.auth_user_id = %s
              AND b.is_active = TRUE
            ORDER BY m.id
            """,
            (auth_user_id,),
        ).fetchall()
    if x_business_id:
        matching = [row for row in rows if str(row["business_id"]) == x_business_id]
        if not matching:
            raise HTTPException(status_code=403, detail="You are not authorized for this business")
        membership = matching[0]
    elif len(rows) == 1:
        membership = rows[0]
    elif len(rows) > 1:
        raise HTTPException(status_code=400, detail="Select a business using the X-Business-ID header")
    else:
        raise HTTPException(status_code=403, detail="No active business membership is associated with this account")

    role = str(membership["role"])
    is_active = bool(membership["is_active"])
    if membership["license_id"] is None or membership["owner_auth_user_id"] is None:
        raise HTTPException(status_code=403, detail="An active POS license is required")
    try:
        license_state = await get_authoritative_license_state(
            str(membership["license_id"]),
            str(membership["business_id"]),
            str(membership["owner_auth_user_id"]),
        )
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    license_grace = bool(license_state["grace"])
    if license_state["status"] != "active" and not license_grace:
        raise HTTPException(status_code=403, detail="An active POS license is required")
    permissions = normalize_permissions(role, membership["permissions"])
    if not is_active or license_grace:
        permissions = {area: area in ("sales", "history") for area in permissions}
    return UserContext(
        auth_user_id=auth_user_id,
        business_id=str(membership["business_id"]),
        membership_id=int(membership["id"]),
        login_id=str(membership["login_id"]),
        role=role,
        permissions=permissions,
        is_active=is_active,
        license_grace=license_grace,
    )


CurrentUser = Annotated[UserContext, Depends(require_user)]


def get_tenant_connection(user: CurrentUser) -> Iterator[Connection[Any]]:
    with tenant_transaction(user.business_id, user.auth_user_id) as connection:
        yield connection


TenantConnection = Annotated[Connection[Any], Depends(get_tenant_connection)]


def require_permission(*areas: str):
    async def dependency(user: CurrentUser) -> UserContext:
        if not any(user.permissions.get(area, False) for area in areas):
            raise HTTPException(status_code=403, detail="You do not have permission to access this feature")
        return user

    return dependency


def require_admin():
    async def dependency(user: CurrentUser) -> UserContext:
        if user.role != "admin" or not user.is_active or user.license_grace:
            raise HTTPException(status_code=403, detail="Administrator access required")
        return user

    return dependency
