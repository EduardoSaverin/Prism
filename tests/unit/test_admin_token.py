import pytest

from prism.core.governance.admin_token import MIN_ADMIN_TOKEN_LENGTH, AdminToken

TOKEN = "a" * MIN_ADMIN_TOKEN_LENGTH


@pytest.mark.parametrize(
    ("token", "problem"), [(None, "not set"), ("", "not set"), ("short", "at least 32")]
)
def test_a_missing_or_short_token_is_refused(token: str | None, problem: str) -> None:
    with pytest.raises(ValueError, match=problem):
        AdminToken(token)


def test_only_the_exact_token_matches() -> None:
    admin = AdminToken(TOKEN)
    assert admin.matches(TOKEN)
    assert not admin.matches(TOKEN + "a")
    assert not admin.matches(TOKEN[:-1])
    assert not admin.matches("")
    assert not admin.matches(None)
