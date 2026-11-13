from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.database import close_pool, get_pool, open_pool
from app.routes import auth, catalog, dashboard, expenses, license, pendings, settings as settings_routes, suppliers, transactions, users
from app.settings import get_settings


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    get_settings()
    open_pool()
    try:
        yield
    finally:
        close_pool()


app = FastAPI(
    title="Huzaifa Bytes Cloud POS API",
    version="1.0.0",
    description="Tenant-scoped POS API backed by Supabase PostgreSQL and Supabase Auth.",
    lifespan=lifespan,
)


@app.exception_handler(HTTPException)
async def handle_http_error(_request: Request, error: HTTPException) -> JSONResponse:
    message = error.detail if isinstance(error.detail, str) else "The request could not be completed"
    return JSONResponse(status_code=error.status_code, content={"message": message})


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_request: Request, error: RequestValidationError) -> JSONResponse:
    errors = error.errors()
    message = str(errors[0].get("msg", "Invalid request")) if errors else "Invalid request"
    return JSONResponse(status_code=422, content={"message": message})


@app.exception_handler(ValueError)
async def handle_value_error(_request: Request, error: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"message": str(error)})


try:
    settings = get_settings()
except RuntimeError:
    settings = None

if settings is not None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Business-ID"],
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Business-ID"],
    )


@app.get("/health", tags=["health"])
@app.get("/api/healthz", tags=["health"], include_in_schema=False)
def health() -> dict[str, str]:
    try:
        with get_pool().connection() as connection:
            connection.execute("SELECT 1")
    except Exception as error:
        raise HTTPException(status_code=503, detail="Database is unavailable") from error
    return {"status": "ok"}


api = APIRouter(prefix="/api")
api.include_router(auth.router, prefix="/auth", tags=["auth"])
api.include_router(license.router, prefix="/license", tags=["license"])
api.include_router(catalog.router, tags=["catalog"])
api.include_router(pendings.router, tags=["pending orders"])
api.include_router(dashboard.router, tags=["dashboard"])
api.include_router(expenses.router, tags=["expenses"])
api.include_router(settings_routes.router, tags=["settings"])
api.include_router(suppliers.router, tags=["suppliers"])
api.include_router(transactions.router, tags=["sales and ledger"])
api.include_router(users.router, tags=["users"])
app.include_router(api)
