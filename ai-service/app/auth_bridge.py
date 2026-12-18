from dataclasses import dataclass
from typing import Annotated, Optional

from fastapi import Depends, Header, HTTPException, Request

from app.backend_client import BackendClient
from app.schemas.auth import CurrentUser

AuthorizationHeader = Annotated[Optional[str], Header()]


@dataclass
class AuthContext:
    user: CurrentUser
    bearer_token: str


def extract_bearer_token(authorization: Optional[str]) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization bearer token")

    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail="Authorization header must use Bearer authentication",
        )

    return token.strip()


def get_backend_client(request: Request) -> BackendClient:
    settings = request.app.state.settings
    return BackendClient(
        base_url=settings.backend_base_url,
        timeout_seconds=settings.backend_timeout_seconds,
        client=request.app.state.http_client,
    )


BackendClientDep = Annotated[BackendClient, Depends(get_backend_client)]


async def get_current_identity(
    backend_client: BackendClientDep,
    authorization: AuthorizationHeader = None,
) -> CurrentUser:
    token = extract_bearer_token(authorization)
    return await backend_client.get_current_user(token)


async def get_auth_context(
    identity: CurrentUser = Depends(get_current_identity),
    authorization: AuthorizationHeader = None,
) -> AuthContext:
    return AuthContext(
        user=identity,
        bearer_token=extract_bearer_token(authorization),
    )


CurrentIdentityDep = Annotated[CurrentUser, Depends(get_current_identity)]
AuthContextDep = Annotated[AuthContext, Depends(get_auth_context)]
