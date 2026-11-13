"""
conversion_service_papers.py
Orquestração (download → análise → EPUB → upload) do template "Papers",
mode "papers_<slug>" (ex.: "papers_pediatria"). Chamada por
conversion_service.convert_pdf_to_epub, que só delega e retorna — nada do
fluxo Fiel/Texto/Caderno é tocado.

Memória (o livro de Pediatria já derrubou a instância do Render em outro
pipeline): pdf_processor_papers processa página a página e grava imagens em
disco; cada capítulo é gravado em disco por PapersEpubBuilder assim que
fecha; o zip final é montado a partir do disco. O work dir é apagado no fim.

Progresso: o processamento roda numa thread (asyncio.to_thread) e não pode
usar a sessão async do banco; as mensagens de progresso (a cada capítulo e a
cada 25 páginas) vão para uma fila e são gravadas em Conversion.logs por um
laço async enquanto a thread trabalha.
"""

import asyncio
import gc
import os
import shutil
import time
import traceback
import uuid
from datetime import datetime, timezone

import structlog

from app.config import get_settings
from app.database import AsyncSessionLocal

logger = structlog.get_logger()
settings = get_settings()

_PROGRESS_FLUSH_SECONDS = 2.0


def parse_papers_mode(mode: str) -> str | None:
    """"papers_pediatria" → "pediatria" se a especialidade existir; senão None."""
    from app.services.pdf_processor_papers import PAPERS_SPECIALTIES
    if not mode.startswith("papers_"):
        return None
    slug = mode[len("papers_"):]
    return slug if slug in PAPERS_SPECIALTIES else None


async def convert_pdf_to_epub_papers(conversion_id: str, book_id: str, pdf_path: str, original_name: str, mode: str) -> None:
    from app.models.models import Book, Chapter, Conversion
    from app.services.conversion_service import _append_step, _validate_epub_zip
    from app.services.epub_chapters_papers import build_chapter_epubs
    from app.services.epub_generator_papers import PapersEpubBuilder
    from app.services.pdf_processor_papers import analyze_pdf_papers, get_specialty
    from app.services.storage_service import download_from_supabase, get_epub_output_path, upload_to_supabase
    from sqlalchemy import select

    from app.services.pdf_processor_papers import _rss_mb

    slug = parse_papers_mode(mode)
    start_time = time.time()
    rss_before = _rss_mb()
    logger.info("papers_rss_before", book_id=book_id, rss_mb=round(rss_before, 1))
    structure = builder = analysis = None
    pending: list[str] = []
    work_dir = os.path.join(settings.temp_dir, f"{book_id}_papers")
    local_pdf = os.path.join(settings.temp_dir, f"{book_id}_source.pdf")

    async with AsyncSessionLocal() as db:
        book = (await db.execute(select(Book).where(Book.id == book_id))).scalar_one_or_none()
        conv = (await db.execute(select(Conversion).where(Conversion.id == conversion_id))).scalar_one_or_none()
        if not book or not conv:
            logger.error("conversion_target_missing", book_id=book_id, conversion_id=conversion_id)
            return

        try:
            if slug is None:
                raise ValueError(f"Especialidade Papers desconhecida no mode {mode!r}")
            spec = get_specialty(slug)

            conv.status = "running"
            conv.started_at = datetime.now(timezone.utc)
            book.status = "processing"
            await db.commit()

            await _append_step(db, conv, "downloading", f"Baixando PDF do storage (Papers — {spec['label']})")
            os.makedirs(settings.temp_dir, exist_ok=True)
            ok = await asyncio.to_thread(download_from_supabase, pdf_path, local_pdf)
            if not ok:
                raise FileNotFoundError(f"Não foi possível baixar o PDF: {pdf_path}")

            await _append_step(db, conv, "analyzing", f"Processando PDF página a página (Papers — {spec['label']})")
            os.makedirs(work_dir, exist_ok=True)
            builder = PapersEpubBuilder(work_dir, mode)
            # pending.append é thread-safe no CPython (fila de progresso da thread)

            analysis = asyncio.create_task(asyncio.to_thread(
                analyze_pdf_papers, local_pdf, slug, work_dir, builder.add_chapter,
                None, pending.append,
            ))
            while not analysis.done():
                await asyncio.sleep(_PROGRESS_FLUSH_SECONDS)
                while pending:
                    await _append_step(db, conv, "analyzing", pending.pop(0))
            structure = analysis.result()
            while pending:
                await _append_step(db, conv, "analyzing", pending.pop(0))
            if structure.warnings:
                logger.warning("papers_analysis_warnings", book_id=book_id, warnings=structure.warnings)

            book.page_count = structure.pages_processed
            await db.commit()

            await _append_step(db, conv, "building_epub",
                               f"Gerando EPUB: {len(structure.chapters)} capítulos, {len(structure.images)} imagens")
            full_epub_local = get_epub_output_path(book_id, f"{book_id}_full.epub")
            os.makedirs(os.path.dirname(full_epub_local), exist_ok=True)
            await asyncio.to_thread(builder.finalize, structure, full_epub_local)
            await asyncio.to_thread(_validate_epub_zip, full_epub_local)

            full_epub_url = await upload_to_supabase(full_epub_local, f"epubs/{book_id}/full.epub")
            book.full_epub = full_epub_url or full_epub_local
            await db.commit()

            # Um EPUB por capítulo ("00 - Abertura" + capítulos + Referências),
            # montado a partir do EPUB completo (cópia zip→zip, sem cortar
            # arquivos), validado e registrado na mesma infraestrutura do
            # Fiel/Texto: epubs/{id}/chapters/chNNN.epub + linhas em Chapter.
            # O livro só fica "done" depois disso, para a tela já encontrar
            # os capítulos. full_epub (download completo e /reader) não muda.
            await _append_step(db, conv, "building_chapters", "Gerando EPUBs por capítulo")
            page_map = {c["filename"]: (c["first_page"], c["last_page"]) for c in structure.chapters}
            try:
                chapter_epubs = await asyncio.to_thread(
                    build_chapter_epubs, full_epub_local, os.path.join(work_dir, "capitulos"), page_map)
                invalid = [c for c in chapter_epubs if c.errors]
                if invalid:
                    raise ValueError("EPUB de capítulo inválido: " + "; ".join(
                        f"{c.title}: {c.errors[0]}" for c in invalid[:3]))
                rows = []
                for c in chapter_epubs:
                    url = await upload_to_supabase(c.path, f"epubs/{book_id}/chapters/ch{c.number:03d}.epub")
                    rows.append(Chapter(
                        book_id=uuid.UUID(book_id),
                        title=c.title,                 # "05 - Neurologia" (também é o nome do download)
                        chapter_number=c.number,       # 0 = Abertura (marca do Papers; o Fiel começa em 1)
                        start_page=c.start_page,
                        end_page=c.end_page,
                        epub_file=url or c.path,
                    ))
                db.add_all(rows)
                await _append_step(db, conv, "building_chapters",
                                   f"{len(chapter_epubs)} EPUBs por capítulo gerados e validados "
                                   f"({sum(c.size for c in chapter_epubs) / 1e6:.1f} MB)")
            except Exception as e:
                # O EPUB completo já está pronto e válido: uma falha na divisão
                # não derruba a conversão — o livro fica com 1 registro (o
                # livro inteiro), como antes desta etapa existir.
                logger.error("papers_chapter_epubs_failed", book_id=book_id, error=str(e), exc_info=True)
                await _append_step(db, conv, "building_chapters",
                                   f"Falha ao gerar EPUBs por capítulo ({e}); disponível só o livro inteiro")
                db.add(Chapter(
                    book_id=uuid.UUID(book_id),
                    title=structure.title,
                    chapter_number=1,
                    start_page=1,
                    end_page=structure.pages_processed or 1,
                    epub_file=full_epub_url or full_epub_local,
                ))
            chapter_epubs = rows = None

            book.status = "done"
            await db.commit()

            duration_ms = int((time.time() - start_time) * 1000)
            conv.status = "done"
            conv.finished_at = datetime.now(timezone.utc)
            conv.duration_ms = duration_ms
            await _append_step(db, conv, "done", f"Concluído em {duration_ms}ms")
            logger.info("papers_conversion_done", book_id=book_id, mode=mode, duration_ms=duration_ms,
                        hyphen_joins=len(structure.hyphen_joins), hyphen_kept=len(structure.hyphen_kept),
                        tables=structure.stats.get("quadro_modo:html", 0),
                        table_images=structure.stats.get("quadro_modo:imagem", 0))

        except Exception as e:
            print(traceback.format_exc(), flush=True)
            logger.error("papers_conversion_failed", book_id=book_id, mode=mode, error=str(e), exc_info=True)
            try:
                book.status = "error"
                book.error_message = str(e)
                conv.status = "error"
                conv.finished_at = datetime.now(timezone.utc)
                await _append_step(db, conv, "error", f"ERRO: {str(e)}")
            except Exception:
                logger.error("conversion_error_persist_failed", book_id=book_id, exc_info=True)
        finally:
            for path in (local_pdf,):
                try:
                    if os.path.exists(path):
                        os.unlink(path)
                except Exception:
                    pass
            shutil.rmtree(work_dir, ignore_errors=True)
            _release_memory(structure, builder)
            structure = builder = analysis = None
            pending.clear()
            gc.collect()
            try:
                import fitz
                fitz.TOOLS.store_shrink(100)  # esvazia o cache interno do MuPDF
            except Exception:
                pass
            rss_after = _rss_mb()
            logger.info("papers_rss_after", book_id=book_id, rss_mb=round(rss_after, 1),
                        delta_mb=round(rss_after - rss_before, 1))


def _release_memory(structure, builder) -> None:
    """Zera as estruturas grandes de uma conversão (o documento PDF já é
    fechado no finally de analyze_pdf_papers). Sem isso, listas de log de
    hifenização/quadros/eventos e metadados de imagens ficam vivos até a
    próxima coleta, somando entre conversões seguidas no mesmo processo."""
    if structure is not None:
        for name in ("hyphen_joins", "hyphen_kept", "table_log", "events", "images", "chapters", "warnings"):
            seq = getattr(structure, name, None)
            if hasattr(seq, "clear"):
                seq.clear()
        for name in ("stats", "styles"):
            d = getattr(structure, name, None)
            if hasattr(d, "clear"):
                d.clear()
        structure.cover = None
    if builder is not None:
        fc = getattr(builder, "figure_classes", None)
        if hasattr(fc, "clear"):
            fc.clear()
    # Acumuladores no nível do módulo gerador (ids de figura, classes de
    # tamanho): só seriam limpos no início da próxima conversão.
    from app.services import epub_generator_papers as gen
    gen._FIG_IDS.clear()
    gen._FIG_CLASS_LOG.clear()
