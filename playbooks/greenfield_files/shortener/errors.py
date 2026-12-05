"""Domain errors. Each error knows its HTTP status so the API layer stays thin."""


class ShortenerError(Exception):
    http_status = 500
    error_code = "internal_error"

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.error_code)
        self.message = message or self.error_code


class ValidationError(ShortenerError):
    http_status = 400
    error_code = "invalid_request"


class NotFound(ShortenerError):
    http_status = 404
    error_code = "not_found"


class AliasConflict(ShortenerError):
    http_status = 409
    error_code = "alias_conflict"
