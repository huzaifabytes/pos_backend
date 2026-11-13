from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any
from uuid import UUID

import httpx
import jwt

from app.settings import get_settings

MAX_ACTIVE_LEASE_SECONDS = 30 * 24 * 60 * 60
MAX_DEACTIVATED_LEASE_SECONDS = 12 * 60 * 60
LICENSE_CACHE_SECONDS = 15
_license_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def verify_license_entitlement(token: Any, *, allow_non_active: bool = False) -> dict[str, Any] | None:
    if not isinstance(token, str) or not token or len(token) > 16_384:
        return None
    settings = get_settings()
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "ES256":
            return None
        claims = jwt.decode(
            token,
            settings.license_verification_public_key,
            algorithms=["ES256"],
            issuer="huzaifa-bytes-license",
            options={"require": ["sub", "iss", "iat", "exp"], "verify_aud": False},
            leeway=60,
        )
    except (jwt.PyJWTError, ValueError, TypeError):
        return None

    required_strings = ("sub", "shop_id", "license_id", "customer_id", "local_database_identity", "installation_nonce")
    if any(not isinstance(claims.get(name), str) or not claims[name] for name in required_strings):
        return None
    try:
        UUID(claims["shop_id"])
        UUID(claims["license_id"])
        UUID(claims["local_database_identity"])
    except ValueError:
        return None
    status = claims.get("status")
    valid_statuses = {"pending", "active", "deactivated", "expired", "invalid", "suspended", "revoked"}
    if status not in valid_statuses or (not allow_non_active and status != "active"):
        return None
    issued_at = claims.get("iat")
    expiry = claims.get("exp")
    server_time = claims.get("server_time")
    if not isinstance(issued_at, int) or isinstance(issued_at, bool):
        return None
    if not isinstance(expiry, int) or isinstance(expiry, bool):
        return None
    if not isinstance(server_time, int) or abs(issued_at - server_time) > 1:
        return None
    if issued_at > int(datetime.now(timezone.utc).timestamp()) + 60:
        return None
    max_lease = MAX_DEACTIVATED_LEASE_SECONDS if status == "deactivated" else MAX_ACTIVE_LEASE_SECONDS
    if expiry <= issued_at or expiry - issued_at > max_lease:
        return None
    if not isinstance(claims.get("license_expires_at"), (str, type(None))):
        return None
    if claims.get("license_expires_at") is not None:
        try:
            datetime.fromisoformat(claims["license_expires_at"].replace("Z", "+00:00"))
        except ValueError:
            return None
    if status == "deactivated":
        deactivated_at = claims.get("deactivated_at")
        if not isinstance(deactivated_at, str):
            return None
        try:
            deactivated = datetime.fromisoformat(deactivated_at.replace("Z", "+00:00"))
        except ValueError:
            return None
        if expiry > int(deactivated.timestamp()) + MAX_DEACTIVATED_LEASE_SECONDS:
            return None
    return claims


async def get_authoritative_license_state(
    license_id: str,
    business_id: str,
    owner_auth_user_id: str,
) -> dict[str, Any]:
    cache_key = f"{license_id}:{business_id}:{owner_auth_user_id}"
    cached = _license_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < LICENSE_CACHE_SECONDS:
        return cached[1]
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(
                f"{settings.supabase_url}/rest/v1/licenses",
                params={
                    "id": f"eq.{license_id}",
                    "select": "profile_id,shop_id,status,expires_at,deactivated_at,updated_at",
                    "limit": "1",
                },
                headers={
                    "apikey": settings.supabase_service_role_key,
                    "Authorization": f"Bearer {settings.supabase_service_role_key}",
                },
            )
    except httpx.HTTPError as error:
        raise RuntimeError("The licensing service is unavailable") from error
    if response.status_code != 200:
        raise RuntimeError("The licensing service could not verify the POS license")
    rows = response.json()
    if not isinstance(rows, list) or not rows:
        state = {"status": "invalid", "grace": False}
    else:
        row = rows[0]
        if str(row.get("profile_id")) != owner_auth_user_id or str(row.get("shop_id")) != business_id:
            state = {"status": "invalid", "grace": False}
        else:
            now = datetime.now(timezone.utc)
            status = str(row.get("status", "invalid"))
            expires_at = row.get("expires_at")
            try:
                expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00")) if expires_at else None
            except (AttributeError, ValueError):
                expiry = now
            if status == "active" and (expiry is None or expiry > now):
                state = {
                    "status": "active",
                    "grace": False,
                    "expires_at": expires_at,
                    "deactivated_at": row.get("deactivated_at"),
                    "updated_at": row.get("updated_at"),
                }
            else:
                if status == "active":
                    status = "expired"
                deactivated_at = row.get("deactivated_at")
                try:
                    deactivated = datetime.fromisoformat(deactivated_at.replace("Z", "+00:00")) if deactivated_at else None
                except (AttributeError, ValueError):
                    deactivated = None
                grace = (
                    status == "suspended"
                    and deactivated is not None
                    and deactivated <= now
                    and deactivated.timestamp() + MAX_DEACTIVATED_LEASE_SECONDS > now.timestamp()
                )
                state = {
                    "status": "deactivated" if grace else status,
                    "grace": grace,
                    "expires_at": expires_at,
                    "deactivated_at": row.get("deactivated_at"),
                    "updated_at": row.get("updated_at"),
                }
    _license_cache[cache_key] = (time.monotonic(), state)
    return state


def clear_license_cache(license_id: str) -> None:
    for key in tuple(_license_cache):
        if key.startswith(f"{license_id}:"):
            _license_cache.pop(key, None)
