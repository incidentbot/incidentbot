"""The one shape every error has: {"error": {"code": ..., "message": ...}}."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import DataError
from starlette.exceptions import HTTPException

from incidentbot.core.errors import CoreError
from incidentbot.logging import logger

STATUS = {
    "denied": 403,
    "not_found": 404,
    "invalid": 422,
    "conflict": 409,
    "changed": 409,
    "unavailable": 503,
}
_CODES = {
    401: "unauthenticated",
    403: "denied",
    404: "not_found",
    405: "method_not_allowed",
    413: "too_large",
    429: "too_many_requests",
    503: "unavailable",
}


class Problem(BaseModel):
    code: str
    message: str


class Failure(BaseModel):
    error: Problem


# For the API's description.
RESPONSES = {
    401: {"model": Failure, "description": "No token, or one that does not work"},
    403: {"model": Failure, "description": "Not allowed"},
    404: {"model": Failure, "description": "Not there, or not visible to you"},
    409: {"model": Failure, "description": "Something else happened first"},
    422: {"model": Failure, "description": "Something in the request is wrong"},
}


def answer(
    status: int, message: str, code: str | None = None, headers: dict | None = None
) -> JSONResponse:
    code = code or _CODES.get(status, "error")
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status, headers=headers
    )


def not_found() -> JSONResponse:
    return answer(404, "There is nothing here.")


def _core(request: Request, error: CoreError) -> JSONResponse:
    return answer(STATUS.get(error.code, 400), str(error), error.code)


def _http(request: Request, error: HTTPException) -> JSONResponse:
    if error.status_code == 404:
        return not_found()
    return answer(error.status_code, str(error.detail), headers=error.headers)


def _validation(request: Request, error: RequestValidationError) -> JSONResponse:
    # Names the fields, and leaves out what was sent.
    problems = (
        f"{'.'.join(str(p) for p in e['loc'][1:]) or e['loc'][0]}: {e['msg']}."
        for e in error.errors()
    )
    return answer(422, " ".join(problems), "invalid")


def _refused(request: Request, error: Exception) -> JSONResponse:
    """The database cannot hold it, such as a number that is far too large."""
    logger.warning("a request held something unusable", path=request.url.path)
    return answer(422, "Something in the request cannot be used.", "invalid")


def _unexpected(request: Request, error: Exception) -> JSONResponse:
    logger.exception("a request failed", path=request.url.path, error=error)
    return answer(500, "Something went wrong. The bot's logs say more.", "error")


def install(app: FastAPI) -> None:
    app.add_exception_handler(CoreError, _core)
    app.add_exception_handler(HTTPException, _http)
    app.add_exception_handler(RequestValidationError, _validation)
    app.add_exception_handler(DataError, _refused)
    app.add_exception_handler(OverflowError, _refused)
    app.add_exception_handler(Exception, _unexpected)
