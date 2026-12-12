import pytest

from prism.core.errors import GENERIC_UPSTREAM_MESSAGE, POLICIES, ErrorKind, PrismError, policy_for

TABLE = [
    (ErrorKind.RATE_LIMITED, True, True, 429, "rate_limited"),
    (ErrorKind.RATE_LIMIT_UNAVAILABLE, False, False, 503, "rate_limit_unavailable"),
    (ErrorKind.UPSTREAM_UNAVAILABLE, True, True, 502, "upstream_unavailable"),
    (ErrorKind.INVALID_REQUEST, False, False, 400, "invalid_request"),
    (ErrorKind.CONTEXT_TOO_LONG, False, True, 400, "context_length_exceeded"),
    (ErrorKind.TARGET_UNSUITABLE, False, True, 400, "unsupported_by_model"),
    (ErrorKind.UPSTREAM_MODEL_NOT_FOUND, False, True, 502, "upstream_model_not_found"),
    (ErrorKind.AUTH_FAILED, False, True, 502, "upstream_auth_failed"),
    (ErrorKind.CONTENT_BLOCKED, False, False, 400, "content_policy"),
    (ErrorKind.BUDGET_EXCEEDED, False, False, 429, "budget_exceeded"),
    (ErrorKind.ROUTE_NOT_FOUND, False, False, 404, "model_not_found"),
    (ErrorKind.UNAUTHENTICATED, False, False, 401, "invalid_api_key"),
    (ErrorKind.PERMISSION_DENIED, False, False, 403, "permission_denied"),
    (ErrorKind.INTERNAL_ERROR, False, False, 500, "internal_error"),
]


def test_every_kind_has_a_policy() -> None:
    assert set(POLICIES) == set(ErrorKind)


@pytest.mark.parametrize(("kind", "retry", "next_target", "status", "code"), TABLE)
def test_each_kind_has_the_expected_policy(
    kind: ErrorKind, retry: bool, next_target: bool, status: int, code: str
) -> None:
    policy = policy_for(kind)
    assert policy.retry_same_target is retry
    assert policy.try_next_target is next_target
    assert policy.http_status == status
    assert policy.code == code


def test_a_timeout_is_reported_as_504() -> None:
    error = PrismError(ErrorKind.UPSTREAM_UNAVAILABLE, "slow", timeout=True)
    assert error.http_status == 504
    assert PrismError(ErrorKind.UPSTREAM_UNAVAILABLE, "down").http_status == 502


def test_a_timeout_flag_does_not_change_other_kinds() -> None:
    assert PrismError(ErrorKind.RATE_LIMITED, "x", timeout=True).http_status == 429


def test_auth_failures_hide_the_provider_message() -> None:
    error = PrismError(ErrorKind.AUTH_FAILED, "Invalid API key sk-abc", provider_id="groq")
    body = error.to_openai_error()
    assert body["error"]["message"] == GENERIC_UPSTREAM_MESSAGE
    assert "sk-abc" not in str(body)


def test_invalid_requests_show_the_provider_message() -> None:
    error = PrismError(ErrorKind.INVALID_REQUEST, "temperature must be below 2")
    assert error.to_openai_error() == {
        "error": {
            "message": "temperature must be below 2",
            "type": "invalid_request_error",
            "code": "invalid_request",
        }
    }


def test_retry_after_header_is_at_least_one_second() -> None:
    assert PrismError(ErrorKind.RATE_LIMITED, "x", retry_after_s=0.2).headers() == {
        "Retry-After": "1"
    }
    assert PrismError(ErrorKind.RATE_LIMITED, "x", retry_after_s=12.4).headers() == {
        "Retry-After": "12"
    }
    assert PrismError(ErrorKind.RATE_LIMITED, "x").headers() == {}


def test_a_missing_upstream_model_hides_the_provider_message() -> None:
    error = PrismError(ErrorKind.UPSTREAM_MODEL_NOT_FOUND, "model gpt-x not found for org-1")
    assert error.to_openai_error()["error"]["message"] == GENERIC_UPSTREAM_MESSAGE


def test_a_context_too_long_uses_the_code_openai_clients_check() -> None:
    error = PrismError(ErrorKind.CONTEXT_TOO_LONG, "prompt is too long")
    assert error.to_openai_error() == {
        "error": {
            "message": "prompt is too long",
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    }
