from __future__ import annotations

import re
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from psycopg.types.json import Jsonb

from app.dependencies import TenantConnection, UserContext, require_admin
from app.domain import ACCESS_AREAS, normalize_permissions
from app.settings import get_settings

router = APIRouter()


class ApiModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class UserCreate(ApiModel):
    login_id: str = Field(alias="loginId", min_length=3, max_length=254)
    email: str | None = Field(default=None, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    role: str = "employee"
    permissions: dict[str, bool] = Field(default_factory=dict)


class UserUpdate(ApiModel):
    role: str | None = None
    permissions: dict[str, bool] | None = None
    is_active: bool | None = Field(default=None, alias="isActive")
    password: str | None = Field(default=None, min_length=8, max_length=128)


def _validate_role(role: str) -> None:
    if role not in ("admin", "employee"):
        raise HTTPException(status_code=400, detail="Choose a valid role")


def _validate_login_id(login_id: str) -> str:
    normalized = login_id.strip()
    if not (
        re.fullmatch(r"[a-zA-Z0-9._-]{3,32}", normalized)
        or re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", normalized)
    ):
        raise HTTPException(status_code=400, detail="Use a 3-32 character ID or a valid email address")
    return normalized


def _validate_permission_values(permissions: dict[str, bool] | None) -> None:
    if permissions is None:
        return
    if set(permissions) - set(ACCESS_AREAS):
        raise HTTPException(status_code=400, detail="Invalid access settings")


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    role = str(row["role"])
    return {
        "id": int(row["id"]),
        "loginId": row["login_id"],
        "role": role,
        "permissions": normalize_permissions(role, row["permissions"]),
        "isActive": bool(row["is_active"]),
        "createdAt": row["created_at"],
    }


async def _admin_auth_request(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.request(
                method,
                f"{settings.supabase_url}/auth/v1/admin/{path.lstrip('/')}",
                headers={
                    "apikey": settings.supabase_service_role_key,
                    "Authorization": f"Bearer {settings.supabase_service_role_key}",
                },
                json=payload,
            )
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Supabase user administration is unavailable") from error
    if not response.is_success:
        if response.status_code == 422:
            try:
                upstream = response.json()
            except ValueError:
                upstream = {}
            if not isinstance(upstream, dict):
                upstream = {}
            message = str(upstream.get("msg") or upstream.get("message") or "").lower()
            if "already" in message or "registered" in message or "exists" in message:
                raise HTTPException(status_code=409, detail="That email is already registered in Supabase Auth")
            raise HTTPException(status_code=400, detail="Supabase rejected the user details")
        raise HTTPException(status_code=502, detail="Supabase user administration request failed")
    if response.status_code == 204 or not response.content:
        return {}
    return response.json()


@router.get("/users")
def list_users(
    connection: TenantConnection,
    _user: UserContext = Depends(require_admin()),
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT id, login_id, role, permissions, is_active, created_at
        FROM public.memberships
        ORDER BY created_at, id
        """
    ).fetchall()
    return [_serialize(row) for row in rows]


@router.post("/users", status_code=201)
async def create_user(
    body: UserCreate,
    connection: TenantConnection,
    user: UserContext = Depends(require_admin()),
) -> dict[str, Any]:
    _validate_role(body.role)
    _validate_permission_values(body.permissions)
    login_id = _validate_login_id(body.login_id)
    email = (body.email or body.login_id).strip().lower()
    if "@" not in email or len(email) > 254:
        raise HTTPException(status_code=400, detail="Cloud POS users need a valid email address for Supabase Auth")

    created = await _admin_auth_request(
        "POST",
        "users",
        {
            "email": email,
            "password": body.password,
            "email_confirm": True,
            "user_metadata": {"business_id": user.business_id},
        },
    )
    auth_user_id = created.get("id")
    if not isinstance(auth_user_id, str):
        raise HTTPException(status_code=502, detail="Supabase did not return the new user identity")

    permissions = normalize_permissions(body.role, body.permissions)
    try:
        row = connection.execute(
            """
            INSERT INTO public.memberships (
              business_id, auth_user_id, login_id, auth_email, role, permissions
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id, login_id, role, permissions, is_active, created_at
            """,
            (
                user.business_id, auth_user_id, login_id, email,
                body.role, Jsonb(permissions),
            ),
        ).fetchone()
    except Exception as error:
        try:
            await _admin_auth_request("DELETE", f"users/{UUID(auth_user_id)}")
        except HTTPException as cleanup_error:
            raise HTTPException(
                status_code=502,
                detail="Membership creation failed and the new Supabase Auth user could not be removed",
            ) from cleanup_error
        if getattr(error, "sqlstate", None) == "23505":
            raise HTTPException(status_code=409, detail="That login ID or email is already in use for this business") from error
        raise
    return _serialize(row)


@router.patch("/users/{membership_id}")
async def update_user(
    membership_id: int,
    body: UserUpdate,
    connection: TenantConnection,
    user: UserContext = Depends(require_admin()),
) -> dict[str, Any]:
    if membership_id < 1:
        raise HTTPException(status_code=400, detail="Invalid user ID")
    current = connection.execute(
        """
        SELECT id, auth_user_id, login_id, role, permissions, is_active, created_at
        FROM public.memberships
        WHERE id = %s
        FOR UPDATE
        """,
        (membership_id,),
    ).fetchone()
    if not current:
        raise HTTPException(status_code=404, detail="User not found")
    updates = body.model_dump(exclude_unset=True, by_alias=False)
    next_role = updates.get("role", current["role"])
    next_active = updates.get("is_active", bool(current["is_active"]))
    if next_role is None:
        next_role = current["role"]
    _validate_role(next_role)
    permissions = updates.get("permissions")
    _validate_permission_values(permissions)
    if membership_id == user.membership_id and current["role"] == "admin" and (next_role != "admin" or not next_active):
        raise HTTPException(status_code=400, detail="You cannot disable or remove your own administrator account")
    removing_admin = current["role"] == "admin" and bool(current["is_active"]) and (next_role != "admin" or not next_active)
    if removing_admin:
        remaining = connection.execute(
            """
            SELECT count(*) AS count
            FROM public.memberships
            WHERE role = 'admin' AND is_active = TRUE AND id <> %s
            """,
            (membership_id,),
        ).fetchone()["count"]
        if int(remaining) == 0:
            raise HTTPException(status_code=400, detail="At least one active administrator is required")
    current_permissions = normalize_permissions(current["role"], current["permissions"])
    if permissions is not None:
        current_permissions.update(permissions)
    next_permissions = normalize_permissions(next_role, current_permissions)

    new_password = updates.get("password")
    if new_password is not None:
        await _admin_auth_request(
            "PUT",
            f"users/{UUID(str(current['auth_user_id']))}",
            {"password": new_password},
        )
    row = connection.execute(
        """
        UPDATE public.memberships
        SET role = %s, permissions = %s, is_active = %s
        WHERE id = %s
        RETURNING id, login_id, role, permissions, is_active, created_at
        """,
        (next_role, Jsonb(next_permissions), next_active, membership_id),
    ).fetchone()
    return _serialize(row)
