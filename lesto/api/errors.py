"""API errors (ADR-0009 §5, A.1, A.2).

One exception for both APIs. The frozen legacy /api reads only `status` and `message`, exactly as before, so its
responses don't change. v1 builds its envelope from the rest:

    {"error": {"code", "message", "field"?, "details"?, "scope"?, "request_id"}}

- `code`: the stable machine code; derived from the v1 status when not given
- `v1_status`: a shared rule whose v1 status differs from the legacy one (the built-in workflow: legacy 403, v1
  409 read_only; a blocker cycle: legacy 400, v1 409 cycle)
- `field` / `details`: validation errors; details are [{"field", "code", "message"}] with A.2's codes
"""

# The code a v1 error gets when the raise site names none (ADR-0009 §12: "derived from the status").
DEFAULT_CODES = {400: "bad_request", 401: "unauthenticated", 403: "insufficient_scope", 404: "not_found",
                 405: "method_not_allowed", 409: "conflict", 410: "cursor_expired", 411: "length_required",
                 412: "precondition_failed", 413: "payload_too_large", 415: "unsupported_media_type",
                 429: "rate_limited", 500: "internal_error", 503: "unavailable"}


class ApiError(Exception):
    def __init__(self, status, message, code=None, field=None, details=None, v1_status=None, scope=None,
                 headers=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.field = field
        self.details = details
        self.v1_status = v1_status
        self.scope = scope
        self.headers = headers or {}

    @property
    def v1_code(self):
        return self.code or DEFAULT_CODES.get(self.v1_status or self.status, "bad_request")

    def v1_body(self, request_id):
        err = {"code": self.v1_code, "message": self.message}
        if self.field is not None or self.details:
            err["field"] = self.field
        if self.details:
            err["details"] = self.details
        if self.scope:
            err["scope"] = self.scope
        err["request_id"] = request_id
        return {"error": err}


def detail(field, code, message):
    return {"field": field, "code": code, "message": message}


def invalid(field, code, message, details=None):
    """400 validation_failed naming `field`, with one detail unless `details` lists several."""
    return ApiError(400, message, code="validation_failed", field=field,
                    details=details or [detail(field, code, message)])


def unknown_parameter(name):
    return ApiError(400, f"unknown query parameter '{name}'", code="unknown_parameter", field=name)
