"""
storage_ttl_service.py
TTL de 24h pros arquivos no Supabase Storage (original + EPUB gerado): todo
Book com storage_expired=false, status != "processing" e created_at mais
velho que TTL_HOURS tem seus arquivos apagados do Storage e é marcado
storage_expired=true. O registro em si (nome, template, datas, usuário)
nunca é apagado — só os bytes no bucket.

Chamado periodicamente por um loop assíncrono iniciado no lifespan da app
(ver app/main.py) — mesmo espírito do watchdog de conversões travadas
(watchdog_service.py), mas rodando de hora em hora em vez de só no início
de um upload nova, já que aqui não há um evento natural pra disparar a checagem.

Books "processing" nunca são tocados aqui, mesmo que estejam há mais de 24h
nesse status — isso evitaria quebrar uma conversão genuinamente em
andamento; se estiver travada, quem resolve é o watchdog de conversões
(que marca como "error" depois de 10min sem atualização), e só então esta
rotina alcança o book na próxima execução.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from app.models.models import Book
from app.services.storage_service import delete_book_storage

logger = structlog.get_logger()

TTL_HOURS = 24


async def expire_old_storage(db: AsyncSession, ttl_hours: int = TTL_HOURS) -> int:
    """
    Apaga do Storage os arquivos de todo Book não-"processing" criado há mais
    de `ttl_hours` e ainda não marcado storage_expired. Retorna quantos books
    foram expirados nesta execução.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=ttl_hours)
    result = await db.execute(
        select(Book).where(
            Book.storage_expired.is_(False),
            Book.status != "processing",
            Book.created_at < cutoff,
        )
    )
    books = result.scalars().all()
    if not books:
        return 0

    expired_count = 0
    for book in books:
        try:
            file_count, freed_bytes = delete_book_storage(str(book.id))
        except Exception as e:
            logger.error("storage_ttl_delete_failed", book_id=str(book.id), error=str(e))
            continue

        book.storage_expired = True
        await db.commit()
        expired_count += 1
        logger.info(
            "storage_ttl_expired",
            book_id=str(book.id),
            files_deleted=file_count,
            bytes_freed=freed_bytes,
            created_at=book.created_at.isoformat(),
        )

    return expired_count
