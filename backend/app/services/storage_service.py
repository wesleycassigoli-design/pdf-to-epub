import os
import uuid
import hashlib
import aiofiles
from pathlib import Path
from fastapi import UploadFile, HTTPException
from supabase import create_client, Client
from app.config import get_settings
import structlog

logger = structlog.get_logger()
settings = get_settings()

ALLOWED_EXTENSIONS = {".pdf", ".docx"}

# Magic bytes de cada tipo aceito
PDF_MAGIC = b"%PDF"
DOCX_MAGIC = b"PK"  # .docx é um arquivo ZIP


def _get_supabase() -> Client | None:
    if settings.supabase_url and settings.supabase_service_key:
        return create_client(settings.supabase_url, settings.supabase_service_key)
    return None


def _sanitize_filename(name: str) -> str:
    """
    Remove caracteres perigosos E não-ASCII do nome do arquivo.

    Usado pra construir a CHAVE de objeto no Supabase Storage — que rejeita
    com 400 "InvalidKey" qualquer chave com caractere não-ASCII (ex: "Í").
    Sem isso, o upload falha silenciosamente (upload_to_supabase engole a
    exceção e retorna None) e a conversão é enfileirada apontando pra um
    arquivo que nunca existiu no storage, estourando "FileNotFoundError" só
    minutos depois, no download.

    Antes só filtrava com `\\w` do regex — Unicode-aware por padrão no Python
    3, então acentos passavam batido apesar do nome da função. Corrigido
    decompondo (NFKD) e descartando os diacríticos antes do filtro ASCII.
    """
    import re
    import unicodedata
    # NFKD decompõe "Í" em "I" + acento combinante separado; ao codificar em
    # ASCII com errors="ignore", o acento (que não é ASCII) é descartado e
    # sobra só o "I" — efetivamente removendo o diacrítico.
    ascii_only = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    # Mantém apenas alfanuméricos ASCII, pontos, hífens e underscores
    safe = re.sub(r"[^\w\-.]", "_", ascii_only, flags=re.ASCII)
    # Evita path traversal
    safe = Path(safe).name
    return safe[:200] or "arquivo"  # nunca deixa vazio (ex: nome só com CJK)


async def validate_and_save_upload(file: UploadFile) -> tuple[str, str, int, str]:
    """
    Valida o arquivo (PDF ou DOCX), salva temporariamente e retorna:
    (temp_path, sanitized_name, file_size, file_type)
    file_type: "pdf" ou "docx"
    """
    original_name = file.filename or "unnamed.pdf"
    ext = Path(original_name).suffix.lower()

    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_TYPE", "message": "Apenas arquivos PDF ou DOCX são aceitos"}
        )

    file_type = "pdf" if ext == ".pdf" else "docx"

    # Lê o arquivo em chunks para validar tamanho
    os.makedirs(settings.temp_dir, exist_ok=True)
    temp_filename = f"{uuid.uuid4()}{ext}"
    temp_path = os.path.join(settings.temp_dir, temp_filename)

    total_size = 0
    async with aiofiles.open(temp_path, "wb") as out:
        while chunk := await file.read(1024 * 1024):  # 1MB chunks
            total_size += len(chunk)
            if total_size > settings.max_upload_bytes:
                os.unlink(temp_path)
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "FILE_TOO_LARGE",
                        "message": f"Arquivo excede o limite de {settings.max_upload_mb}MB"
                    }
                )
            await out.write(chunk)

    # Valida magic bytes de acordo com o tipo
    with open(temp_path, "rb") as f:
        header = f.read(4)

    if file_type == "pdf" and header != PDF_MAGIC:
        os.unlink(temp_path)
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_PDF", "message": "O arquivo não é um PDF válido"}
        )

    if file_type == "docx" and not header.startswith(DOCX_MAGIC):
        os.unlink(temp_path)
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_DOCX", "message": "O arquivo não é um DOCX válido"}
        )

    sanitized_name = _sanitize_filename(original_name)
    logger.info("upload_validated", filename=sanitized_name, size_bytes=total_size, file_type=file_type)
    return temp_path, sanitized_name, total_size, file_type


async def upload_to_supabase(local_path: str, storage_path: str) -> str | None:
    """Faz upload para Supabase Storage. Retorna URL pública ou None se não configurado."""
    supabase = _get_supabase()
    if not supabase:
        logger.warning("supabase_not_configured", action="skipping_upload")
        return None

    try:
        with open(local_path, "rb") as f:
            data = f.read()

        result = supabase.storage.from_(settings.supabase_storage_bucket).upload(
            path=storage_path,
            file=data,
            file_options={"content-type": "application/octet-stream", "upsert": "true"}
        )

        url = supabase.storage.from_(settings.supabase_storage_bucket).get_public_url(storage_path)
        logger.info("supabase_upload_ok", path=storage_path)
        return url
    except Exception as e:
        logger.error("supabase_upload_failed", error=str(e), path=storage_path)
        return None


def get_epub_output_path(book_id: str, filename: str) -> str:
    """Retorna caminho local para salvar EPUB gerado."""
    os.makedirs(settings.output_dir, exist_ok=True)
    safe_name = _sanitize_filename(filename)
    return os.path.join(settings.output_dir, f"{book_id}_{safe_name}")

def list_storage_objects(prefix: str = "") -> list[tuple[str, int]]:
    """
    Lista recursivamente todos os objetos do bucket sob `prefix` (não lista
    pastas — só arquivos). Retorna [(caminho_completo, tamanho_bytes), ...].

    A API de listagem do Supabase Storage não é recursiva nem paginada
    automaticamente: cada chamada devolve só um nível (pastas vêm com
    id=None) e no máximo `limit` itens, daí a paginação manual por offset
    e a recursão explícita nas subpastas.
    """
    supabase = _get_supabase()
    if not supabase:
        return []

    bucket = supabase.storage.from_(settings.supabase_storage_bucket)
    objects: list[tuple[str, int]] = []
    limit = 1000
    offset = 0

    while True:
        entries = bucket.list(prefix, {"limit": limit, "offset": offset})
        if not entries:
            break
        for entry in entries:
            name = entry.get("name", "")
            full_path = f"{prefix}/{name}" if prefix else name
            if entry.get("id") is None:
                objects.extend(list_storage_objects(full_path))
            else:
                size = (entry.get("metadata") or {}).get("size", 0) or 0
                objects.append((full_path, size))
        if len(entries) < limit:
            break
        offset += limit

    return objects


def delete_storage_paths(paths: list[str]) -> int:
    """Apaga uma lista de caminhos do bucket (em lotes de 100, limite prático
    da API de remoção do Supabase Storage). Retorna quantos caminhos foram
    enviados para remoção."""
    supabase = _get_supabase()
    if not supabase or not paths:
        return 0

    bucket = supabase.storage.from_(settings.supabase_storage_bucket)
    deleted = 0
    for i in range(0, len(paths), 100):
        batch = paths[i:i + 100]
        try:
            bucket.remove(batch)
            deleted += len(batch)
        except Exception as e:
            logger.error("supabase_delete_failed", error=str(e), batch_size=len(batch))
    return deleted


def delete_book_storage(book_id: str) -> tuple[int, int]:
    """
    Apaga do Storage TODOS os objetos deste book (original em pdfs/{id}/ ou
    docxs/{id}/, EPUB completo e capítulos em epubs/{id}/) — lista cada
    prefixo na hora em vez de reconstruir nomes de arquivo, o que também
    limpa capítulos/sobras órfãs sem precisar saber quantos existem.
    Retorna (quantidade_de_arquivos, bytes_liberados).
    """
    all_objects: list[tuple[str, int]] = []
    for prefix in (f"pdfs/{book_id}", f"docxs/{book_id}", f"epubs/{book_id}"):
        all_objects.extend(list_storage_objects(prefix))

    if not all_objects:
        return 0, 0

    paths = [path for path, _ in all_objects]
    total_bytes = sum(size for _, size in all_objects)
    delete_storage_paths(paths)
    return len(paths), total_bytes


def download_from_supabase(storage_path: str, local_path: str) -> bool:
    """Baixa um arquivo do Supabase Storage para o disco local. Retorna True se OK."""
    supabase = _get_supabase()
    if not supabase:
        logger.warning("supabase_not_configured", action="skipping_download")
        return False
    try:
        data = supabase.storage.from_(settings.supabase_storage_bucket).download(storage_path)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "wb") as f:
            f.write(data)
        logger.info("supabase_download_ok", path=storage_path)
        return True
    except Exception as e:
        logger.error("supabase_download_failed", error=str(e), path=storage_path)
        return False
