import os
import asyncio
import structlog
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.config import get_settings
from app.database import create_tables, AsyncSessionLocal
from app.routers import upload, books, auth, admin
from app.services.storage_ttl_service import expire_old_storage

settings = get_settings()
logger = structlog.get_logger()

_INSECURE_DEFAULT_SECRET = "change-me-in-production"
STORAGE_TTL_INTERVAL_SECONDS = 60 * 60  # roda de hora em hora


async def _storage_ttl_loop() -> None:
    """Loop assíncrono de longa duração (mesmo processo, sem worker/broker
    separado — segue o padrão já usado pras conversões via BackgroundTasks)
    que aplica o TTL de 24h do Storage a cada hora. Erros numa execução não
    derrubam o loop — só ficam logados, tentando de novo na próxima volta."""
    while True:
        await asyncio.sleep(STORAGE_TTL_INTERVAL_SECONDS)
        try:
            async with AsyncSessionLocal() as db:
                expired = await expire_old_storage(db)
                if expired:
                    logger.info("storage_ttl_run_completed", books_expired=expired)
        except Exception as e:
            logger.error("storage_ttl_run_failed", error=str(e))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    if settings.app_env == "production" and settings.secret_key == _INSECURE_DEFAULT_SECRET:
        raise RuntimeError(
            "SECRET_KEY ainda está com o valor padrão inseguro em produção — "
            "defina uma chave aleatória longa antes de subir o serviço."
        )
    os.makedirs(settings.output_dir, exist_ok=True)
    os.makedirs(settings.temp_dir, exist_ok=True)
    if settings.app_env == "development":
        await create_tables()
        logger.info("dev_tables_created")
    ttl_task = asyncio.create_task(_storage_ttl_loop())
    logger.info("app_started", env=settings.app_env)
    yield
    # Shutdown
    ttl_task.cancel()
    logger.info("app_shutdown")


app = FastAPI(
    title="PDF to EPUB3 Converter",
    version="1.0.0",
    description="Converte PDFs em EPUB3 Fixed Layout preservando diagramação original",
    lifespan=lifespan,
)

# ─── CORS ────────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)


# ─── Global error handler ─────────────────────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error("unhandled_error", path=request.url.path, error=str(exc), exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "INTERNAL_ERROR", "message": "Erro interno do servidor"}},
    )


# ─── Routes ──────────────────────────────────────────────────────────────────
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(upload.router)
app.include_router(books.router)


@app.get("/health")
async def health():
    return {"status": "ok", "env": settings.app_env}
