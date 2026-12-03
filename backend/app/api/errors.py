from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.domain import DomainError, StateStoreFailure, invalid, unavailable


def error_response(error: DomainError) -> JSONResponse:
    return JSONResponse({"code": error.code, "message": error.message,
                         "details": error.details}, status_code=error.status)


def register_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def business_error(request: Request, exc: DomainError):
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request: Request, exc: RequestValidationError):
        first = exc.errors()[0]
        location = first["loc"]
        if location and location[0] in ("body", "query"):
            location = location[1:]
        path = [str(part) for part in location]
        field = ".".join(path) if path and first["type"] != "json_invalid" else "body"
        return error_response(invalid(field, first["msg"]))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if exc.status_code == 400:
            return error_response(invalid("body", str(exc.detail)))
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                            headers=exc.headers)

    @app.exception_handler(StateStoreFailure)
    async def storage_error(request: Request, exc: StateStoreFailure):
        run_id = request.path_params.get("run_id") or request.app.state.coordinator.active_run_id
        return error_response(unavailable(run_id))
