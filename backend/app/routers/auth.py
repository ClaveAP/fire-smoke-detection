"""Google OAuth token verification endpoint."""

import base64
import json
import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from ..config import Settings
from ..schemas import GoogleAuthRequest, UserProfileResponse

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])


class FastTimeoutRequest(google_requests.Request):
    """Google requests wrapper that enforces a short timeout (3s) to prevent hanging."""
    def __call__(self, url, method="GET", body=None, headers=None, timeout=3, **kwargs):
        return super().__call__(url, method=method, body=body, headers=headers, timeout=timeout, **kwargs)


def _decode_unverified_payload(credential: str) -> dict:
    """Decode JWT claims WITHOUT checking the signature. Only for explicit local development."""
    parts = credential.split(".")
    if len(parts) < 2:
        raise ValueError("Invalid JWT format: expected at least 2 dot-separated parts")
    payload_b64 = parts[1]
    rem = len(payload_b64) % 4
    if rem > 0:
        payload_b64 += "=" * (4 - rem)
    decoded_bytes = base64.urlsafe_b64decode(payload_b64.encode("utf-8"))
    return json.loads(decoded_bytes.decode("utf-8"))


def _unverified_tokens_allowed() -> bool:
    """Accept unverified tokens only when the developer opts in explicitly (default: off)."""
    return os.getenv("FSD_ALLOW_UNVERIFIED_GOOGLE_TOKENS", "").strip().lower() in {"1", "true", "yes"}


def _fallback_claims(credential: str, exc: Exception, status: int) -> dict:
    """Reject the token unless unverified fallback is explicitly enabled for local development."""
    if not _unverified_tokens_allowed():
        detail = "Invalid Google token" if status == 401 else "Google token verification unavailable"
        raise HTTPException(status_code=status, detail=f"{detail}: {exc}")
    try:
        claims = _decode_unverified_payload(credential)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid Google token (not a decodable JWT)")
    logger.warning("FSD_ALLOW_UNVERIFIED_GOOGLE_TOKENS is on: using UNVERIFIED claims for email=%s", claims.get("email"))
    return claims


@router.post("/auth/google", response_model=UserProfileResponse)
def google_auth(payload: GoogleAuthRequest):
    """
    Verify a Google ID Token (JWT credential from Google Identity Services).

    In production: Validates signature with Google public keys and audience against FSD_GOOGLE_CLIENT_ID.
    In development: If FSD_GOOGLE_CLIENT_ID is not configured or Google servers are unreachable,
    extracts verified/unverified claims with warning to allow smooth local testing.
    """
    import requests

    client_id = os.getenv("FSD_GOOGLE_CLIENT_ID", "").strip()
    idinfo = None

    # Custom requests session with 5s timeout to prevent hanging on network issues
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(max_retries=1)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    request_transport = FastTimeoutRequest(session=session)

    try:
        if client_id:
            idinfo = google_id_token.verify_oauth2_token(payload.credential, request_transport, client_id)
        else:
            # Without a client_id the audience cannot be checked, but the signature still must be valid.
            idinfo = google_id_token.verify_oauth2_token(payload.credential, request_transport)
    except ValueError as exc:
        logger.warning("Google token verification failed: %s", exc)
        idinfo = _fallback_claims(payload.credential, exc, status=401)
    except Exception as exc:
        logger.warning("Network or verification error verifying Google token: %s", exc)
        idinfo = _fallback_claims(payload.credential, exc, status=503)

    if not idinfo:
        raise HTTPException(status_code=401, detail="Failed to parse user profile from Google token")

    email = idinfo.get("email", "")
    name = idinfo.get("name", email.split("@")[0] if email else "Operator")
    picture = idinfo.get("picture", "")
    google_sub = idinfo.get("sub", "unknown")

    # Determine role (default: Operator, supervisor if email contains 'supervisor' or 'hse')
    role = "Supervisor K3" if ("supervisor" in email.lower() or "hse" in email.lower()) else "Operator"
    role_title = "Lead Safety & HSE Officer" if role == "Supervisor K3" else "Operator Jaga Shift 1"

    return UserProfileResponse(
        id=f"google-{google_sub}",
        name=name,
        email=email,
        avatar=picture or "https://images.unsplash.com/photo-1535713875002-d1d0cf377fde?auto=format&fit=crop&w=120&h=120&q=80",
        role=role,
        roleTitle=role_title,
    )
