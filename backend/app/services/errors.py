class DomainError(Exception):
    """Business rule violation. `status` maps to an HTTP status code."""

    status = 400

    def __init__(self, message: str, *, code: str = "invalid", status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        if status is not None:
            self.status = status


class NotFound(DomainError):
    status = 404


class Conflict(DomainError):
    status = 409


class Invalid(DomainError):
    status = 422
