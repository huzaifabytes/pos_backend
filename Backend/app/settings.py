from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_url: str
    supabase_url: str
    supabase_anon_key: str
    supabase_service_role_key: str
    allowed_origins: tuple[str, ...]
    license_verification_public_key: str


@lru_cache
def get_settings() -> Settings:
    database_url = os.getenv("DATABASE_URL", "").strip()
    supabase_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    anon_key = os.getenv("SUPABASE_ANON_KEY", "").strip()
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    missing = [
        name
        for name, value in (
            ("DATABASE_URL", database_url),
            ("SUPABASE_URL", supabase_url),
            ("SUPABASE_ANON_KEY", anon_key),
            ("SUPABASE_SERVICE_ROLE_KEY", service_key),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")
    inline_license_key = os.getenv("POS_LICENSE_VERIFY_PUBLIC_KEY", "").replace("\\n", "\n").strip()
    key_path = Path(os.getenv("POS_LICENSE_VERIFY_PUBLIC_KEY_FILE", "license-verification-public.pem"))
    if not key_path.is_absolute():
        key_path = Path(__file__).resolve().parents[1] / key_path
    try:
        license_key = inline_license_key or key_path.read_text(encoding="utf-8")
    except OSError as error:
        raise RuntimeError("The POS license verification public key is unavailable") from error
    origins = tuple(
        origin.strip().rstrip("/")
        for origin in os.getenv("ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    )
    return Settings(
        database_url=database_url,
        supabase_url=supabase_url,
        supabase_anon_key=anon_key,
        supabase_service_role_key=service_key,
        allowed_origins=origins,
        license_verification_public_key=license_key,
    )
