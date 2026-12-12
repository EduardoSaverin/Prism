"""Admin authentication: the admin token, never a virtual key."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from prism.api.admin.services import AdminServices
from prism.core.errors import ErrorKind, PrismError

_admin_bearer = HTTPBearer(
    auto_error=False, scheme_name="AdminToken", description="Prism admin token (PRISM_ADMIN_TOKEN)"
)


async def require_admin(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_admin_bearer)],
) -> AdminServices:
    """The admin services, once the bearer token matches. Fails closed when admin is off."""
    services: AdminServices | None = request.app.state.admin
    if services is None:
        raise PrismError(
            ErrorKind.UNAUTHENTICATED, "The admin API is off. Set PRISM_ADMIN_TOKEN to turn it on."
        )
    if not services.token.matches(credentials.credentials if credentials else None):
        raise PrismError(ErrorKind.UNAUTHENTICATED, "Invalid or missing admin token.")
    return services


Admin = Annotated[AdminServices, Depends(require_admin)]
