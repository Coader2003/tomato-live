import os
import time

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer

secret = os.environ["JWT_SECRET"]
if len(secret.encode()) < 32:
    raise RuntimeError("Set JWT_SECRET to at least 32 random bytes")
bearer = HTTPBearer(auto_error=False)


def require(condition, code=409, msg="Conflict"):
    if not condition:
        raise HTTPException(code, msg)


def token(subject, role):
    return jwt.encode(
        dict(sub=subject, role=role, exp=int(time.time()) + 86400),
        secret,
        algorithm="HS256",
    )


async def identity(credentials=Depends(bearer)):
    require(credentials, 401, "Bearer token required")
    try:
        return jwt.decode(
            credentials.credentials,
            secret,
            algorithms=["HS256"],
            options={"require": ["exp", "sub", "role"]},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid or expired token")


def permit(user, role, subject=None):
    require(
        user["role"] == "admin"
        or (user["role"] == role and (subject is None or user["sub"] == subject)),
        403,
        "Forbidden",
    )


if __name__ == "__main__":
    print(token("operator", "admin"))
