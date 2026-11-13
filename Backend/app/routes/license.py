from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Any
import uuid

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from app.database import get_pool
from app.license import clear_license_cache, get_authoritative_license_state, verify_license_entitlement
from app.routes.auth import _bearer_token, _supabase_user

router = APIRouter()


class EntitlementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entitlement: str = Field(min_length=1, max_length=16_384)


@router.get("/status")
async def license_status(
    authorization: Annotated[str | None, Header()] = None,
    x_business_id: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    if not authorization:
        return {"licensed": False, "status": "validation-required"}
    user = await _supabase_user(_bearer_token(authorization))
    with get_pool().connection() as connection:
        rows = connection.execute(
            """
            SELECT b.id AS business_id, b.license_id, b.owner_auth_user_id, b.customer_id
            FROM public.memberships AS m
            JOIN public.businesses AS b ON b.id = m.business_id
            WHERE m.auth_user_id = %s
            ORDER BY m.id
            """,
            (user["id"],),
        ).fetchall()
    if x_business_id:
        rows = [row for row in rows if str(row["business_id"]) == x_business_id]
    if len(rows) != 1:
        if len(rows) > 1:
            raise HTTPException(status_code=400, detail="Select a business using the X-Business-ID header")
        return {"licensed": False, "status": "validation-required"}
    row = rows[0]
    if row["license_id"] is None or row["owner_auth_user_id"] is None:
        return {"licensed": False, "status": "validation-required"}
    try:
        authoritative = await get_authoritative_license_state(
            str(row["license_id"]),
            str(row["business_id"]),
            str(row["owner_auth_user_id"]),
        )
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    now = datetime.now(timezone.utc)
    status = str(authoritative["status"])
    expires_at = authoritative.get("expires_at")
    deactivated_value = authoritative.get("deactivated_at")
    deactivated_at = datetime.fromisoformat(deactivated_value.replace("Z", "+00:00")) if deactivated_value else None
    grace_until = deactivated_at + timedelta(hours=12) if deactivated_at else None
    grace_access = bool(authoritative["grace"])
    return {
        "licensed": status == "active",
        "status": status,
        "customerId": row["customer_id"],
        "shopId": str(row["business_id"]),
        "licenseId": str(row["license_id"]),
        "expiresAt": expires_at,
        "licenseUpdatedAt": authoritative.get("updated_at"),
        "deactivatedAt": deactivated_at.isoformat() if deactivated_at else None,
        "deactivationGraceUntil": grace_until.isoformat() if grace_until else None,
        "graceAccess": grace_access,
        "serverTime": now.isoformat(),
    }


@router.post("/entitlement")
def update_license_entitlement(body: EntitlementRequest) -> dict[str, Any]:
    claims = verify_license_entitlement(body.entitlement, allow_non_active=True)
    if not claims:
        raise HTTPException(status_code=401, detail="The license validation response is invalid or expired")
    business_id = str(uuid.UUID(claims["shop_id"]))
    license_id = str(uuid.UUID(claims["license_id"]))
    with get_pool().connection() as connection:
        with connection.transaction():
            existing = connection.execute(
                """
                SELECT license_id, license_entitlement
                FROM public.businesses
                WHERE id = %s
                FOR UPDATE
                """,
                (business_id,),
            ).fetchone()
            if existing and str(existing["license_id"]) != license_id:
                raise HTTPException(status_code=409, detail="The business is linked to a different license")
            if existing:
                prior = verify_license_entitlement(
                    existing["license_entitlement"],
                    allow_non_active=True,
                )
                if prior and claims["server_time"] < prior["server_time"]:
                    raise HTTPException(status_code=401, detail="This license response is older than the cached server state")
                connection.execute(
                    """
                    UPDATE public.businesses
                    SET license_status = %s,
                        customer_id = %s,
                        license_expires_at = %s,
                        license_updated_at = %s,
                        license_deactivated_at = %s,
                        local_database_identity = %s,
                        license_entitlement = %s,
                        updated_at = now()
                    WHERE id = %s AND license_id = %s
                    """,
                    (
                        claims["status"],
                        claims["customer_id"],
                        claims["license_expires_at"],
                        claims.get("license_updated_at"),
                        claims.get("deactivated_at"),
                        claims["local_database_identity"],
                        body.entitlement,
                        business_id,
                        license_id,
                    ),
                )
                clear_license_cache(license_id)
    return {
        "licensed": claims["status"] == "active",
        "status": claims["status"],
        "customerId": claims["customer_id"],
        "shopId": claims["shop_id"],
        "licenseId": claims["license_id"],
        "expiresAt": claims["license_expires_at"],
        "offlineUntil": datetime.fromtimestamp(claims["exp"], timezone.utc).isoformat(),
        "licenseUpdatedAt": claims.get("license_updated_at"),
        "deactivatedAt": claims.get("deactivated_at"),
        "serverTime": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/revoke")
def revoke_license(response: Response) -> dict[str, bool]:
    response.delete_cookie("pos_session", path="/api", secure=True, httponly=True, samesite="lax")
    return {"success": True}
