from typing import Any, Dict, Optional

import httpx
from pydantic import ValidationError

from app.errors import (
    BackendAuthenticationError,
    BackendResponseError,
    BackendUnavailableError,
)
from app.schemas.auth import CurrentUser


class BackendClient:
    """Small async wrapper for user-scoped calls to the existing Express backend."""

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 10.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._client = client

    async def _get(self, path: str, headers: Dict[str, str]) -> httpx.Response:
        url = f"{self.base_url}{path}"
        if self._client is not None:
            return await self._client.get(url, headers=headers)

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            return await client.get(url, headers=headers)

    async def get_current_user(self, token: str) -> CurrentUser:
        if not token:
            raise BackendAuthenticationError("Missing bearer token")

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

        try:
            response = await self._get("/api/auth/current", headers=headers)
        except httpx.TimeoutException as exc:
            raise BackendUnavailableError("Backend authentication request timed out") from exc
        except httpx.RequestError as exc:
            raise BackendUnavailableError("Could not reach the backend") from exc

        if response.status_code in (401, 403):
            raise BackendAuthenticationError()
        if response.status_code >= 500:
            raise BackendUnavailableError("Backend returned a server error")
        if response.status_code != 200:
            raise BackendResponseError(
                f"Backend returned unexpected authentication status {response.status_code}"
            )

        payload = self._parse_json(response)
        user_payload: Any = payload.get("user") if isinstance(payload, dict) else None
        if not isinstance(user_payload, dict):
            raise BackendResponseError("Backend identity response did not contain a user object")

        try:
            return CurrentUser.model_validate(user_payload)
        except ValidationError as exc:
            raise BackendResponseError("Backend identity response had an invalid user shape") from exc

    @staticmethod
    def _parse_json(response: httpx.Response) -> Dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise BackendResponseError("Backend returned non-JSON identity response") from exc

        if not isinstance(payload, dict):
            raise BackendResponseError("Backend identity response was not a JSON object")
        return payload
