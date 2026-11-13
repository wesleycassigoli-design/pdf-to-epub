"""
conversion_service.py
Lógica de conversão executada em background (FastAPI BackgroundTasks), sem worker/broker
separado. Substitui as antigas tasks Celery.

- convert_pdf_to_epub  → PDF, modo "fiel" (imagem), "texto" (reflow) ou
  "caderno_conceitos_matadores_v2" (delega pra convert_pdf_to_epub_caderno_v2,
  pipeline isolado)
- convert_docx_to_epub → DOCX, template escolhido ("medcel" ou "generico")
"""

import asyncio
import os
import time
import traceback
import uuid
from datetime import datetime, timezone
from app.config import get_settings
from app.database import AsyncSessionLocal
import structlog

logger = structlog.get_logger()
settings = get_settings()


def _fmt_log(msg: str) -> str:
    return f"[{datetime.now(timezone.utc).isoformat()}] {msg}"


# ─── DEBUG TEMPORÁRIO — remover depois do diagnóstico ────────────────────────
def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def _dbg(tag: str, msg: str) -> None:
    print(f"[DEBUG {_ts()}] [{tag}] {msg}", flush=True)
# ──────────────────────────────────────────────────────────────────────────


async def _append_step(db, conv, step: str, msg: str) -> None:
    """Registra o passo atual em Conversion.logs (usado pelo /status para granularidade)."""
    line = f"{_fmt_log(msg)} [STEP] {step}"
    conv.logs = f"{conv.logs}\n{line}" if conv.logs else line
    await db.commit()


async def convert_pdf_to_epub(conversion_id: str, book_id: str, pdf_path: str, original_name: str, mode: str = "fiel") -> None:
    """Baixa PDF do Supabase, processa e gera EPUBs no modo escolhido."""
    _dbg("convert_pdf_to_epub", f"INICIO book_id={book_id} mode={mode} original_name={original_name}")

    if mode == "caderno_conceitos_matadores_v2":
        # Pipeline novo e isolado (fonte PDF, mas NÃO reaproveita analyze_pdf/
        # build_epub do modo Fiel/Texto) — ver
        # convert_pdf_to_epub_caderno_v2 abaixo. Delega e retorna, sem tocar
        # em nada do fluxo Fiel/Texto existente.
        await convert_pdf_to_epub_caderno_v2(conversion_id, book_id, pdf_path, original_name)
        return

    if mode.startswith("papers_"):
        # Template Papers (ex. "papers_pediatria") — pipeline isolado em
        # conversion_service_papers.py. Delega e retorna.
        from app.services.conversion_service_papers import convert_pdf_to_epub_papers
        await convert_pdf_to_epub_papers(conversion_id, book_id, pdf_path, original_name, mode)
        return

    from app.models.models import Book, Chapter, Conversion
    from app.services.pdf_processor import analyze_pdf
    from app.services.epub_generator import build_epub, build_chapter_epub
    from app.services.storage_service import get_epub_output_path, download_from_supabase, upload_to_supabase
    from sqlalchemy import select

    start_time = time.time()

    async with AsyncSessionLocal() as db:
        book = (await db.execute(select(Book).where(Book.id == book_id))).scalar_one_or_none()
        conv = (await db.execute(select(Conversion).where(Conversion.id == conversion_id))).scalar_one_or_none()

        if not book or not conv:
            logger.error("conversion_target_missing", book_id=book_id, conversion_id=conversion_id)
            return

        try:
            conv.status = "running"
            conv.started_at = datetime.now(timezone.utc)
            book.status = "processing"
            await db.commit()

            await _append_step(db, conv, "downloading", f"Baixando PDF do storage (modo {mode})")
            local_pdf = os.path.join(settings.temp_dir, f"{book_id}_source.pdf")
            os.makedirs(settings.temp_dir, exist_ok=True)
            ok = await asyncio.to_thread(download_from_supabase, pdf_path, local_pdf)
            if not ok:
                raise FileNotFoundError(f"Não foi possível baixar o PDF: {pdf_path}")

            await _append_step(db, conv, "analyzing", "Analisando PDF")
            images_dir = os.path.join(settings.temp_dir, f"{book_id}_images")
            structure = await asyncio.to_thread(analyze_pdf, local_pdf, images_dir, mode=mode, original_filename=original_name)

            book.page_count = structure.total_pages
            await db.commit()
            await _append_step(db, conv, "building_epub", f"{structure.total_pages} páginas, {len(structure.chapters)} capítulos. Gerando EPUB completo")

            full_epub_local = get_epub_output_path(book_id, f"{book_id}_full.epub")
            os.makedirs(os.path.dirname(full_epub_local), exist_ok=True)
            await asyncio.to_thread(build_epub, structure, full_epub_local, mode=mode)

            full_epub_url = await upload_to_supabase(full_epub_local, f"epubs/{book_id}/full.epub")
            book.full_epub = full_epub_url or full_epub_local
            await db.commit()

            await _append_step(db, conv, "building_chapters", f"Gerando {len(structure.chapters)} EPUBs de capítulos")

            for ch_info in structure.chapters:
                chapter_epub_path = get_epub_output_path(book_id, f"{book_id}_ch{ch_info.number:03d}.epub")
                await asyncio.to_thread(build_chapter_epub, structure, ch_info, chapter_epub_path, mode=mode)
                chapter_url = await upload_to_supabase(chapter_epub_path, f"epubs/{book_id}/chapters/ch{ch_info.number:03d}.epub")
                chapter = Chapter(
                    book_id=uuid.UUID(book_id),
                    title=ch_info.title,
                    chapter_number=ch_info.number,
                    start_page=ch_info.start_page,
                    end_page=ch_info.end_page,
                    epub_file=chapter_url or chapter_epub_path,
                )
                db.add(chapter)

            await db.commit()

            duration_ms = int((time.time() - start_time) * 1000)
            book.status = "done"
            conv.status = "done"
            conv.finished_at = datetime.now(timezone.utc)
            conv.duration_ms = duration_ms
            await _append_step(db, conv, "done", f"Concluído em {duration_ms}ms")

            await asyncio.to_thread(_cleanup_temp, local_pdf, images_dir)

        except Exception as e:
            _dbg("convert_pdf_to_epub", f"EXCEPTION capturada: {e!r}")
            print(traceback.format_exc(), flush=True)
            logger.error("conversion_failed", book_id=book_id, error=str(e), exc_info=True)
            try:
                book.status = "error"
                book.error_message = str(e)
                conv.status = "error"
                conv.finished_at = datetime.now(timezone.utc)
                await _append_step(db, conv, "error", f"ERRO: {str(e)}")
            except Exception:
                _dbg("conversion_error_persist_failed", f"EXCEPTION ao persistir estado de erro, book_id={book_id}")
                print(traceback.format_exc(), flush=True)
                logger.error("conversion_error_persist_failed", book_id=book_id, exc_info=True)


async def convert_pdf_to_epub_caderno_v2(conversion_id: str, book_id: str, pdf_path: str, original_name: str) -> None:
    """
    Baixa PDF do Supabase, processa e gera EPUB no template "Caderno de
    Conceitos Matadores — v2". Pipeline PDF→EPUB novo e paralelo ao Fiel/
    Texto — usa pdf_processor_caderno_v2.py / epub_generator_caderno_v2.py,
    completamente isolado de pdf_processor.py / epub_generator.py. Gera um
    único EPUB (sem fatiar por capítulo), mesmo modelo do fluxo DOCX
    (convert_docx_to_epub) — um único Chapter registrado no banco.
    """
    from app.models.models import Book, Chapter, Conversion
    from app.services.pdf_processor_caderno_v2 import analyze_pdf_caderno_v2
    from app.services.epub_generator_caderno_v2 import build_epub_caderno_v2
    from app.services.storage_service import get_epub_output_path, download_from_supabase, upload_to_supabase
    from sqlalchemy import select

    _dbg("convert_pdf_to_epub_caderno_v2", f"INICIO book_id={book_id} original_name={original_name}")

    start_time = time.time()

    async with AsyncSessionLocal() as db:
        book = (await db.execute(select(Book).where(Book.id == book_id))).scalar_one_or_none()
        conv = (await db.execute(select(Conversion).where(Conversion.id == conversion_id))).scalar_one_or_none()

        if not book or not conv:
            logger.error("conversion_target_missing", book_id=book_id, conversion_id=conversion_id)
            return

        try:
            conv.status = "running"
            conv.started_at = datetime.now(timezone.utc)
            book.status = "processing"
            await db.commit()

            await _append_step(db, conv, "downloading", "Baixando PDF do storage (template Caderno de Conceitos Matadores — v2)")
            local_pdf = os.path.join(settings.temp_dir, f"{book_id}_source.pdf")
            os.makedirs(settings.temp_dir, exist_ok=True)
            ok = await asyncio.to_thread(download_from_supabase, pdf_path, local_pdf)
            if not ok:
                raise FileNotFoundError(f"Não foi possível baixar o PDF: {pdf_path}")

            await _append_step(db, conv, "analyzing", "Analisando PDF (template Caderno de Conceitos Matadores — v2)")
            structure = await asyncio.to_thread(analyze_pdf_caderno_v2, local_pdf, original_name)
            if structure.warnings:
                logger.warning("caderno_v2_analysis_warnings", book_id=book_id, warnings=structure.warnings)

            book.page_count = None
            await db.commit()

            await _append_step(db, conv, "building_epub", f"Gerando EPUB, título: {structure.title}")
            full_epub_local = get_epub_output_path(book_id, f"{book_id}_full.epub")
            os.makedirs(os.path.dirname(full_epub_local), exist_ok=True)
            await asyncio.to_thread(build_epub_caderno_v2, structure, full_epub_local)

            await asyncio.to_thread(_validate_epub_zip, full_epub_local)

            full_epub_url = await upload_to_supabase(full_epub_local, f"epubs/{book_id}/full.epub")
            book.full_epub = full_epub_url or full_epub_local
            book.status = "done"
            await db.commit()

            chapter = Chapter(
                book_id=uuid.UUID(book_id),
                title=structure.title,
                chapter_number=1,
                start_page=1,
                end_page=1,
                epub_file=full_epub_url or full_epub_local,
            )
            db.add(chapter)
            await db.commit()

            duration_ms = int((time.time() - start_time) * 1000)
            conv.status = "done"
            conv.finished_at = datetime.now(timezone.utc)
            conv.duration_ms = duration_ms
            await _append_step(db, conv, "done", f"Concluído em {duration_ms}ms")

            await asyncio.to_thread(_cleanup_temp, local_pdf, None)

            _dbg("convert_pdf_to_epub_caderno_v2", f"FIM (sucesso) book_id={book_id} duration_ms={duration_ms}")

        except Exception as e:
            _dbg("convert_pdf_to_epub_caderno_v2", f"EXCEPTION capturada: {e!r}")
            print(traceback.format_exc(), flush=True)
            logger.error("caderno_v2_conversion_failed", book_id=book_id, error=str(e), exc_info=True)
            try:
                book.status = "error"
                book.error_message = str(e)
                conv.status = "error"
                conv.finished_at = datetime.now(timezone.utc)
                await _append_step(db, conv, "error", f"ERRO: {str(e)}")
            except Exception:
                _dbg("conversion_error_persist_failed", f"EXCEPTION ao persistir estado de erro, book_id={book_id}")
                print(traceback.format_exc(), flush=True)
                logger.error("conversion_error_persist_failed", book_id=book_id, exc_info=True)


async def convert_docx_to_epub(conversion_id: str, book_id: str, docx_path: str, original_name: str, template: str = "medcel") -> None:
    """
    Baixa DOCX do Supabase, processa e gera EPUB no template escolhido.

    Roteamento de template: "medcel" (heurística editorial específica) e
    "generico" (fallback simples, sem padrão fixo). Para adicionar um novo
    template no futuro, criar seu próprio módulo de processamento/geração
    e adicionar um novo branch abaixo — sem tocar nos existentes.
    """
    from app.models.models import Book, Chapter, Conversion
    from app.services.storage_service import get_epub_output_path, download_from_supabase, upload_to_supabase
    from sqlalchemy import select

    _dbg("convert_docx_to_epub", f"INICIO book_id={book_id} template={template} original_name={original_name}")

    if template == "medcel":
        from app.services.docx_processor import analyze_docx
        from app.services.epub_generator_medcel import build_epub_medcel
    elif template == "generico":
        from app.services.docx_processor_generico import analyze_docx_generico as analyze_docx
        from app.services.epub_generator_generico import build_epub_generico as build_epub_medcel
    elif template == "caderno_conceitos_matadores":
        from app.services.docx_processor_caderno import analyze_docx_caderno as analyze_docx
        from app.services.epub_generator_caderno import build_epub_caderno as build_epub_medcel
    else:
        raise ValueError(f"Template DOCX não suportado: {template}")

    start_time = time.time()

    async with AsyncSessionLocal() as db:
        book = (await db.execute(select(Book).where(Book.id == book_id))).scalar_one_or_none()
        conv = (await db.execute(select(Conversion).where(Conversion.id == conversion_id))).scalar_one_or_none()

        if not book or not conv:
            logger.error("conversion_target_missing", book_id=book_id, conversion_id=conversion_id)
            _dbg("convert_docx_to_epub", f"ABORTADO: book ou conversion nao encontrados no banco (book_id={book_id})")
            return

        try:
            conv.status = "running"
            conv.started_at = datetime.now(timezone.utc)
            book.status = "processing"
            await db.commit()
            _dbg("convert_docx_to_epub", "status=running/processing gravado no banco")

            await _append_step(db, conv, "downloading", "Baixando DOCX do storage")
            local_docx = os.path.join(settings.temp_dir, f"{book_id}_source.docx")
            os.makedirs(settings.temp_dir, exist_ok=True)
            _dbg("download", f"INICIO download_from_supabase docx_path={docx_path} -> {local_docx}")
            ok = await asyncio.to_thread(download_from_supabase, docx_path, local_docx)
            _dbg("download", f"FIM download_from_supabase ok={ok}")
            if not ok:
                raise FileNotFoundError(f"Não foi possível baixar o DOCX: {docx_path}")

            await _append_step(db, conv, "analyzing", f"Analisando DOCX (template {template})")
            _dbg("analyze", f"INICIO analyze_docx (template={template}) fn={analyze_docx.__module__}.{analyze_docx.__name__}")
            structure = await asyncio.to_thread(analyze_docx, local_docx, original_filename=original_name)
            _dbg("analyze", f"FIM analyze_docx titulo={structure.title!r} secoes/blocos={len(getattr(structure, 'sections', getattr(structure, 'blocks', [])))} imagens={len(structure.images)}")

            book.page_count = None
            await db.commit()

            await _append_step(db, conv, "building_epub", f"Gerando EPUB (template {template}), título: {structure.title}")
            full_epub_local = get_epub_output_path(book_id, f"{book_id}_full.epub")
            os.makedirs(os.path.dirname(full_epub_local), exist_ok=True)
            _dbg("build_epub", f"INICIO build_epub_medcel -> {full_epub_local}")
            await asyncio.to_thread(build_epub_medcel, structure, full_epub_local)
            _dbg("build_epub", f"FIM build_epub_medcel arquivo_existe={os.path.exists(full_epub_local)} tamanho={os.path.getsize(full_epub_local) if os.path.exists(full_epub_local) else 'N/A'}")

            await asyncio.to_thread(_validate_epub_zip, full_epub_local)
            _dbg("validate_epub", "OK: zip valido e content.opf legivel")

            _dbg("upload", f"INICIO upload_to_supabase -> epubs/{book_id}/full.epub")
            full_epub_url = await upload_to_supabase(full_epub_local, f"epubs/{book_id}/full.epub")
            _dbg("upload", f"FIM upload_to_supabase url={full_epub_url}")
            book.full_epub = full_epub_url or full_epub_local
            book.status = "done"
            await db.commit()
            _dbg("convert_docx_to_epub", "status=done gravado no banco (full_epub)")

            # Registra a estrutura como capítulo único (documento não é fatiado por capítulo)
            chapter = Chapter(
                book_id=uuid.UUID(book_id),
                title=structure.title,
                chapter_number=1,
                start_page=1,
                end_page=1,
                epub_file=full_epub_url or full_epub_local,
            )
            db.add(chapter)
            await db.commit()
            _dbg("convert_docx_to_epub", "chapter registrado no banco")

            duration_ms = int((time.time() - start_time) * 1000)
            conv.status = "done"
            conv.finished_at = datetime.now(timezone.utc)
            conv.duration_ms = duration_ms
            await _append_step(db, conv, "done", f"Concluído em {duration_ms}ms")

            _dbg("cleanup", f"INICIO cleanup local_docx={local_docx}")
            await asyncio.to_thread(_cleanup_temp, local_docx, None)
            _dbg("cleanup", "FIM cleanup")

            _dbg("convert_docx_to_epub", f"FIM (sucesso) book_id={book_id} duration_ms={duration_ms}")

        except Exception as e:
            _dbg("convert_docx_to_epub", f"EXCEPTION capturada: {e!r}")
            print(traceback.format_exc(), flush=True)
            logger.error("docx_conversion_failed", book_id=book_id, error=str(e), exc_info=True)
            try:
                book.status = "error"
                book.error_message = str(e)
                conv.status = "error"
                conv.finished_at = datetime.now(timezone.utc)
                await _append_step(db, conv, "error", f"ERRO: {str(e)}")
            except Exception:
                _dbg("conversion_error_persist_failed", f"EXCEPTION ao persistir estado de erro, book_id={book_id}")
                print(traceback.format_exc(), flush=True)
                logger.error("conversion_error_persist_failed", book_id=book_id, exc_info=True)


def _validate_epub_zip(path: str) -> None:
    """
    Blindagem: garante que o .epub gerado é um zip válido com content.opf
    legível antes de seguir pro upload/status=done. Vale para os 3 templates
    DOCX (medcel/generico/caderno), já que é chamada uma única vez no fluxo
    compartilhado de convert_docx_to_epub, logo após build_epub_medcel.
    """
    import zipfile
    if not zipfile.is_zipfile(path):
        raise ValueError(f"EPUB gerado não é um zip válido: {path}")
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"EPUB corrompido (CRC inválido) em {bad!r}: {path}")
        opf_candidates = [n for n in zf.namelist() if n.endswith("content.opf")]
        if not opf_candidates:
            raise ValueError(f"EPUB sem content.opf: {path}")
        try:
            zf.read(opf_candidates[0])
        except Exception as e:
            raise ValueError(f"content.opf ilegível no EPUB gerado: {e}")


def _cleanup_temp(source_path: str, images_dir: str | None) -> None:
    import shutil
    try:
        if os.path.exists(source_path):
            os.unlink(source_path)
        if images_dir and os.path.isdir(images_dir):
            shutil.rmtree(images_dir)
    except Exception as e:
        _dbg("_cleanup_temp", f"EXCEPTION: {e!r}")
        print(traceback.format_exc(), flush=True)
        logger.warning("cleanup_failed", error=str(e))
