# pdf-to-epub — convenções do projeto

## Isolamento absoluto entre templates
- Cada template (medcel, generico, caderno, caderno_v2, papers…) é um pipeline
  totalmente separado: `*_processor_<template>.py`, `epub_generator_<template>.py`,
  `brand_<template>.css`, assets em `backend/app/assets/**/<template>/`.
- Pode-se COPIAR trechos de outro template como ponto de partida, mas nunca
  importar módulos de outro template nem alterá-los para atender a um novo.
- Correções em um template não podem mudar a saída de outro.
- Código compartilhado (routers, conversion_service, watchdog, workers, storage)
  só muda com proposta mínima e retrocompatível, confirmada antes pelo dono.

## Papers — especialidades
- A lista de especialidades do Papers existe em 2 lugares (backend
  `PAPERS_SPECIALTIES` em `backend/app/services/pdf_processor_papers.py` e
  frontend `PAPERS_SPECIALTIES` em `frontend/src/components/upload/DropzoneUpload.tsx`);
  ao adicionar uma, mudar os dois.

## Git
- Nunca commitar sem screenshot real (no /reader) aprovado pelo dono.
- `git push` é sempre manual — nunca executar.
- Pastas `_referencia_*` (PDFs/DOCX de referência) ficam fora do Git (.gitignore).

## Segurança
- Nunca pedir, registrar ou compartilhar credenciais, tokens ou conteúdo de `.env`.

## Conversões pesadas
- Processar página a página, gravar imagens direto em disco, liberar objetos e
  fechar o documento no fim (a instância do Render tem pouca memória).
- Pipelines devem aceitar intervalo de páginas opcional para teste.
