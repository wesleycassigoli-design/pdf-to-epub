"""
storage_wipe.py
Script de execução única (não faz parte da app em runtime) pra resolver o
estouro do plano free do Supabase Storage:

  1. Garante que a coluna books.storage_expired existe (migração idempotente,
     mesmo DDL de scripts/init.sql).
  2. Apaga do Storage os arquivos (original + EPUB) de todo Book cujo status
     não seja "processing" no momento, e marca storage_expired=true.
  3. Pra Book(s) que estavam "processing" no início, espera cada um terminar
     (ou ser marcado "error" pelo watchdog de 10min) antes de apagar o Storage
     dele especificamente — nunca apaga o arquivo original de uma conversão
     em andamento.
  4. Reporta bytes totais do bucket antes/depois.

Uso:  cd backend && venv/Scripts/python.exe scripts/storage_wipe.py
"""

import asyncio
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select, text

from app.database import AsyncSessionLocal, engine
from app.models.models import Book
from app.services.storage_service import delete_book_storage, list_storage_objects
from app.services.watchdog_service import mark_stale_conversions_as_error

POLL_INTERVAL_SECONDS = 15
MAX_WAIT_SECONDS = 20 * 60  # não trava pra sempre se algo ficar preso além do watchdog


async def ensure_storage_expired_column() -> None:
    async with engine.begin() as conn:
        await conn.execute(text(
            "ALTER TABLE books ADD COLUMN IF NOT EXISTS storage_expired BOOLEAN NOT NULL DEFAULT false"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_books_storage_exp ON books(storage_expired)"
        ))


async def expire_book(db, book: Book) -> tuple[int, int]:
    file_count, freed_bytes = delete_book_storage(str(book.id))
    book.storage_expired = True
    await db.commit()
    return file_count, freed_bytes


async def main() -> None:
    report = {
        "initial_processing_ids": [],
        "resolved_during_wait": [],
        "still_processing_left": [],
        "books_expired": 0,
        "files_deleted": 0,
        "bytes_freed": 0,
    }

    await ensure_storage_expired_column()

    print("Medindo tamanho total do bucket ANTES da limpeza (pode levar um tempo)...", flush=True)
    objects_before = list_storage_objects("")
    bytes_before = sum(size for _, size in objects_before)
    report["files_before"] = len(objects_before)
    report["bytes_before"] = bytes_before
    print(f"  {len(objects_before)} arquivos, {bytes_before / (1024**3):.3f} GB", flush=True)

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Book).where(Book.status == "processing"))
        processing_books = result.scalars().all()
        report["initial_processing_ids"] = [str(b.id) for b in processing_books]
        print(f"Books em 'processing' agora: {len(processing_books)} {report['initial_processing_ids']}", flush=True)

        # ── Passo 2: todo mundo que NÃO está processing, já pode apagar ──────
        result = await db.execute(select(Book).where(Book.status != "processing", Book.storage_expired.is_(False)))
        ready_books = result.scalars().all()
        print(f"Apagando Storage de {len(ready_books)} books (status != processing)...", flush=True)
        for book in ready_books:
            file_count, freed = await expire_book(db, book)
            report["books_expired"] += 1
            report["files_deleted"] += file_count
            report["bytes_freed"] += freed
        print(f"  concluído: {report['books_expired']} books, {report['files_deleted']} arquivos, {report['bytes_freed'] / (1024**3):.3f} GB", flush=True)

    # ── Passo 1: espera os que estavam processing terminarem ─────────────────
    pending_ids = set(report["initial_processing_ids"])
    waited = 0
    while pending_ids and waited < MAX_WAIT_SECONDS:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
        waited += POLL_INTERVAL_SECONDS
        async with AsyncSessionLocal() as db:
            stale_cleared = await mark_stale_conversions_as_error(db)
            if stale_cleared:
                print(f"  watchdog marcou {stale_cleared} book(s) travado(s) como error", flush=True)

            result = await db.execute(select(Book).where(Book.id.in_([uuid.UUID(i) for i in pending_ids])))
            books = {str(b.id): b for b in result.scalars().all()}
            resolved_now = [bid for bid, b in books.items() if b.status != "processing"]
            for bid in resolved_now:
                book = books[bid]
                file_count, freed = await expire_book(db, book)
                report["books_expired"] += 1
                report["files_deleted"] += file_count
                report["bytes_freed"] += freed
                report["resolved_during_wait"].append({"book_id": bid, "final_status": book.status})
                pending_ids.discard(bid)
                print(f"  book {bid} saiu de processing (status={book.status}) — Storage apagado", flush=True)

    if pending_ids:
        print(f"AVISO: {len(pending_ids)} book(s) continuam 'processing' após {MAX_WAIT_SECONDS}s — Storage NÃO apagado: {sorted(pending_ids)}", flush=True)
        report["still_processing_left"] = sorted(pending_ids)

    print("Medindo tamanho total do bucket DEPOIS da limpeza...", flush=True)
    objects_after = list_storage_objects("")
    bytes_after = sum(size for _, size in objects_after)
    report["files_after"] = len(objects_after)
    report["bytes_after"] = bytes_after
    print(f"  {len(objects_after)} arquivos, {bytes_after / (1024**3):.3f} GB", flush=True)

    report["gb_before"] = round(bytes_before / (1024**3), 3)
    report["gb_after"] = round(bytes_after / (1024**3), 3)
    report["gb_freed"] = round((bytes_before - bytes_after) / (1024**3), 3)

    print("\n=== RELATÓRIO FINAL ===")
    print(json.dumps(report, indent=2, ensure_ascii=False))

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
