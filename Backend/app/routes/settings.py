from __future__ import annotations

import base64
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.dependencies import TenantConnection, UserContext, require_permission
router = APIRouter()


class SettingsBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    shop_name: str = Field(alias="shopName", min_length=1, max_length=160)
    shop_address: str | None = Field(default=None, alias="shopAddress", max_length=500)
    shop_phone: str | None = Field(default=None, alias="shopPhone", max_length=80)
    shop_email: str | None = Field(default=None, alias="shopEmail", max_length=254)
    footer_message: str | None = Field(default="Thank you for your business!", alias="footerMessage", max_length=500)
    currency: str = Field(default="PKR", min_length=1, max_length=8)
    expiry_warning_days: int = Field(default=30, alias="expiryWarningDays", ge=0, le=365)
    receipt_format: str = Field(default="thermal", alias="receiptFormat")

    @field_validator("receipt_format")
    @classmethod
    def validate_receipt_format(cls, value: str) -> str:
        if value not in ("thermal", "invoice"):
            raise ValueError("Receipt format must be thermal or invoice")
        return value


class LogoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    logo_data_url: str = Field(alias="logoDataUrl", min_length=1, max_length=1_400_000)


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "shopName": row["shop_name"],
        "shopAddress": row["shop_address"],
        "shopPhone": row["shop_phone"],
        "shopEmail": row["shop_email"],
        "footerMessage": row["footer_message"],
        "currency": row["currency"],
        "expiryWarningDays": int(row["expiry_warning_days"]),
        "receiptFormat": row["receipt_format"],
        "logoDataUrl": row["logo_data_url"],
    }


def _get_settings(connection: Any) -> dict[str, Any]:
    row = connection.execute(
        "SELECT * FROM public.shop_settings"
    ).fetchone()
    if row:
        return _serialize(row)
    return {
        "shopName": "Huzaifa Bytes", "shopAddress": None, "shopPhone": None,
        "shopEmail": None, "footerMessage": "Thank you for your business!",
        "currency": "PKR", "expiryWarningDays": 30, "receiptFormat": "thermal",
        "logoDataUrl": None,
    }


@router.get("/settings")
def get_settings(
    connection: TenantConnection,
    _user: UserContext = Depends(require_permission("settings", "sales", "history", "purchase", "suppliers")),
) -> dict[str, Any]:
    return _get_settings(connection)


@router.put("/settings")
def update_settings(
    body: SettingsBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("settings")),
) -> dict[str, Any]:
    if body.receipt_format not in ("thermal", "invoice"):
        raise HTTPException(status_code=400, detail="Receipt format must be thermal or invoice")
    name = body.shop_name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Shop name is required")
    connection.execute(
        """
        INSERT INTO public.shop_settings (
          business_id, shop_name, shop_address, shop_phone, shop_email, footer_message,
          currency, expiry_warning_days, receipt_format
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (business_id) DO UPDATE SET
          shop_name = EXCLUDED.shop_name, shop_address = EXCLUDED.shop_address,
          shop_phone = EXCLUDED.shop_phone, shop_email = EXCLUDED.shop_email,
          footer_message = EXCLUDED.footer_message, currency = EXCLUDED.currency,
          expiry_warning_days = EXCLUDED.expiry_warning_days,
          receipt_format = EXCLUDED.receipt_format, updated_at = now()
        """,
        (
            user.business_id, name, body.shop_address, body.shop_phone, body.shop_email,
            body.footer_message, body.currency.strip(), body.expiry_warning_days, body.receipt_format,
        ),
    )
    return _get_settings(connection)


def _logo(value: str) -> str:
    match = re.fullmatch(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})", value)
    if not match:
        raise HTTPException(status_code=400, detail="Choose a PNG, JPEG, or WebP logo up to 1 MB")
    try:
        image = base64.b64decode(match.group(2), validate=True)
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Choose a valid PNG, JPEG, or WebP image") from error
    valid = (
        match.group(1) == "png" and image.startswith(b"\x89PNG\r\n\x1a\n")
        or match.group(1) == "jpeg" and image.startswith(b"\xff\xd8\xff")
        or match.group(1) == "webp" and len(image) >= 12 and image[:4] == b"RIFF" and image[8:12] == b"WEBP"
    )
    if not valid or len(image) > 1_000_000:
        raise HTTPException(status_code=400, detail="Choose a valid PNG, JPEG, or WebP image up to 1 MB")
    return value


@router.put("/settings/logo")
def save_logo(
    body: LogoBody,
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("settings")),
) -> dict[str, Any]:
    value = _logo(body.logo_data_url)
    connection.execute(
        """
        INSERT INTO public.shop_settings (business_id, shop_name, logo_data_url)
        VALUES (%s, 'Huzaifa Bytes', %s)
        ON CONFLICT (business_id) DO UPDATE SET logo_data_url = EXCLUDED.logo_data_url, updated_at = now()
        """,
        (user.business_id, value),
    )
    return _get_settings(connection)


@router.delete("/settings/logo")
def remove_logo(
    connection: TenantConnection,
    user: UserContext = Depends(require_permission("settings")),
) -> dict[str, Any]:
    connection.execute(
        "UPDATE public.shop_settings SET logo_data_url = NULL, updated_at = now()",
    )
    return _get_settings(connection)
