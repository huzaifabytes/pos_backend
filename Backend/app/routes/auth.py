from __future__ import annotations

import re
import uuid
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from psycopg import errors
from psycopg.types.json import Jsonb

from app.database import get_pool
from app.dependencies import CurrentUser, UserContext
from app.domain import ACCESS_AREAS, normalize_permissions
from app.license import get_authoritative_license_state, verify_license_entitlement, clear_license_cache
from app.settings import get_settings

router = APIRouter()


class ApiModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class LoginRequest(ApiModel):
    login_id: str = Field(alias="loginId", min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class SetupRequest(ApiModel):
    login_id: str = Field(alias="loginId", min_length=3, max_length=254)
    entitlement: str = Field(min_length=1, max_length=16_384)
    business_name: str | None = Field(default=None, alias="businessName", max_length=160)


class RefreshRequest(ApiModel):
    refresh_token: str = Field(alias="refreshToken", min_length=16, max_length=4096)


def _serialize_user(user: UserContext) -> dict[str, Any]:
    return {
        "id": user.membership_id,
        "loginId": user.login_id,
        "role": user.role,
        "permissions": user.permissions,
        "isActive": user.is_active,
        "businessId": user.business_id,
    }


async def _supabase_user(token: str) -> dict[str, Any]:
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
        raise HTTPException(status_code=401, detail="Authentication required")
    data = response.json()
    if not isinstance(data.get("id"), str):
        raise HTTPException(status_code=401, detail="Invalid authenticated user")
    return data


async def _license_access(row: dict[str, Any]) -> dict[str, Any] | None:
    if row["license_id"] is None or row["owner_auth_user_id"] is None:
        return None
    try:
        state = await get_authoritative_license_state(
            str(row["license_id"]),
            str(row["business_id"]),
            str(row["owner_auth_user_id"]),
        )
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return state if state["status"] == "active" or bool(state["grace"]) else None


def _bearer_token(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")
    token = authorization[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    return token


@router.post("/login")
async def login(
    body: LoginRequest,
    response: Response,
    x_business_id: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    with get_pool().connection() as connection:
        rows = connection.execute(
            """
            SELECT m.id, m.business_id, m.auth_user_id, m.login_id, m.auth_email,
                   m.role, m.permissions, m.is_active, b.license_id, b.owner_auth_user_id
            FROM public.memberships AS m
            JOIN public.businesses AS b ON b.id = m.business_id
            WHERE lower(m.login_id) = lower(%s)
              AND b.is_active = TRUE
            ORDER BY m.id
            """,
            (body.login_id.strip(),),
        ).fetchall()
    if x_business_id:
        rows = [row for row in rows if str(row["business_id"]) == x_business_id]
    if len(rows) != 1:
        if len(rows) > 1:
            raise HTTPException(status_code=400, detail="Select a business using the X-Business-ID header")
        raise HTTPException(status_code=401, detail="Invalid login ID or password")
    membership = rows[0]
    license_state = await _license_access(membership)
    if license_state is None:
        raise HTTPException(status_code=403, detail="An active POS license is required")

    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            auth_response = await client.post(
                f"{settings.supabase_url}/auth/v1/token?grant_type=password",
                headers={"apikey": settings.supabase_anon_key},
                json={"email": membership["auth_email"], "password": body.password},
            )
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Authentication service is unavailable") from error
    if auth_response.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid login ID or password")
    session = auth_response.json()
    auth_user_id = (session.get("user") or {}).get("id")
    if auth_user_id != str(membership["auth_user_id"]):
        raise HTTPException(status_code=401, detail="Invalid login ID or password")

    user = UserContext(
        auth_user_id=auth_user_id,
        business_id=str(membership["business_id"]),
        membership_id=int(membership["id"]),
        login_id=str(membership["login_id"]),
        role=str(membership["role"]),
        permissions=normalize_permissions(membership["role"], membership["permissions"]),
        is_active=bool(membership["is_active"]),
    )
    if not user.is_active:
        user = UserContext(
            auth_user_id=user.auth_user_id,
            business_id=user.business_id,
            membership_id=user.membership_id,
            login_id=user.login_id,
            role=user.role,
            permissions={area: area in ("sales", "history") for area in user.permissions},
            is_active=False,
        )
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        "pos_session",
        session["access_token"],
        httponly=True,
        secure=True,
        samesite="lax",
        path="/api",
        max_age=int(session.get("expires_in", 3600)),
    )
    return {
        "sessionToken": session["access_token"],
        "refreshToken": session.get("refresh_token"),
        "expiresAt": session.get("expires_at"),
        "user": _serialize_user(user),
    }


@router.post("/refresh")
async def refresh_session(
    body: RefreshRequest,
    response: Response,
    x_business_id: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            auth_response = await client.post(
                f"{settings.supabase_url}/auth/v1/token?grant_type=refresh_token",
                headers={"apikey": settings.supabase_anon_key},
                json={"refresh_token": body.refresh_token},
            )
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Authentication service is unavailable") from error
    if auth_response.status_code != 200:
        raise HTTPException(status_code=401, detail="Session expired or invalid")
    session = auth_response.json()
    auth_user_id = (session.get("user") or {}).get("id")
    if not isinstance(auth_user_id, str):
        raise HTTPException(status_code=401, detail="Invalid authenticated user")
    with get_pool().connection() as connection:
        rows = connection.execute(
            """
            SELECT m.id, m.business_id, m.login_id, m.role, m.permissions, m.is_active,
                   b.license_id, b.owner_auth_user_id
            FROM public.memberships AS m
            JOIN public.businesses AS b ON b.id = m.business_id
            WHERE m.auth_user_id = %s AND b.is_active = TRUE
            ORDER BY m.id
            """,
            (auth_user_id,),
        ).fetchall()
    if x_business_id:
        rows = [row for row in rows if str(row["business_id"]) == x_business_id]
    if len(rows) != 1:
        if len(rows) > 1:
            raise HTTPException(status_code=400, detail="Select a business using the X-Business-ID header")
        raise HTTPException(status_code=403, detail="No active business membership is associated with this account")
    membership = rows[0]
    license_state = await _license_access(membership)
    if license_state is None:
        raise HTTPException(status_code=403, detail="An active POS license is required")
    role = str(membership["role"])
    is_active = bool(membership["is_active"])
    permissions = normalize_permissions(role, membership["permissions"])
    if not is_active or license_state["grace"]:
        permissions = {area: area in ("sales", "history") for area in permissions}
    user = UserContext(
        auth_user_id=auth_user_id,
        business_id=str(membership["business_id"]),
        membership_id=int(membership["id"]),
        login_id=str(membership["login_id"]),
        role=role,
        permissions=permissions,
        is_active=is_active,
    )
    response.set_cookie(
        "pos_session",
        session["access_token"],
        httponly=True,
        secure=True,
        samesite="lax",
        path="/api",
        max_age=int(session.get("expires_in", 3600)),
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "sessionToken": session["access_token"],
        "refreshToken": session.get("refresh_token"),
        "expiresAt": session.get("expires_at"),
        "user": _serialize_user(user),
    }


@router.get("/setup-status")
async def setup_status(
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    if not authorization:
        return {"setupRequired": True, "databaseMode": "cloud"}
    try:
        user = await _supabase_user(_bearer_token(authorization))
    except HTTPException as error:
        if error.status_code == 401:
            return {"setupRequired": True, "databaseMode": "cloud"}
        raise
    with get_pool().connection() as connection:
        row = connection.execute(
            "SELECT count(*) AS count FROM public.memberships WHERE auth_user_id = %s",
            (user["id"],),
        ).fetchone()
    return {"setupRequired": int(row["count"]) == 0, "databaseMode": "cloud"}


@router.post("/setup", status_code=201)
async def setup_business(
    body: SetupRequest,
    response: Response,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    if not (re.fullmatch(r"[a-zA-Z0-9._-]{3,32}", body.login_id) or re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", body.login_id)):
        raise HTTPException(status_code=400, detail="Enter a valid POS user ID")
    token = _bearer_token(authorization)
    supabase_user = await _supabase_user(token)
    claims = verify_license_entitlement(body.entitlement)
    if not claims or claims["sub"] != supabase_user["id"]:
        raise HTTPException(status_code=403, detail="An active license for this authenticated account is required")
    email = supabase_user.get("email")
    if not isinstance(email, str) or not email.strip() or not supabase_user.get("email_confirmed_at"):
        raise HTTPException(status_code=400, detail="The authenticated Supabase account needs a verified email")

    business_id = str(uuid.UUID(claims["shop_id"]))
    license_id = str(uuid.UUID(claims["license_id"]))
    try:
        authoritative_license = await get_authoritative_license_state(
            license_id,
            business_id,
            supabase_user["id"],
        )
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    if authoritative_license["status"] != "active":
        raise HTTPException(status_code=403, detail="An active license is required to set up cloud storage")
    metadata = supabase_user.get("user_metadata")
    profile_name = metadata.get("business_name") if isinstance(metadata, dict) else None
    requested_name = body.business_name or (profile_name if isinstance(profile_name, str) else "")
    business_name = requested_name.strip() or "Huzaifa Bytes"
    permissions = {area: True for area in ACCESS_AREAS}
    try:
        with get_pool().connection() as connection:
            with connection.transaction():
                existing_business = connection.execute(
                    "SELECT license_id FROM public.businesses WHERE id = %s FOR UPDATE",
                    (business_id,),
                ).fetchone()
                if existing_business and str(existing_business["license_id"]) != license_id:
                    raise HTTPException(status_code=409, detail="The licensed business is already linked to another license")
                member_count = connection.execute(
                    "SELECT count(*) AS count FROM public.memberships WHERE business_id = %s",
                    (business_id,),
                ).fetchone()["count"]
                if int(member_count) > 0:
                    raise HTTPException(status_code=409, detail="Business setup has already been completed")
                user_membership_count = connection.execute(
                    "SELECT count(*) AS count FROM public.memberships WHERE auth_user_id = %s",
                    (supabase_user["id"],),
                ).fetchone()["count"]
                if int(user_membership_count) > 0:
                    raise HTTPException(status_code=409, detail="This account is already linked to a POS business")

                connection.execute(
                    """
                    INSERT INTO public.businesses (
                      id, name, owner_auth_user_id, customer_id, license_id, license_status, license_expires_at,
                      license_updated_at, license_deactivated_at,
                      local_database_identity, license_entitlement
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                      name = EXCLUDED.name,
                      owner_auth_user_id = EXCLUDED.owner_auth_user_id,
                      customer_id = EXCLUDED.customer_id,
                      license_id = EXCLUDED.license_id,
                      license_status = EXCLUDED.license_status,
                      license_expires_at = EXCLUDED.license_expires_at,
                      license_updated_at = EXCLUDED.license_updated_at,
                      license_deactivated_at = EXCLUDED.license_deactivated_at,
                      local_database_identity = EXCLUDED.local_database_identity,
                      license_entitlement = EXCLUDED.license_entitlement,
                      updated_at = now()
                    """,
                    (
                        business_id,
                        business_name,
                        supabase_user["id"],
                        claims["customer_id"],
                        license_id,
                        claims["status"],
                        claims["license_expires_at"],
                        claims.get("license_updated_at"),
                        claims.get("deactivated_at"),
                        claims["local_database_identity"],
                        body.entitlement,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO public.memberships (
                      business_id, auth_user_id, login_id, auth_email, role, permissions
                    )
                    VALUES (%s, %s, %s, %s, 'admin', %s)
                    """,
                    (business_id, supabase_user["id"], body.login_id.strip(), email.strip().lower(), Jsonb(permissions)),
                )
                connection.execute(
                    """
                    INSERT INTO public.shop_settings (business_id, shop_name)
                    VALUES (%s, %s)
                    ON CONFLICT (business_id) DO NOTHING
                    """,
                    (business_id, business_name),
                )
                connection.execute(
                    "INSERT INTO public.receipt_counters (business_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (business_id,),
                )
    except errors.UniqueViolation as error:
        raise HTTPException(status_code=409, detail="The licensed business or login ID is already in use") from error
    clear_license_cache(license_id)

    permissions = normalize_permissions("admin", permissions)
    user = UserContext(
        auth_user_id=supabase_user["id"],
        business_id=business_id,
        membership_id=0,
        login_id=body.login_id.strip(),
        role="admin",
        permissions=permissions,
        is_active=True,
    )
    with get_pool().connection() as connection:
        membership = connection.execute(
            """
            SELECT id FROM public.memberships
            WHERE business_id = %s AND auth_user_id = %s
            """,
            (business_id, supabase_user["id"]),
        ).fetchone()
    if membership is None:
        raise RuntimeError("Business administrator membership was not created")
    user = UserContext(
        auth_user_id=user.auth_user_id,
        business_id=user.business_id,
        membership_id=int(membership["id"]),
        login_id=user.login_id,
        role=user.role,
        permissions=user.permissions,
        is_active=True,
    )
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        "pos_session",
        token,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/api",
        max_age=3600,
    )
    return {"user": _serialize_user(user), "sessionToken": token}


@router.get("/me")
def get_me(user: CurrentUser) -> dict[str, Any]:
    return {"user": _serialize_user(user)}


@router.post("/logout")
async def logout(
    response: Response,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, bool]:
    response.delete_cookie("pos_session", path="/api", secure=True, httponly=True, samesite="lax")
    if not authorization:
        return {"success": True}
    if not authorization.lower().startswith("bearer "):
        return {"success": True}
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            result = await client.post(
                f"{settings.supabase_url}/auth/v1/logout",
                headers={
                    "apikey": settings.supabase_anon_key,
                    "Authorization": authorization,
                },
            )
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Authentication service is unavailable") from error
    if result.status_code not in (200, 204):
        raise HTTPException(status_code=401, detail="Session expired or invalid")
    return {"success": True}
