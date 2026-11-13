import asyncio
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from datetime import datetime, timedelta, timezone

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.license import get_authoritative_license_state, verify_license_entitlement
from app.settings import Settings


class LicenseEntitlementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        public_key = self.private_key.public_key().public_bytes(
            Encoding.PEM,
            PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        self.settings = Settings(
            database_url="postgresql://unused",
            supabase_url="https://unused.example",
            supabase_anon_key="unused",
            supabase_service_role_key="unused",
            allowed_origins=(),
            license_verification_public_key=public_key,
        )

    def make_token(self, **overrides: object) -> str:
        now = int(time.time())
        claims = {
            "iss": "huzaifa-bytes-license",
            "sub": str(uuid4()),
            "iat": now,
            "exp": now + 3600,
            "server_time": now,
            "status": "active",
            "shop_id": str(uuid4()),
            "license_id": str(uuid4()),
            "customer_id": "customer-1",
            "local_database_identity": str(uuid4()),
            "installation_nonce": str(uuid4()),
            "license_expires_at": None,
        }
        claims.update(overrides)
        return jwt.encode(claims, self.private_key, algorithm="ES256")

    def test_accepts_signed_active_entitlement(self) -> None:
        token = self.make_token()
        with patch("app.license.get_settings", return_value=self.settings):
            claims = verify_license_entitlement(token)
        self.assertIsNotNone(claims)
        self.assertEqual(claims["status"], "active")

    def test_rejects_non_active_and_wrong_issuer_entitlements(self) -> None:
        with patch("app.license.get_settings", return_value=self.settings):
            self.assertIsNone(verify_license_entitlement(self.make_token(status="pending")))
            self.assertIsNone(verify_license_entitlement(self.make_token(iss="another-issuer")))

    def test_expired_supabase_license_is_not_treated_as_active(self) -> None:
        owner_id = str(uuid4())
        business_id = str(uuid4())
        license_id = str(uuid4())
        expired_at = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

        class FakeResponse:
            status_code = 200

            def json(self) -> list[dict[str, str]]:
                return [{
                    "profile_id": owner_id,
                    "shop_id": business_id,
                    "status": "active",
                    "expires_at": expired_at,
                    "deactivated_at": "",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }]

        class FakeClient:
            async def __aenter__(self) -> "FakeClient":
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

            async def get(self, *_args: object, **_kwargs: object) -> FakeResponse:
                return FakeResponse()

        with (
            patch("app.license.get_settings", return_value=self.settings),
            patch("app.license.httpx.AsyncClient", return_value=FakeClient()),
        ):
            state = asyncio.run(get_authoritative_license_state(license_id, business_id, owner_id))
        self.assertEqual(state["status"], "expired")
        self.assertFalse(state["grace"])
