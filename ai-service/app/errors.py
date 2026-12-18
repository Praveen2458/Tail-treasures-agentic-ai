class BackendClientError(Exception):
    """Base class for safe backend-client failures."""

    status_code = 502
    error_code = "backend_error"

    def __init__(self, message: str = "Backend request failed") -> None:
        super().__init__(message)
        self.message = message


class BackendAuthenticationError(BackendClientError):
    status_code = 401
    error_code = "backend_authentication_failed"

    def __init__(self, message: str = "Backend rejected the supplied credentials") -> None:
        super().__init__(message)


class BackendUnavailableError(BackendClientError):
    status_code = 503
    error_code = "backend_unavailable"

    def __init__(self, message: str = "Backend is unavailable") -> None:
        super().__init__(message)


class BackendResponseError(BackendClientError):
    status_code = 502
    error_code = "backend_response_invalid"

    def __init__(self, message: str = "Backend returned an invalid response") -> None:
        super().__init__(message)


class BackendWriteError(BackendClientError):
    status_code = 502
    error_code = "backend_write_failed"

    def __init__(self, message: str = "Backend rejected the write operation") -> None:
        super().__init__(message)
