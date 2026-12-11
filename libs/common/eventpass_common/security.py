"""JWT for users and an API key for service-to-service calls.

- auth-service signs access tokens (HS256) with JWT_SECRET;
  the gateway and every service verify them with the same secret (from the Kubernetes Secret).
- /internal/* endpoints (reserve seats, charge a payment) are not reachable through the
  gateway and additionally require the X-Internal-Key header = INTERNAL_API_KEY.
"""

import hmac
import time
from dataclasses import dataclass

import jwt
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .settings import env

ISSUER = "eventpass-auth"
ALGORITHM = "HS256"


@dataclass(frozen=True)
class Principal:
    user_id: int
    email: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def create_access_token(user_id: int, email: str, role: str, ttl_seconds: int) -> str:
    now = int(time.time())
    claims = {"sub": str(user_id), "email": email, "role": role, "iss": ISSUER,
              "iat": now, "exp": now + ttl_seconds}
    return jwt.encode(claims, env("JWT_SECRET", required=True), algorithm=ALGORITHM)


def decode_access_token(token: str) -> Principal:
    """Raises jwt.PyJWTError for a bad, expired or foreign token."""
    claims = jwt.decode(token, env("JWT_SECRET", required=True), algorithms=[ALGORITHM],
                        issuer=ISSUER, options={"require": ["exp", "sub", "iss"]})
    return Principal(int(claims["sub"]), claims.get("email", ""), claims.get("role", "user"))


_bearer = HTTPBearer(auto_error=False)


async def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> Principal:
    if creds is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token",
                            headers={"WWW-Authenticate": "Bearer"})
    try:
        return decode_access_token(creds.credentials)
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token",
                            headers={"WWW-Authenticate": "Bearer"}) from exc


async def admin_user(user: Principal = Depends(current_user)) -> Principal:
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin role required")
    return user


async def internal_caller(x_internal_key: str | None = Header(default=None)) -> None:
    expected = env("INTERNAL_API_KEY", required=True)
    if not x_internal_key or not hmac.compare_digest(x_internal_key, expected):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Internal endpoint")
