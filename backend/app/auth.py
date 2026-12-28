import time
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import httpx

security = HTTPBearer()

# We fetch the public keys from Keycloak to verify the JWT signature
JWKS_URL = "http://keycloak:8080/realms/returnguard/protocol/openid-connect/certs"
JWKS_TTL_SECONDS = 300

_jwks_cache: dict | None = None
_jwks_fetched_at: float = 0.0


async def _get_jwks(force_refresh: bool = False) -> dict:
    global _jwks_cache, _jwks_fetched_at
    now = time.monotonic()
    if not force_refresh and _jwks_cache and (now - _jwks_fetched_at) < JWKS_TTL_SECONDS:
        return _jwks_cache

    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(JWKS_URL)
        resp.raise_for_status()
        _jwks_cache = resp.json()
        _jwks_fetched_at = now
        return _jwks_cache


def _find_rsa_key(jwks: dict, kid: str | None) -> dict:
    for key in jwks.get("keys", []):
        if key.get("kid") == kid:
            return {
                "kty": key["kty"],
                "kid": key["kid"],
                "use": key["use"],
                "n": key["n"],
                "e": key["e"],
            }
    return {}


async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    token = credentials.credentials
    try:
        # 1. Get the key ID from our token header
        unverified_header = jwt.get_unverified_header(token)
        kid = unverified_header.get("kid")

        # 2. Look up matching public key in cached JWKS (refresh once if missing)
        jwks = await _get_jwks()
        rsa_key = _find_rsa_key(jwks, kid)
        if not rsa_key:
            jwks = await _get_jwks(force_refresh=True)
            rsa_key = _find_rsa_key(jwks, kid)

        if not rsa_key:
            raise Exception("Public key not found.")

        # 3. Verify the token
        payload = jwt.decode(
            token,
            key=jwt.algorithms.RSAAlgorithm.from_jwk(rsa_key),
            algorithms=["RS256"],
            audience="account",
            options={"verify_aud": False} # Simplified for local dev
        )
        return payload
    except Exception as e:
        print(f"Auth error: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid authentication credentials: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )

def require_reviewer(current_user: dict = Depends(get_current_user)) -> dict:
    roles = current_user.get("realm_access", {}).get("roles", [])
    if "reviewer" not in roles and "admin" not in roles:
        raise HTTPException(status_code=403, detail="Reviewer or admin role required")
    return current_user