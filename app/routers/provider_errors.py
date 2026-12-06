"""Shared HTTP mapping for sanitized Monzo provider errors."""

from fastapi import HTTPException, Response
from fastapi.responses import JSONResponse

from app.domain.monzo_errors import (
    MonzoError,
    MonzoInvalidResponseError,
    MonzoRequestError,
    MonzoUnavailableError,
)


def monzo_error_response(error: MonzoError) -> Response:
    """Map a sanitized provider failure to the API's Monzo error responses."""
    if isinstance(error, MonzoUnavailableError):
        raise HTTPException(
            status_code=503, detail="Monzo API is unreachable"
        ) from None
    if isinstance(error, MonzoInvalidResponseError):
        raise HTTPException(
            status_code=502, detail="Monzo returned an invalid response"
        ) from None
    if isinstance(error, MonzoRequestError):
        if error.approval_required:
            return JSONResponse(
                {
                    "detail": {
                        "code": "monzo_approval_required",
                        "message": "You have not yet allowed access to your data. Please allow access to your data in the Monzo app.",
                    }
                },
                status_code=403,
            )
        if error.status_code < 400:
            raise HTTPException(
                status_code=502, detail="Monzo returned an invalid response"
            ) from None
        return JSONResponse(
            {"detail": "Monzo request failed"}, status_code=error.status_code
        )
    raise error
