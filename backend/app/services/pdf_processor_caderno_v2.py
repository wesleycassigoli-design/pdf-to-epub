"""
pdf_processor_caderno_v2.py
Extração do template "Caderno de Conceitos Matadores — v2" — fonte PDF.
Completamente isolado de pdf_processor.py (pipeline Fiel/Texto), docx_processor*.py
e epub_generator*.py existentes: nenhuma função é importada desses módulos, mesmo
que duplique lógica (extração de span, heurísticas de heading/bullet/destaque) —
isolamento total é intencional, para este e os demais templates evoluírem sem
risco de regressão cruzada.

Usa pymupdf (fitz) — page.get_text("dict") por página, span a span, com
font/size/color/bbox. Cada "block" (type 0) retornado pelo PyMuPDF já
corresponde, neste documento de referência (InDesign), a um parágrafo ou item
de lista completo (marcador "•"/"◦" como 1ª linha do próprio bloco + linhas
de texto seguintes) — não é necessário agrupar linhas manualmente.

Heurísticas de detecção (engenharia reversa de
_referencia_caderno_v2/00_MODELO_CONCEITOS_MATADORES_2026.pdf via inspeção
span a span; ver comentários de cada função para os valores observados).

IMPORTANTE — cor NÃO é sinal confiável de detecção (ver rule 2/3/6/14
abaixo): confirmado por inspeção direta de um segundo PDF de referência
(_referencia_caderno_v2/caderno_v2_novos_assets/MODELO_BASE_PARA_
OUTOMATIZADOR.pdf) que o esquema de cores pode vir INVERTIDO em relação ao
primeiro PDF (títulos de capítulo em magenta em vez de navy, "Como cai na
prova" em navy em vez de magenta, "Gabarito:" em navy em vez de magenta
mesmo dentro do MESMO documento onde "Comentários:" e o identificador de
prova continuam magenta). Cor só é usada como sinal SECUNDÁRIO (estilização
e desambiguação de "subtítulo sem número" vs. corpo), nunca como requisito
único de detecção de heading/prova/gabarito.

1. Cabeçalho/rodapé: bloco de uma linha, Bold, size~10, cor de marca (navy
   OU magenta — varia por PDF), posicionado nos ~60pt do topo (cabeçalho:
   nome do capítulo) OU nos ~60pt da base (rodapé: número da página) —
   descartado sempre.
2. Título de capítulo/subcapítulo: bloco Bold, size >= 13 (sinal primário:
   PADRÃO DE TEXTO — o próprio prefixo numérico, ex. "1", "1.1", "1.2.1" —
   não a cor, que varia por PDF).
   - Texto casa com "^\\d+(\\.\\d+)*\\.?\\s" → nível = quantidade de números
     separados por ponto no prefixo ("1"→1, "1.1"→2, "1.2.1"→3) →
     <h2/h3/h4 id="sigil_toc_id_N"> conforme o nível, sempre no sumário
     gerado (e no toc.ncx).
   - Sem prefixo numérico, mas Bold+size no range E cor de marca (navy OU
     magenta) → <h3 class="sigil_not_in_toc"> (subtítulo introdutório/de
     fechamento, ex. "Vigilância epidemiológica", "Referências" — nunca
     no sumário).
   - A cor REAL usada nos headings deste documento é detectada na primeira
     ocorrência e aplicada via <style> embutido no <head> do XHTML gerado
     (CadernoV2Structure.heading_color) — o CSS estático continua com um
     valor padrão (navy) só como fallback de último caso.
3. "Como cai na prova" (com ou sem "!"): bloco Bold, size >= 12, texto casa
   (case-insensitive, acento-insensitive) com "como cai na prova!?" —
   independente de cor → <h3 class="sigil_not_in_toc como-cai-na-prova">
   com o ícone ICONE_ComoCaiNaProva.png (ver rule 13), cor real detectada
   aplicada via <style> embutido (CadernoV2Structure.como_cai_na_prova_color).
   O bloco imediatamente seguinte, se inteiramente Bold+cor de marca
   (ex.: "2023 - HOB"), é o identificador da prova → <p><b>texto</b></p>.
4. Bullets: bloco cuja 1ª linha é só o marcador "•" (nível 0, sempre) ou "◦"
   (fonte pode ser ArialMT) → <li>. "•" é sempre nível 0. "◦" pode
   representar os níveis 1, 2 OU 3 (mesmo glifo nos 3 — só muda o recuo no
   PDF de origem), então PRECISA usar indentação aqui (x0 do bloco) — a
   distinção •/◦ em si continua pelo glifo, nunca pela indentação; só a
   subdivisão DENTRO da família "◦" depende de indentação, por não haver
   outro sinal disponível. Nível calculado por
   _circle_bullet_level(): agrupa x0 em até 3 "baldes" (CIRCLE_BULLET_
   MAX_DEPTH) por LISTA CONTÍGUA (reseta quando um bloco não-list_item é
   emitido entre dois bullets — mesmo critério que o epub_generator usa
   pra fechar a pilha de <ul>), com tolerância CIRCLE_BULLET_INDENT_
   TOLERANCE_PT pra absorver pequenas variações de kerning/arredondamento
   do PDF. PDF com só 2 níveis no total (caso mais comum, confirmado nos
   PDFs de referência) nunca cria um 2º/3º balde — todo "◦" fica nível 1,
   sem regressão.
5. Caixa de destaque ("conceito matador"), padrão ANTIGO (sem tag oculta —
   ver rule 14 pro padrão novo): bloco (que NÃO é bullet) cujo PRIMEIRO
   span é Bold e cuja cor NÃO é uma das cores de heading (navy #182143 /
   magenta #ce0058) — na prática sempre #333333 (cor do corpo), com uma
   única observação de #464e69 num rótulo com fonte trocada (NunitoSans) no
   PDF de referência, tratada aqui como o mesmo padrão editorial
   (normalizada visualmente, sem tentar reproduzir a fonte incidental) — e
   cujo texto até o primeiro ":" (soma dos spans bold iniciais) tem menos
   de DESTAQUE_LABEL_MAX_CHARS caracteres. Mantido como fallback: é o único
   padrão que o primeiro PDF de referência usa (não tem a tag oculta da
   rule 14).
6. "Gabarito: x" / "Comentário(s):": bloco inteiramente Bold+cor de marca
   (navy OU magenta — no 2º PDF de referência "Gabarito:" sai navy embora
   "Comentários:" e o identificador de prova do MESMO documento sejam
   magenta) que não é o heading "Como cai na prova" → <p><b>texto</b></p>
   (mesmo tratamento do identificador de prova da regra 3). A cor de
   exibição em si continua fixa (magenta, `.gabarito-comentario` do CSS) —
   é uma convenção visual própria do app, não uma reprodução literal da
   cor de origem (que, como visto, pode nem ser consistente dentro do
   próprio PDF).
7. Itálico: span AfyaSans-Italic (ou *-BoldItalic) dentro de um bloco →
   <i>/<b><i> inline.
8. Continuação entre páginas: quando o PDF quebra um parágrafo/item de
   lista no meio, o texto restante aparece como um bloco novo, sem marcador,
   no topo da página seguinte. Detectado por: bloco sem padrão especial
   (cairia no fallback da regra 11) + página diferente do bloco anterior +
   já existe um bloco de conteúdo aberto para anexar. Anexado ao bloco
   anterior em vez de criar um novo.
9. INCIDÊNCIA: página com um span "INCIDÊNCIA" (Bold, size>=28). Pares
   número-grande (Bold, size>=40, branco) + rótulo (Regular, branco/quase
   branco) pareados por proximidade vertical de bbox. Se o padrão não
   bater, página pulada sem travar a conversão (página opcional).
10. SUMÁRIO: página com um span "SUMÁRIO" (Bold, size>=28) — conteúdo da
    página descartado (o EPUB gera seu próprio sumário a partir dos
    capítulos detectados pela regra 2).
11. Capa: página 1 do PDF, sempre descartada (convenção fixa do template).
    Créditos: página cujo texto contém "direitos reservados" — descartada.
12. Fallback: qualquer bloco que não bata com nenhuma regra acima entra
    como <p> normal (bold/itálico inline preservados). Nunca trava por
    padrão não reconhecido, nunca perde conteúdo — registrado em warnings.
13. Caixa de "Como cai na prova!": o enunciado (identificador de prova +
    pergunta) e os comentários ficam sobre um retângulo rosa-claro
    (fill ≈ rgb(0.99, 0.95, 0.97)) desenhado via page.get_drawings() — não
    aparece na extração de texto/imagem, só nos "drawings" vetoriais da
    página. Detectado por página (_merged_prova_caixa_regions): os
    retângulos com esse fill são mesclados num intervalo vertical por
    caixa visual (o mesmo retângulo é desenhado em vários pedaços
    sobrepostos, provavelmente pelos cantos arredondados). Um bloco cujo
    centro vertical cai dentro de um desses intervalos, NA SUA PRÓPRIA
    PÁGINA, é marcado in_prova_caixa=True — só se aplica aos tipos
    "gabarito_comentario" (identificador de prova / "Comentários:") e
    "paragraph" (enunciado / itens a/b/c/d dos comentários), nunca a
    heading/bullet/destaque. "Gabarito: x" e as alternativas soltas
    (a/b/c/d da pergunta) NUNCA caem dentro da caixa (confirmado
    visualmente no PDF de referência) — ficam fora, sem alteração. Como a
    caixa é redesenhada em cada página que ocupa, a checagem por página
    já resolve sozinha o caso de caixa que continua na página seguinte —
    não precisa de lógica de continuação dedicada. Se o PDF não tiver
    esses retângulos (rule fix opcional), in_prova_caixa fica sempre
    False e o texto sai como antes, sem caixa — nunca trava por falta do
    padrão.
14. Bloco "importante" via tag oculta: confirmado no MODELO_BASE_PARA_
    OUTOMATIZADOR.pdf — a equipe editorial marca o parágrafo com o texto
    literal "# Importante"/"#IMPORTANTE" (case/espaço-insensitive),
    posicionado como um bloco próprio na página (na prática, sem negrito
    nem cor de marca — não é um heading nem seria pego pela regra 5). Esse
    texto NUNCA aparece no resultado (é invisível também no PDF de origem —
    convenção de automação, não conteúdo editorial). Ao encontrar o bloco
    da tag, só o bloco de conteúdo IMEDIATAMENTE seguinte (em ordem de
    leitura, após o reordenamento por posição) vira "importante" — SEM
    checagem de retângulo desenhado ao redor (removida em 2026-08-31,
    Ajuste 6 regressão fix: o modo "region", que expandia o escopo pra
    TODOS os blocos dentro de um retângulo detectado geometricamente,
    engolia conteúdo sem relação alguma com a tag no book real
    "01_ATENDIMENTO_INICIAL_AO_POLITRAUMATIZADO" — um heading numerado
    inteiro, uma legenda de "Quadro N", e conteúdo que deveria ser caixa
    "conceito matador", todos por coincidirem geometricamente perto da
    tag). Mesmo esse único bloco seguinte NUNCA vira "importante" se já
    bater como heading numerado, legenda de tabela/figura ("Quadro N"/
    "Figura N"/"Tabela N"), ou qualquer heurística de caixa "conceito
    matador" (regra 5) — ver _importante_scope_excludes: esses SEMPRE têm
    prioridade sobre a tag, mesmo sendo o "próximo bloco" por coincidência
    de layout; o flag é consumido de qualquer forma (só se aplica UMA vez,
    mesma semântica da regra 15), e o bloco cai no fluxo normal quando
    excluído. Diferente da caixa "conceito matador" (regras 5/15/19 —
    ícone + borda), o bloco "importante" (Ajuste 6, 2026-08-31) é
    <p class="importante"> só com recuo e cor navy, sem ícone/borda/caixa
    — a tag é só um GATILHO de detecção, nunca produz o mesmo estilo
    visual da caixa de destaque. A regra 5 continua funcionando à parte,
    sem tag — é o único padrão que o primeiro PDF de referência usa.
15. Caixa de "conceito matador", TERCEIRO padrão (sem negrito, sem ":",
    sem tag oculta): frase-definição curta posicionada IMEDIATAMENTE
    abaixo de um heading numerado (rule 2) — ex. "Proporção de acertos em
    geral." logo após "4. Acurácia". Visualmente contida numa caixa
    desenhada na página (fill OU stroke — o estilo mudou de preenchido
    pra borda fina em 2026-08-27, ver rule 5/CSS .destaque, então as duas
    variantes contam aqui, sem restrição de cor: _merged_generic_box_regions).
    Detecção: ao emitir um heading numerado, marca um "próximo bloco
    pendente"; se esse bloco imediatamente seguinte (mesma página) não é
    ele mesmo um heading/subtítulo/"como cai na prova"/bloco totalmente
    estilizado (rule 3/6) e cai dentro de alguma caixa desenhada, vira
    destaque. O flag é consumido (resetado) neste bloco imediatamente
    seguinte de qualquer forma, mesmo quando não bate — só se aplica UMA
    vez por heading. As regras 5 e 14 continuam funcionando à parte, sem
    depender de vir logo após um heading — são 3 rotas de detecção agora.
16. Tabela ("Quadro N"): grade detectada via page.find_tables() (PyMuPDF —
    linhas retas desenhadas formando um grid). Cada bloco de texto cuja
    posição cai dentro da bbox de uma tabela detectada NUNCA é processado
    como parágrafo solto (rule 12/fallback) — a tabela inteira já vem
    extraída estruturada (1ª linha = cabeçalho, demais = corpo) do
    page.find_tables(), então só o PRIMEIRO bloco de célula encontrado
    (em ordem de leitura) dispara a emissão do bloco "table"; os demais
    blocos de célula da mesma tabela são silenciosamente pulados (já
    fazem parte do "table" emitido). A legenda ("Quadro N – ...") fica
    fora da bbox da tabela — não é afetada, continua pelo fallback normal.
17. Fração/equação (ex. VPP, VPN, sensibilidade, razão de verossimilhança):
    dois blocos de texto CURTOS (até FRACTION_MAX_OPERAND_CHARS caracteres
    cada — evita casar com dois parágrafos normais separados por uma linha
    decorativa qualquer), um imediatamente acima e outro imediatamente
    abaixo de uma linha reta e curta desenhada na página (get_drawings(),
    type "s", bbox de altura ~0 — rect.y0==rect.y1), com sobreposição
    horizontal entre os dois blocos e a linha. Os dois blocos (nunca
    tabela, nunca heading — geometricamente nunca seriam, mas a checagem
    de tabela tem prioridade e roda antes) viram uma unidade "fracao"
    (numerador + denominador), não dois <p> soltos. Cada linha só é usada
    UMA vez (o par mais próximo geometricamente); blocos já usados num par
    não entram em outro. Sem barra desenhada correspondente (PDF sem esse
    padrão visual), nenhum bloco vira fração — cai no fallback normal
    (rule 12), como antes desta regra existir.
18. Imagem genérica do corpo (ex. gráfico/figura inserido como imagem no
    PDF, como uma curva ROC) — DIFERENTE dos ícones fixos (ICONE_
    ConceitoMatador/ComoCaiNaProva), que são sempre assets próprios do app,
    nunca extraídos do PDF. Detectada via page.get_image_info(xrefs=True)
    + doc.extract_image(xref) — bytes reais da imagem embutida no PDF.
    Filtrada por área mínima (IMAGEM_MIN_AREA_PT2) pra não capturar
    ícones/decorações pequenas incidentalmente embutidas como raster.
    Posicionada na ordem de leitura por proximidade vertical (y0 da
    imagem vs. y0 dos blocos de texto da página) — inserida no fluxo
    ANTES do primeiro bloco de texto cujo topo esteja abaixo do topo da
    imagem (funciona bem o bastante pro caso comum: imagem, depois a
    legenda "Figura N" logo abaixo). PDF sem imagens compatíveis não gera
    nenhum bloco "imagem" — nunca trava a conversão.
"""

import base64
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime

import fitz  # PyMuPDF
import structlog

logger = structlog.get_logger()


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def _dbg(tag: str, msg: str) -> None:
    print(f"[DEBUG {_ts()}] [pdf_processor_caderno_v2:{tag}] {msg}", flush=True)


# ─── Constantes de detecção ───────────────────────────────────────────────────

NAVY = "#182143"
MAGENTA = "#ce0058"
HEADING_COLORS = {NAVY, MAGENTA}

# Faixa (em pt) a partir da borda superior/inferior da página onde
# cabeçalho/rodapé de impressão são procurados (rule 1) — alargada de 50
# pra 60 como margem de segurança extra (a causa raiz real do cabeçalho não
# detectado no 2º PDF de referência era a cor — ver _is_header_footer_block —
# mas a posição em si já variava um pouco menos que isso; a folga é
# defensiva, não estritamente necessária pro caso observado).
HEADER_FOOTER_BAND_PT = 60

# Texto até o primeiro ":" de um possível rótulo de destaque (rule 5) —
# "~60" no material de referência de origem; ajustado com folga após
# validação empírica contra o PDF de exemplo (o rótulo mais longo
# observado, "Notificação ao SINAN (Sistema de Informação de Agravos de
# Notificação)", tem 70 caracteres).
DESTAQUE_LABEL_MAX_CHARS = 90

# Tamanho (pt) de heading — primário pra detecção (rule 2), junto do padrão
# de texto numérico; cor NÃO entra aqui de propósito (ver módulo docstring).
# Teto alto o bastante pra cobrir os ~13-15pt observados nos dois PDFs de
# referência com folga, mas abaixo dos tamanhos "especiais" (INCIDÊNCIA/
# SUMÁRIO ~32pt, números da página de incidência ~40-50pt) — que de qualquer
# forma já são descartados por página antes de chegar aqui.
HEADING_SIZE_MIN = 13.0
HEADING_SIZE_MAX = 20.0

# Nível do heading = quantidade de segmentos numéricos separados por ponto
# no prefixo ("1" -> nível 1, "1.1"/"1.2" -> nível 2, "1.2.1" -> nível 3).
NUMBERED_HEADING_LEVEL_RE = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+\S")

# "Como cai na prova" — com ou sem "!" (o 2º PDF de referência não usa "!").
COMO_CAI_NA_PROVA_RE = re.compile(r"^como cai na prova!?$")

# Tag oculta de automação (rule 14) — nunca aparece no resultado.
IMPORTANTE_HIDDEN_TAG_RE = re.compile(r"#\s*importante", re.IGNORECASE)

ICONE_CONCEITO_MATADOR = "ICONE_ConceitoMatador"


def _is_bold_span(span: dict) -> bool:
    font = (span.get("font") or "").lower()
    return "bold" in font or bool(span.get("flags", 0) & 2**4)


def _is_italic_span(span: dict) -> bool:
    font = (span.get("font") or "").lower()
    return "italic" in font or bool(span.get("flags", 0) & 2**1)


def _color_hex(color) -> str:
    if color is None:
        return "#000000"
    return "#%06x" % color


def _strip_accents_lower(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    return "".join(c for c in norm if not unicodedata.combining(c)).lower()


# Alternativa solta de múltipla escolha ("a) texto", "b) texto"...) — nunca é
# continuação de um parágrafo anterior, mesmo quando cai como 1º bloco de uma
# nova página (rule 8): é sempre uma opção nova. Sem essa checagem, uma
# alternativa "a)" que comece bem no topo de uma página era incorretamente
# grudada no fim do enunciado da página anterior.
_LETTERED_OPTION_RE = re.compile(r"^[a-e]\)\s")


# ─── Estruturas de dados ──────────────────────────────────────────────────────

@dataclass
class CadernoV2Image:
    filename: str
    data_b64: str
    media_type: str


@dataclass
class IncidenciaItem:
    number: str
    label: str


@dataclass
class IncidenciaData:
    intro: str
    items: list[IncidenciaItem] = field(default_factory=list)


@dataclass
class CadernoV2Block:
    # capitulo_titulo | subtitulo | como_cai_na_prova | prova_label |
    # gabarito_comentario | destaque | importante | list_item | paragraph |
    # incidencia | hr | table | fracao | imagem
    block_type: str
    content: str = ""
    toc_id: int | None = None
    marker_level: int = 0
    heading_level: int = 1  # só relevante pra capitulo_titulo — 1="1", 2="1.1", 3="1.2.1" (rule 2)
    incidencia: IncidenciaData | None = None
    in_prova_caixa: bool = False  # rule 13 — dentro da caixa rosa de "Como cai na prova!"
    table_header: list[str] | None = None  # só "table" (rule 16) — 1ª linha da grade
    table_rows: list[list[str]] | None = None  # só "table" (rule 16) — linhas de corpo
    denominator: str = ""  # só "fracao" (rule 17) — content é o numerador


@dataclass
class CadernoV2Structure:
    title: str
    blocks: list[CadernoV2Block] = field(default_factory=list)
    toc_entries: list[tuple] = field(default_factory=list)  # [(toc_id, text, level), ...]
    original_filename: str = ""
    warnings: list[str] = field(default_factory=list)
    used_font_fallback: bool = False  # AfyaSansPro subset extraído do PDF (sempre True hoje)
    # Cor REAL detectada no PDF de origem pra heading/"Como cai na prova" (rule
    # 2/3) — pode ser navy OU magenta dependendo do documento (confirmado
    # invertido entre os dois PDFs de referência); usada pelo epub_generator
    # pra gerar um <style> de override no XHTML, em vez de fixar uma cor só.
    heading_color: str = NAVY
    como_cai_na_prova_color: str = MAGENTA
    images: list[CadernoV2Image] = field(default_factory=list)  # rule 18 — imagens genéricas extraídas do corpo do PDF


# ─── Runs inline (bold/itálico) ───────────────────────────────────────────────

def _escape_html(text: str) -> str:
    return (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))


def _line_text(line: dict) -> str:
    return "".join(s.get("text", "") for s in line.get("spans", []))


def _line_last_real_span_text(line: dict) -> str:
    for s in reversed(line.get("spans", [])):
        if s.get("text", "").strip():
            return s.get("text", "")
    return ""


def _line_first_real_span_text(line: dict) -> str:
    for s in line.get("spans", []):
        if s.get("text", "").strip():
            return s.get("text", "")
    return ""


# Tolerância (pt) pra considerar que o x1 de uma linha "bate" no x1 do
# bloco (rule fix — hifenização de quebra de linha): o bloco é a bbox
# mínima que envolve todas as suas linhas, então a linha mais larga tem
# x1 == bloco.x1 exatamente; a folga é só por arredondamento de ponto
# flutuante do PyMuPDF.
HYPHEN_LINE_MARGIN_TOLERANCE_PT = 3.0


def _should_dehyphenate(line: dict, next_line: dict, block_bbox) -> bool:
    """Palavra quebrada no fim de uma linha (hífen de hifenização, não um
    hífen "de verdade" no meio do texto como em "COVID-19"): só remove o
    hífen quando ele cai exatamente na quebra de linha — a linha atual
    bate na margem direita do parágrafo (bbox largo, não termina cedo) E
    a próxima linha começa com minúscula sem espaço (continuação da
    mesma palavra)."""
    last_text = _line_last_real_span_text(line).rstrip()
    if len(last_text) < 2 or not last_text.endswith("-"):
        return False
    if not block_bbox:
        return False
    line_bbox = line.get("bbox")
    if not line_bbox:
        return False
    if abs(line_bbox[2] - block_bbox[2]) > HYPHEN_LINE_MARGIN_TOLERANCE_PT:
        return False
    next_text = _line_first_real_span_text(next_line)
    if not next_text:
        return False
    first_char = next_text[0]
    return first_char.isalpha() and first_char.islower()


_TRAILING_HYPHEN_RE = re.compile(r"-((?:</[a-zA-Z]+>)*)\s*$")
_LEADING_TAG_RE = re.compile(r"^(?:<[a-zA-Z]+>)*")


def _strip_trailing_hyphen(text: str) -> str:
    return _TRAILING_HYPHEN_RE.sub(r"\1", text, count=1)


def _html_ends_with_hyphenated_word(html: str) -> bool:
    """Mesma checagem de hifenização de _should_dehyphenate, mas para o
    HTML já renderizado (usado na regra 8 — continuação entre páginas,
    onde não há mais bbox de linha à mão pra comparar com a margem do
    bloco; a quebra de página em si já é o sinal de que o texto foi
    cortado). Confirma que o "-" está colado numa letra (não é um traço
    isolado como " — ")."""
    stripped = html.rstrip()
    m = _TRAILING_HYPHEN_RE.search(stripped)
    if not m:
        return False
    before = stripped[:m.start()]
    return bool(before) and before[-1].isalpha()


def _html_first_visible_char(html: str) -> str:
    stripped = _LEADING_TAG_RE.sub("", html)
    return stripped[0] if stripped else ""


def _block_runs(block: dict, skip_first_line: bool = False) -> list[dict]:
    """Achata todas as linhas do bloco numa lista única de "runs"
    ({"text", "bold", "italic"}), na ordem de leitura, já com a
    hifenização de quebra de linha resolvida: quando uma linha termina em
    "-" bem na margem direita do parágrafo e a linha seguinte começa com
    minúscula, o hífen é removido e as duas são unidas sem separador
    (reconstituindo a palavra, ex. "conceito ma-" + "tador." vira
    "conceito matador."). Nos demais casos, um espaço é inserido entre
    linhas (a quebra de linha do PDF não inclui esse espaço no texto)."""
    raw_lines = block.get("lines", [])
    if skip_first_line:
        raw_lines = raw_lines[1:]
    lines = [ln for ln in raw_lines if _line_text(ln).strip()]
    block_bbox = block.get("bbox")

    runs: list[dict] = []
    for i, line in enumerate(lines):
        line_spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
        if not line_spans:
            continue
        if runs:
            if _should_dehyphenate(lines[i - 1], line, block_bbox):
                last = runs[-1]
                stripped = last["text"].rstrip()
                runs[-1] = {**last, "text": stripped[:-1]}
            else:
                # Normaliza espaço no fim da linha anterior antes do
                # separador explícito, pra não duplicar espaço quando o
                # último span da linha já termina com um.
                last = runs[-1]
                runs[-1] = {**last, "text": last["text"].rstrip()}
                runs.append({"text": " ", "bold": False, "italic": False})
        for s in line_spans:
            runs.append({
                "text": s.get("text", ""),
                "bold": _is_bold_span(s),
                "italic": _is_italic_span(s),
            })
    return runs


def _block_text(block: dict, skip_first_line: bool = False) -> str:
    return "".join(r["text"] for r in _block_runs(block, skip_first_line)).strip()


def _runs_to_html(runs: list[dict]) -> str:
    parts = []
    for r in runs:
        text = _escape_html(r["text"])
        if not text.strip():
            parts.append(text)
            continue
        if r["bold"] and r["italic"]:
            parts.append(f"<b><i>{text}</i></b>")
        elif r["bold"]:
            parts.append(f"<b>{text}</b>")
        elif r["italic"]:
            parts.append(f"<i>{text}</i>")
        else:
            parts.append(text)
    return "".join(parts)


def _block_html(block: dict, skip_first_line: bool = False) -> str:
    """HTML inline (bold/itálico) do bloco inteiro, com a hifenização de
    quebra de linha já resolvida (ver _block_runs)."""
    return _runs_to_html(_block_runs(block, skip_first_line)).strip()


# ─── Classificação de blocos ──────────────────────────────────────────────────

def _first_real_span(block: dict) -> dict | None:
    for line in block.get("lines", []):
        for span in line.get("spans", []):
            if span.get("text", "").strip():
                return span
    return None


def _block_first_line_marker(block: dict) -> str | None:
    """Se a 1ª linha do bloco é só um marcador de bullet ("•"/"◦",
    possivelmente com tab antes), retorna o glifo; caso contrário None."""
    lines = block.get("lines", [])
    if not lines:
        return None
    text = _line_text(lines[0]).strip()
    if text in ("•", "◦"):
        return text
    return None


# Tolerância (pt) pra agrupar bullets "◦" na mesma "coluna" de indentação —
# diferenças menores que isso são a mesma coluna visual (kerning/
# arredondamento do PDF); maiores indicam um nível mais profundo dentro da
# lista contígua atual (rule 4 estendida — 4 níveis de bullet).
CIRCLE_BULLET_INDENT_TOLERANCE_PT = 6.0

# "◦" pode representar no máximo 3 níveis dentro da própria família (níveis
# globais 1, 2, 3 — "•" é sempre o nível global 0) — 4 níveis de bullet no
# total, conforme o padrão editorial do template.
CIRCLE_BULLET_MAX_DEPTH = 3


def _circle_bullet_level(x0: float, buckets: list[float]) -> int:
    """Nível (1, 2 ou 3) de um marcador "◦" dentro da LISTA CONTÍGUA atual,
    por indentação relativa (x0 do bloco) — os 3 níveis usam o mesmo glifo,
    diferindo só no recuo, então não há outro sinal disponível pra
    distingui-los. `buckets` é o estado mutável (compartilhado, mutado
    in-place) da lista contígua atual: cada posição é o x0 de referência já
    visto pra um nível; resetado pelo chamador quando a lista contígua
    quebra. Nunca trava: indentação incomum (nem bate num balde existente
    nem é claramente mais profunda) cai no balde mais próximo, em vez de
    perder o item ou lançar exceção."""
    for i, bucket_x0 in enumerate(buckets):
        if abs(x0 - bucket_x0) <= CIRCLE_BULLET_INDENT_TOLERANCE_PT:
            return i + 1
    is_deeper = not buckets or x0 > buckets[-1] + CIRCLE_BULLET_INDENT_TOLERANCE_PT
    if is_deeper and len(buckets) < CIRCLE_BULLET_MAX_DEPTH:
        buckets.append(x0)
        return len(buckets)
    if buckets:
        closest_idx = min(range(len(buckets)), key=lambda i: abs(x0 - buckets[i]))
        return closest_idx + 1
    buckets.append(x0)
    return 1


def _is_header_footer_block(block: dict, page_height: float) -> bool:
    """Rule 1 — numeração de impressão (nome do capítulo no topo, número da
    página na base). Bloco de 1 linha, Bold, size~10, cor de marca (navy OU
    magenta — confirmado que varia por PDF: o 2º PDF de referência usa navy
    aqui, o 1º usa magenta), dentro da faixa de ~60pt do topo OU da base da
    página."""
    lines = block.get("lines", [])
    if len(lines) != 1:
        return False
    span = _first_real_span(block)
    if span is None:
        return False
    if not _is_bold_span(span):
        return False
    if _color_hex(span.get("color")) not in HEADING_COLORS:
        return False
    size = span.get("size", 0)
    if not (9.0 <= size <= 11.0):
        return False
    y0, y1 = block["bbox"][1], block["bbox"][3]
    near_top = y0 < HEADER_FOOTER_BAND_PT
    near_bottom = y1 > page_height - HEADER_FOOTER_BAND_PT
    return near_top or near_bottom


def _is_fully_styled(block: dict, colors: str | set[str], bold_only: bool = True) -> bool:
    """Todo texto real do bloco é Bold (se bold_only) e tem cor dentro de
    `colors` (uma cor única ou um conjunto) — usado pra prova-id / Gabarito /
    Comentário, que são sempre blocos de uma linha inteiramente na cor de
    destaque. Aceita um CONJUNTO de cores porque, confirmado no 2º PDF de
    referência, "Gabarito:" pode sair navy enquanto "Comentários:" e o
    identificador de prova do MESMO documento saem magenta — a cor de
    exibição final continua fixa (ver rule 6 no módulo docstring), só a
    detecção precisa aceitar qualquer cor de marca."""
    if isinstance(colors, str):
        colors = {colors}
    any_text = False
    for line in block.get("lines", []):
        for span in line.get("spans", []):
            if not span.get("text", "").strip():
                continue
            any_text = True
            if bold_only and not _is_bold_span(span):
                return False
            if _color_hex(span.get("color")) not in colors:
                return False
    return any_text


def _heading_candidate_span(block: dict) -> dict | None:
    """Sinal primário comum a heading numerado (rule 2) e subtítulo sem
    número: Bold + tamanho de heading. Cor é deixada de fora aqui de
    propósito — cada chamador decide se e como usar cor (rule 2 não
    exige; _is_subtitulo_candidate exige, como único sinal disponível pra
    não confundir com um parágrafo qualquer em negrito)."""
    span = _first_real_span(block)
    if span is None:
        return None
    if not _is_bold_span(span):
        return None
    size = span.get("size", 0)
    if not (HEADING_SIZE_MIN <= size <= HEADING_SIZE_MAX):
        return None
    return span


def _numbered_heading_level(text: str) -> int | None:
    """Nível do heading numerado (rule 2) a partir do PADRÃO DE TEXTO do
    prefixo — "1" -> 1, "1.1"/"1.2" -> 2, "1.2.1" -> 3 — independente de
    cor (ver módulo docstring: cor vem invertida em pelo menos um PDF de
    referência real)."""
    m = NUMBERED_HEADING_LEVEL_RE.match(text.strip())
    if not m:
        return None
    return m.group(1).count(".") + 1


def _is_numbered_heading(block: dict) -> tuple[bool, str, int]:
    """Rule 2 — título de capítulo/subcapítulo. Bold, size de heading, E
    texto batendo com o padrão numérico — cor NÃO é requisito (só usada
    depois, pra estilização, via CadernoV2Structure.heading_color)."""
    if _heading_candidate_span(block) is None:
        return False, "", 0
    text = _block_text(block)
    level = _numbered_heading_level(text)
    if level is None:
        return False, "", 0
    return True, text, level


def _is_subtitulo_candidate(block: dict) -> bool:
    """Subtítulo sem número (ex.: "Vigilância epidemiológica", "Referências",
    frase de fechamento) — Bold + tamanho de heading (rule 2, mesmo sinal
    primário) SEM prefixo numérico. Diferente do heading numerado, aqui não
    há padrão de texto reconhecível, então a cor de marca (navy OU magenta)
    é o único sinal disponível pra não confundir com um parágrafo comum em
    negrito — mantida como requisito só neste caso."""
    span = _heading_candidate_span(block)
    if span is None:
        return False
    return _color_hex(span.get("color")) in HEADING_COLORS


def _is_como_cai_na_prova(block: dict) -> tuple[bool, str]:
    """Rule 3 — "Como cai na prova", com ou sem "!". Bold + size >= 12 +
    padrão de texto — cor NÃO é requisito (confirmado no 2º PDF de
    referência: sai navy, não magenta). Retorna (bate, cor real detectada)
    pra estilização via CadernoV2Structure.como_cai_na_prova_color."""
    span = _first_real_span(block)
    if span is None:
        return False, ""
    if not _is_bold_span(span):
        return False, ""
    if span.get("size", 0) < 12.0:
        return False, ""
    text = _block_text(block)
    if not COMO_CAI_NA_PROVA_RE.match(_strip_accents_lower(text).strip()):
        return False, ""
    return True, _color_hex(span.get("color"))


# ─── Rule 13 — caixa rosa de "Como cai na prova!" ────────────────────────────

# rgb(0.99, 0.95, 0.97) ≈ #fcf2f7, confirmado via page.get_drawings() no PDF
# de referência — cor de fundo (fill) das caixas do enunciado/comentários.
PROVA_CAIXA_FILL_RGB = (0.99, 0.95, 0.97)
PROVA_CAIXA_FILL_TOLERANCE = 0.03

# Tolerância (pt) pra considerar o centro vertical de um bloco "dentro" de
# uma caixa — folga pequena pra bbox de texto que raspa a borda da caixa.
PROVA_CAIXA_CENTER_TOLERANCE_PT = 2.0

# Intervalos verticais consecutivos (mesma cor de fill) mais próximos que
# isso são tratados como a MESMA caixa visual (o PDF de referência desenha
# uma caixa de cantos arredondados como vários retângulos sobrepostos).
PROVA_CAIXA_MERGE_GAP_PT = 1.0


def _is_prova_caixa_fill(fill) -> bool:
    if not fill or len(fill) < 3:
        return False
    return all(
        abs(fill[i] - PROVA_CAIXA_FILL_RGB[i]) < PROVA_CAIXA_FILL_TOLERANCE
        for i in range(3)
    )


def _merged_prova_caixa_regions(page: "fitz.Page") -> list[tuple[float, float]]:
    """Retângulos rosa-claros da página, mesclados em intervalos verticais
    (uma entrada por caixa visual). A checagem é feita por página — como o
    PDF redesenha a mesma caixa lógica em cada página que ela ocupa, isso
    já resolve sozinho o caso de caixa que continua na página seguinte,
    sem precisar de nenhuma lógica de continuação dedicada (rule 13)."""
    intervals = []
    for d in page.get_drawings():
        if _is_prova_caixa_fill(d.get("fill")) and d.get("rect") is not None:
            r = d["rect"]
            intervals.append((r.y0, r.y1))
    intervals.sort()
    merged: list[list[float]] = []
    for y0, y1 in intervals:
        if merged and y0 <= merged[-1][1] + PROVA_CAIXA_MERGE_GAP_PT:
            merged[-1][1] = max(merged[-1][1], y1)
        else:
            merged.append([y0, y1])
    return [(y0, y1) for y0, y1 in merged]


def _block_in_prova_caixa(block: dict, regions: list[tuple[float, float]]) -> bool:
    if not regions:
        return False
    y0, y1 = block["bbox"][1], block["bbox"][3]
    center = (y0 + y1) / 2
    return any(ry0 - PROVA_CAIXA_CENTER_TOLERANCE_PT <= center <= ry1 + PROVA_CAIXA_CENTER_TOLERANCE_PT for ry0, ry1 in regions)


# ─── Rule 14 — caixa de "conceito matador" via tag oculta "# Importante" ─────

# Cor de stroke (borda) das caixas de conceito matador — mesmas duas cores de
# marca usadas em todo o resto do template (navy no PDF de referência
# original, confirmado via page.get_drawings() no MODELO_BASE_PARA_
# OUTOMATIZADOR.pdf). fill=None (só borda, sem preenchimento) é o que
# diferencia essas caixas das caixas rosa-preenchidas da rule 13.
MARKER_BOX_STROKE_COLORS = [
    (0.0941, 0.1294, 0.2627),  # navy #182143
    (0.8078, 0.0, 0.3451),     # magenta #ce0058
]
MARKER_BOX_COLOR_TOLERANCE = 0.03
MARKER_BOX_MAX_STROKE_WIDTH = 2.0

# Intervalos verticais consecutivos (mesma cor de stroke) mais próximos que
# isso são tratados como a MESMA caixa visual (cantos arredondados podem
# desenhar a borda em vários segmentos sobrepostos — mesmo raciocínio da
# rule 13/PROVA_CAIXA_MERGE_GAP_PT).
MARKER_BOX_MERGE_GAP_PT = 1.0

MARKER_BOX_CENTER_TOLERANCE_PT = 2.0


def _is_marker_box_stroke(color, fill, width) -> bool:
    if fill is not None:
        return False
    if not color or len(color) < 3:
        return False
    if width is not None and width > MARKER_BOX_MAX_STROKE_WIDTH:
        return False
    return any(
        all(abs(color[i] - c[i]) < MARKER_BOX_COLOR_TOLERANCE for i in range(3))
        for c in MARKER_BOX_STROKE_COLORS
    )


def _merged_marker_box_regions(page: "fitz.Page") -> list[tuple[float, float]]:
    """Retângulos de borda fina (cor de marca, fill=None) da página,
    mesclados em intervalos verticais — mesmo mecanismo de
    _merged_prova_caixa_regions, mas pra stroke em vez de fill. Usado só
    como sinal OPCIONAL de escopo pra rule 14: se nenhum retângulo bater
    (caso observado no PDF de referência, onde a tag aparece sem caixa
    desenhada ao redor), o chamador cai pro fallback de escopo mínimo
    (só o bloco seguinte) — nunca trava por falta do padrão."""
    intervals = []
    for d in page.get_drawings():
        if d.get("type") != "s":
            continue
        if _is_marker_box_stroke(d.get("color"), d.get("fill"), d.get("width")) and d.get("rect") is not None:
            r = d["rect"]
            intervals.append((r.y0, r.y1))
    intervals.sort()
    merged: list[list[float]] = []
    for y0, y1 in intervals:
        if merged and y0 <= merged[-1][1] + MARKER_BOX_MERGE_GAP_PT:
            merged[-1][1] = max(merged[-1][1], y1)
        else:
            merged.append([y0, y1])
    return [(y0, y1) for y0, y1 in merged]


def _region_containing_block(block: dict, regions: list[tuple[float, float]]) -> tuple[float, float] | None:
    y0, y1 = block["bbox"][1], block["bbox"][3]
    center = (y0 + y1) / 2
    for ry0, ry1 in regions:
        if ry0 - MARKER_BOX_CENTER_TOLERANCE_PT <= center <= ry1 + MARKER_BOX_CENTER_TOLERANCE_PT:
            return (ry0, ry1)
    return None


# ─── Rule 20 (nova) — caixa de "conceito matador" via assinatura geométrica
# direta (retângulo de borda navy + ícone check desenhado dentro dele) ───────
#
# Proposta avaliada e confirmada viável (2026-08-31, book real "01_
# ATENDIMENTO_INICIAL_AO_POLITRAUMATIZADO"): váRIAS caixas de destaque
# legítimas (ex. "jaw-thrust" sob 2.2.2.1, "O objetivo é manter a
# saturação" sob 2.2.3 B) NÃO vêm logo após um heading numerado (rule 15)
# nem logo após um bullet lead-in (rule 19) — são só o 2º/3º parágrafo de
# uma subseção, sem nenhum sinal textual que as diferencie. Mas TODAS as
# caixas de destaque confirmadas via ícone nos PDFs de referência
# compartilham a MESMA assinatura visual exata em page.get_drawings():
# um retângulo de borda fina cor navy (mesmo mecanismo de
# _is_marker_box_stroke) contendo, desenhados dentro dele, um círculo
# preenchido cinza-claro (~0.84,0.84,0.84 — fundo do ícone) e uma forma
# preenchida magenta (~0.81-0.94, 0.0, 0.35 — o check) — ambas pequenas
# (≤ ICON_MAX_SIZE_PT de lado, nunca o retângulo da caixa em si). Essa
# assinatura é o ícone ICONE_ConceitoMatador embutido no PDF de origem, e
# só existe nos parágrafos que REALMENTE são conceito matador.
#
# IMPORTANTE — mantido como heurística ADICIONAL, não substituindo as
# regras 5/14/15/19: confirmado via inspeção do 00_MODELO_CONCEITOS_
# MATADORES_2026.pdf (o PDF de referência mais antigo) que ele tem ZERO
# retângulos de borda navy em toda a extensão — esse PDF usa só a regra 5
# (negrito+":"/"conceito matador" em negrito), sem nenhum ícone desenhado.
# Substituir as 4 heurísticas por só esta quebraria a detecção nesse PDF.
# A regra 20 roda ANTES das regras 15/19 no loop principal (prioridade
# mais alta — se a geometria bate, não precisa nem checar heading/bullet
# antes), mas rules 5/14/15/19 continuam ativas como fallback pros PDFs
# sem essa assinatura.

ICON_CIRCLE_FILL_RGB = (0.84, 0.84, 0.84)
ICON_CHECK_FILL_RGB_RANGE = (0.7, 1.0)  # R do check varia 0.81–0.94 entre PDFs
ICON_FILL_COLOR_TOLERANCE = 0.08
ICON_MAX_SIZE_PT = 40.0  # ícone é pequeno (~25-35pt de lado nos PDFs de referência)

# Tolerância (pt) pra considerar que o ícone (retângulo pequeno) está
# "dentro" do retângulo maior da caixa — pequena folga pro ícone raspar
# a borda interna por causa do padding do desenho original.
ICON_IN_BOX_TOLERANCE_PT = 5.0

# Caixa precisa ter alguma extensão real (não uma linha decorativa
# degenerada, altura/largura ~0) pra contar como candidata — mesmo
# raciocínio de FRACTION_BAR_MAX_HEIGHT_PT (uma barra de fração É uma
# linha ~0; uma caixa NUNCA é).
NAVY_BOX_MIN_SIZE_PT = 10.0


def _is_icon_circle_fill(fill) -> bool:
    if not fill or len(fill) < 3:
        return False
    return all(abs(fill[i] - ICON_CIRCLE_FILL_RGB[i]) < ICON_FILL_COLOR_TOLERANCE for i in range(3))


def _is_icon_check_fill(fill) -> bool:
    if not fill or len(fill) < 3:
        return False
    r, g, b = fill[0], fill[1], fill[2]
    lo, hi = ICON_CHECK_FILL_RGB_RANGE
    return lo <= r <= hi and g < 0.15 and 0.2 < b < 0.5


def _navy_stroke_box_rects(page: "fitz.Page") -> list["fitz.Rect"]:
    """Retângulos de borda fina cor NAVY (não magenta — magenta de borda
    é usado por "Como cai na prova"/rule 19, não por conceito matador via
    ícone nos PDFs de referência), fill=None, com extensão real (não
    degenerado) — candidatos a caixa de destaque pra rule 20. Cada
    retângulo mantido individualmente (não mesclado por intervalo Y como
    _merged_marker_box_regions) porque a checagem de ícone precisa do
    retângulo x/y completo, não só o intervalo vertical."""
    rects = []
    for d in page.get_drawings():
        if d.get("type") != "s" or d.get("fill") is not None:
            continue
        color = d.get("color")
        width = d.get("width")
        rect = d.get("rect")
        if rect is None or not color or len(color) < 3:
            continue
        if width is not None and width > MARKER_BOX_MAX_STROKE_WIDTH:
            continue
        navy = MARKER_BOX_STROKE_COLORS[0]
        if not all(abs(color[i] - navy[i]) < MARKER_BOX_COLOR_TOLERANCE for i in range(3)):
            continue
        if (rect.x1 - rect.x0) < NAVY_BOX_MIN_SIZE_PT or (rect.y1 - rect.y0) < NAVY_BOX_MIN_SIZE_PT:
            continue
        rects.append(rect)
    return rects


def _box_rect_contains_icon(page: "fitz.Page", box_rect: "fitz.Rect") -> bool:
    has_circle = False
    has_check = False
    for d in page.get_drawings():
        if d.get("type") != "f":
            continue
        fill = d.get("fill")
        rect = d.get("rect")
        if fill is None or rect is None:
            continue
        if (rect.x1 - rect.x0) > ICON_MAX_SIZE_PT or (rect.y1 - rect.y0) > ICON_MAX_SIZE_PT:
            continue
        if not (
            box_rect.x0 - ICON_IN_BOX_TOLERANCE_PT <= rect.x0
            and rect.x1 <= box_rect.x1 + ICON_IN_BOX_TOLERANCE_PT
            and box_rect.y0 - ICON_IN_BOX_TOLERANCE_PT <= rect.y0
            and rect.y1 <= box_rect.y1 + ICON_IN_BOX_TOLERANCE_PT
        ):
            continue
        if _is_icon_circle_fill(fill):
            has_circle = True
        elif _is_icon_check_fill(fill):
            has_check = True
        if has_circle and has_check:
            return True
    return False


def _conceito_matador_icon_box_rects(page: "fitz.Page") -> list["fitz.Rect"]:
    """Rule 20 — retângulos navy da página que de fato contêm o ícone de
    conceito matador desenhado dentro (não qualquer retângulo navy — ver
    módulo docstring: PDFs deste template têm retângulos navy pra outros
    fins também, ex. framing decorativo de tabela/fluxograma, que NUNCA
    têm o ícone)."""
    return [r for r in _navy_stroke_box_rects(page) if _box_rect_contains_icon(page, r)]


def _block_center_in_rect(block: dict, rect: "fitz.Rect") -> bool:
    x0, y0, x1, y1 = block["bbox"]
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return (
        rect.x0 - MARKER_BOX_CENTER_TOLERANCE_PT <= cx <= rect.x1 + MARKER_BOX_CENTER_TOLERANCE_PT
        and rect.y0 - MARKER_BOX_CENTER_TOLERANCE_PT <= cy <= rect.y1 + MARKER_BOX_CENTER_TOLERANCE_PT
    )


# ─── Rule 15 — frase-definição curta logo abaixo de um heading numerado ──────

def _merged_generic_box_regions(page: "fitz.Page") -> list[tuple[float, float]]:
    """Caixas desenhadas na página (preenchidas OU só borda), SEM restrição
    de cor — diferente de _merged_prova_caixa_regions (só fill rosa) e
    _merged_marker_box_regions (só stroke de cor de marca). Usada só pela
    rule 15, escopo estreito o bastante (só o bloco imediatamente seguinte
    a um heading numerado) pra não se preocupar com falsos positivos de
    elementos decorativos não relacionados na mesma página."""
    intervals = []
    for d in page.get_drawings():
        rect = d.get("rect")
        if rect is None:
            continue
        if d.get("fill") is None and d.get("color") is None:
            continue
        intervals.append((rect.y0, rect.y1))
    intervals.sort()
    merged: list[list[float]] = []
    for y0, y1 in intervals:
        if merged and y0 <= merged[-1][1] + PROVA_CAIXA_MERGE_GAP_PT:
            merged[-1][1] = max(merged[-1][1], y1)
        else:
            merged.append([y0, y1])
    return [(y0, y1) for y0, y1 in merged]


def _contains_importante_tag(block: dict) -> bool:
    """Rule 14 — detecta a tag oculta de automação em qualquer lugar do
    texto do bloco (normalmente o bloco inteiro é só a tag, mas o regex
    busca a substring pra não depender disso)."""
    return bool(IMPORTANTE_HIDDEN_TAG_RE.search(_block_text(block)))


def _destaque_label_len(block: dict) -> int | None:
    """Soma os runs Bold iniciais do bloco até o primeiro ':' — usado
    pela heurística da rule 5. Retorna None se não houver ':' nos runs
    bold iniciais (não é padrão 'termo: definição'). Usa _block_runs (não
    os spans crus) pra já vir com a hifenização de quebra de linha
    resolvida — um rótulo que quebra no meio ("Notificação ao SI-" /
    "NAN...") não deve ficar com hífen solto nem span cortado."""
    running = ""
    for r in _block_runs(block):
        text = r["text"]
        if not text.strip():
            continue
        if not r["bold"]:
            return len(running) if ":" in running else None
        running += text
        if ":" in text:
            return len(running.split(":", 1)[0])
    return None


_CONCEITO_MATADOR_RE = re.compile(r"conceito\s+matador", re.IGNORECASE)


def _contains_bold_conceito_matador(block: dict) -> bool:
    """Rule 5 (extensão) — parágrafo introdutório do ícone de conceito
    matador: nem sempre segue o padrão "Termo:" no início do parágrafo
    (ex.: "Sempre que vir este símbolo... você está diante de um
    *conceito matador*.", com o negrito no MEIO da frase). Detecta
    qualquer trecho em negrito (contíguo, tolerando o espaço entre linhas
    — não hifenização, que já vem resolvida por _block_runs) contendo
    "conceito matador", em qualquer posição do parágrafo."""
    bold_run_text = ""
    for r in _block_runs(block):
        text = r["text"]
        if not text.strip():
            # espaço entre linhas — não quebra uma sequência em negrito
            bold_run_text += text
            continue
        if r["bold"]:
            bold_run_text += text
        else:
            if _CONCEITO_MATADOR_RE.search(bold_run_text):
                return True
            bold_run_text = ""
    return bool(_CONCEITO_MATADOR_RE.search(bold_run_text))


def _is_destaque(block: dict) -> bool:
    """Rule 5 — caixa de destaque. Primeiro span Bold, cor fora do
    conjunto de cores de heading (navy/magenta — na prática sempre
    #333333, com uma exceção observada de #464e69 por troca de fonte no
    PDF de origem, tolerada de propósito), texto-rótulo curto. TAMBÉM
    entra como destaque qualquer parágrafo com "conceito matador" em
    negrito em qualquer posição (não só o padrão "Termo:" no início)."""
    if _contains_bold_conceito_matador(block):
        return True
    span = _first_real_span(block)
    if span is None:
        return False
    if not _is_bold_span(span):
        return False
    color = _color_hex(span.get("color"))
    if color in HEADING_COLORS:
        return False
    label_len = _destaque_label_len(block)
    if label_len is None:
        return False
    return label_len < DESTAQUE_LABEL_MAX_CHARS


# ─── Rule 19 (nova) — caixa de "conceito matador" associada a um lead-in em
# bullet DENTRO do capítulo (ex. "RV positiva:"/"RV negativa:" no item "9.
# Razão de verossimilhança"), diferente da rule 15 (associada ao heading
# numerado do capítulo, não a um bullet interno). Confirmado por inspeção
# geométrica direta do PDF de teste "Medidas de Diagnóstico": o retângulo
# de borda fina (stroke navy/magenta, fill=None — mesmo mecanismo da rule
# 14/_merged_marker_box_regions) começa DEPOIS do bullet "RV positiva:"
# (fora da caixa) e envolve o parágrafo seguinte + as frações internas
# (rule 17) até o parágrafo "Em que: ..." (fora da caixa, junto do próximo
# bullet aninhado "Ideal que seja..."). Diferente da rule 14/15 (um único
# bloco vira destaque), aqui a caixa tipicamente envolve VÁRIOS blocos
# (parágrafo + 2 frações) que precisam ser mesclados num ÚNICO bloco
# "destaque" (um ícone só, uma borda só) — não um "destaque" por bloco.

# Mesmo teto de rule 5 (rótulo curto tipo "Termo:") — reaproveitado por não
# haver motivo pra um valor diferente pro lead-in de bullet.
BULLET_LEAD_IN_MAX_CHARS = DESTAQUE_LABEL_MAX_CHARS


def _bullet_lead_in_text(block: dict) -> str | None:
    """Texto do bullet (marcador da 1ª linha já removido) se ele for só um
    "lead-in" curto terminado em ':' (ex. "RV positiva:") — candidato a
    abrir uma caixa própria associada a este bullet (rule 19). None se não
    bater o padrão (bullet de conteúdo normal, sem lead-in)."""
    text = _block_text(block, skip_first_line=True).strip()
    if not text.endswith(":") or len(text) > BULLET_LEAD_IN_MAX_CHARS:
        return None
    return text


def _block_center_in_region(block: dict, region: tuple[float, float]) -> bool:
    y0, y1 = block["bbox"][1], block["bbox"][3]
    center = (y0 + y1) / 2
    ry0, ry1 = region
    return ry0 - MARKER_BOX_CENTER_TOLERANCE_PT <= center <= ry1 + MARKER_BOX_CENTER_TOLERANCE_PT


def _resolve_bullet_box_scope(
    pending: tuple | None, block: dict, marker_box_regions: list[tuple[float, float]]
) -> tuple[tuple | None, tuple[float, float] | None]:
    """Decide se `block` entra no escopo de caixa da rule 19 — não decide o
    que fazer com o conteúdo (o chamador sabe se `block` é um parágrafo
    comum ou um par de fração, que precisam de HTML diferente pra
    mesclar). `pending` é o estado anterior: ("pending",) logo após emitir
    um bullet lead-in (ainda não se sabe se existe caixa desenhada — só o
    PRÓXIMO bloco decide, mesma semântica "consumida de qualquer forma" da
    rule 15), ou ("active", region) já confirmado, persistindo enquanto os
    blocos seguintes caírem na mesma região. Retorna (novo_pending,
    region_ou_None) — region só vem não-None quando `block` de fato entra
    no escopo (recém-confirmado ou continuando)."""
    if pending is None:
        return None, None
    if pending[0] == "pending":
        region = _region_containing_block(block, marker_box_regions)
        if region is None:
            return None, None
        return ("active", region), region
    region = pending[1]
    if _block_center_in_region(block, region):
        return pending, region
    return None, None


def _fraction_merge_html(numerator_block: dict, denominator_block: dict) -> str:
    """Mesmo HTML de fração renderizado pelo epub_generator pra um bloco
    "fracao" isolado (rule 17) — usado aqui pra embutir uma fração DENTRO
    do conteúdo mesclado de uma caixa da rule 19, quando a fração cai no
    escopo da caixa em vez de ser um bloco "fracao" independente."""
    return (
        '<div class="fracao">'
        f'<span class="numerador">{_block_html(numerator_block)}</span>'
        f'<span class="denominador">{_block_html(denominator_block)}</span>'
        '</div>'
    )


def _bullet_box_scope_excludes(block: dict) -> bool:
    """Tipos que a rule 19 nunca deve engolir mesmo caindo geometricamente
    dentro da região (mesma cautela da rule 15): heading/subtítulo/"como
    cai na prova"/bloco totalmente estilizado (gabarito/comentário/id de
    prova) nunca fazem parte de uma caixa de destaque no padrão editorial
    observado — encontrar um desses encerra o escopo em vez de mesclar."""
    return (
        _is_numbered_heading(block)[0]
        or _is_subtitulo_candidate(block)
        or _is_como_cai_na_prova(block)[0]
        or _is_fully_styled(block, HEADING_COLORS)
    )


# Legenda de tabela/figura ("Quadro N", "Figura N", "Tabela N") — nunca deve
# ser hijacked pela tag "#IMPORTANTE" (Ajuste 6 regressão fix), mesmo sendo
# o bloco imediatamente seguinte a ela por coincidência de layout.
_CAPTION_RE = re.compile(r"^(quadro|figura|tabela)\s*\d", re.IGNORECASE)

# Janela vertical (pt) pra confirmar que uma legenda "Quadro N"/"Figura N"/
# "Tabela N" é de fato seguida por uma tabela/imagem de verdade — não só o
# padrão de texto (Ajuste "Bug #IMPORTANTE larga demais", refino
# 2026-08-31: exigir os dois sinais junto, texto E o elemento seguinte,
# evita excluir por engano um parágrafo comum que só por coincidência
# começa com essas palavras).
CAPTION_LOOKAHEAD_GAP_PT = 80.0


def _is_table_or_figure_caption(block: dict) -> bool:
    return bool(_CAPTION_RE.match(_block_text(block).strip()))


def _caption_precedes_table_or_image(
    block: dict, page_tables: list[dict], page_images: list[dict]
) -> bool:
    """Legenda "Quadro N"/"Figura N"/"Tabela N" (padrão de texto) SEGUIDA
    de perto por uma tabela ou imagem de verdade (rule 16/18, já
    detectadas na página) — os dois PDFs de teste reais confirmam que a
    legenda sempre vem ANTES do elemento que descreve, dentro de uma
    janela vertical curta (CAPTION_LOOKAHEAD_GAP_PT)."""
    if not _is_table_or_figure_caption(block):
        return False
    y1 = block["bbox"][3]
    for tinfo in page_tables:
        if 0 <= tinfo["bbox"][1] - y1 <= CAPTION_LOOKAHEAD_GAP_PT:
            return True
    for img in page_images:
        if 0 <= img["y0"] - y1 <= CAPTION_LOOKAHEAD_GAP_PT:
            return True
    return False


def _importante_scope_excludes(
    block: dict, page_tables: list[dict], page_images: list[dict]
) -> bool:
    """Ajuste 6 — regressão confirmada no book real "01_ATENDIMENTO_
    INICIAL_AO_POLITRAUMATIZADO": sem esse guard, o bloco imediatamente
    seguinte à tag "#IMPORTANTE" virava "importante" mesmo quando já
    batia como heading numerado (perdendo hierarquia/TOC), legenda de
    tabela/figura, ou qualquer uma das heurísticas de caixa "conceito
    matador" (rule 5 — bold+":"/"conceito matador" em negrito). Nenhum
    desses tem relação com a tag por coincidir geometricamente logo
    depois dela — a tag NUNCA tem prioridade sobre eles."""
    return (
        _is_numbered_heading(block)[0]
        or _caption_precedes_table_or_image(block, page_tables, page_images)
        or _is_subtitulo_candidate(block)
        or _is_como_cai_na_prova(block)[0]
        or _is_fully_styled(block, HEADING_COLORS)
        or _is_destaque(block)
    )


# ─── Página especial: INCIDÊNCIA ─────────────────────────────────────────────

def _page_has_span_text(page_dict: dict, target: str, min_size: float = 28.0) -> bool:
    for block in page_dict["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                if span.get("size", 0) < min_size:
                    continue
                if _strip_accents_lower(span.get("text", "").strip()) == target:
                    return True
    return False


def _extract_incidencia(page_dict: dict) -> IncidenciaData:
    """Rule 9 — pares (número grande Bold branco) + (rótulo Regular
    branco/quase-branco), pareados por proximidade vertical de bbox.
    Texto Regular à esquerda (x0 baixo), antes do primeiro número, é o
    parágrafo introdutório da página (não faz parte do rule 9 original,
    mas melhora a fidelidade visual sem custo de robustez)."""
    numbers = []
    labels = []
    intro_lines = []
    for block in page_dict["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text = span.get("text", "").strip()
                if not text:
                    continue
                size = span.get("size", 0)
                color = _color_hex(span.get("color"))
                x0, y0, _, y1 = line["bbox"]
                if _is_bold_span(span) and size >= 40 and color == "#ffffff":
                    numbers.append({"text": text, "y0": y0, "y1": y1})
                elif size < 20 and color in ("#ffffff", "#eeeeee") and not _is_bold_span(span) and size >= 10:
                    if x0 < 300:
                        intro_lines.append({"text": text, "y0": y0})
                    else:
                        labels.append({"text": text, "y0": y0, "y1": y1})

    if not numbers:
        return IncidenciaData(intro="", items=[])

    numbers.sort(key=lambda n: n["y0"])
    items = []
    for num in numbers:
        # Rótulos cuja faixa vertical (y0..y1) sobrepõe a do número.
        matched = [l for l in labels if l["y0"] < num["y1"] and l["y1"] > num["y0"]]
        matched.sort(key=lambda l: l["y0"])
        label_text = " ".join(m["text"].strip() for m in matched).strip()
        items.append(IncidenciaItem(number=num["text"], label=label_text))

    intro_lines.sort(key=lambda l: l["y0"])
    intro = " ".join(l["text"] for l in intro_lines).strip()
    return IncidenciaData(intro=intro, items=items)


# ─── Rule 16 — tabelas ("Quadro N") via page.find_tables() ──────────────────

# Folga (pt) na checagem de contenção do centro de um bloco de célula dentro
# da bbox da tabela detectada — a bbox do find_tables() é a grade desenhada
# em si; o texto de cada célula pode raspar a borda por causa do padding.
TABLE_CONTAINMENT_TOLERANCE_PT = 2.0


def _extract_page_tables(page: "fitz.Page") -> list[dict]:
    """Tabelas da página via page.find_tables() (PyMuPDF) — grade de linhas
    retas desenhadas. Cada entrada retornada tem "bbox" (da grade), "header"
    (1ª linha) e "rows" (linhas de corpo), já como texto puro (strip'ado,
    None virando ""). Nunca trava a conversão: PDF sem tabela retorna lista
    vazia; find_tables() em si é best-effort do PyMuPDF."""
    infos: list[dict] = []
    try:
        finder = page.find_tables()
    except Exception:
        return infos
    for tab in finder.tables:
        if tab.row_count < 1 or tab.col_count < 1:
            continue
        raw_rows = tab.extract()
        if not raw_rows:
            continue
        if tab.header.external:
            header = [(c or "").strip() for c in tab.header.names]
            body_rows = raw_rows
        else:
            header = [(c or "").strip() for c in raw_rows[0]]
            body_rows = raw_rows[1:]
        body_rows = [[(c or "").strip() for c in row] for row in body_rows]
        infos.append({"bbox": tuple(tab.bbox), "header": header, "rows": body_rows})
    return infos


def _table_index_for_block(block: dict, page_tables: list[dict]) -> int | None:
    """Índice da tabela (em page_tables) cuja bbox contém o centro do
    bloco, ou None se o bloco não pertence a nenhuma tabela detectada."""
    x0, y0, x1, y1 = block["bbox"]
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    for i, info in enumerate(page_tables):
        tx0, ty0, tx1, ty1 = info["bbox"]
        if (tx0 - TABLE_CONTAINMENT_TOLERANCE_PT) <= cx <= (tx1 + TABLE_CONTAINMENT_TOLERANCE_PT) and \
           (ty0 - TABLE_CONTAINMENT_TOLERANCE_PT) <= cy <= (ty1 + TABLE_CONTAINMENT_TOLERANCE_PT):
            return i
    return None


# ─── Rule 17 — fração/equação (barra desenhada entre dois blocos curtos) ────

# Linha reta e curta desenhada — a barra da fração. get_drawings() retorna
# um path type="s" com rect de altura ~0 (confirmado empiricamente: uma
# linha desenhada via page.draw_line vira {'type': 's', 'rect': Rect(x0,
# y,x1,y), ...}, ou seja y0==y1). Tolerância pequena pra arredondamento.
FRACTION_BAR_MAX_HEIGHT_PT = 1.5
FRACTION_BAR_MIN_WIDTH_PT = 4.0

# Distância vertical máxima (pt) entre a barra e o numerador/denominador —
# frações são compactas; um gap grande indica que não são o mesmo elemento.
FRACTION_MAX_GAP_PT = 14.0

# Sobreposição horizontal mínima (pt, com folga negativa) entre o bloco
# candidato e a barra, pra não casar um bloco de outra coluna/parágrafo
# que só por acaso está na altura certa.
FRACTION_HORIZONTAL_SLACK_PT = 2.0

# Tamanho máximo (chars) do numerador/denominador — frações reais são
# curtas (uma palavra, sigla ou pequena expressão); acima disso, quase
# certo que a "linha" achada é uma decoração não relacionada (ex. um
# separador entre seções) e os blocos ao redor são parágrafos normais.
FRACTION_MAX_OPERAND_CHARS = 40

# Padrão de texto de um operando de fração REAL (Bug fix 2026-08-31):
# confirmado no PDF de teste "Medidas de Diagnóstico" que uma barra
# desenhada sozinha (rule 17 original, só geometria) não é suficiente —
# duas linhas soltas e não relacionadas ("Razão e verossimilhança 3,2%" /
# "Teste em série e em paralelo 0,8%", numa página de estatísticas) foram
# tratadas como fração por estarem empilhadas perto de uma linha reta
# decorativa qualquer. Operandos REAIS observados no documento (VP, VN,
# FP, FN, A, B, C, D, e somas/combinações como "VP+VN", "A+B+C+D") são
# sempre: só letras maiúsculas/dígitos, "+"/"-" como operador, sem espaço
# (com uma única exceção observada, "VP+ FP" — espaço tolerado ao redor
# do operador), sem pontuação de frase e sem "%". Texto com estrutura de
# frase (palavras minúsculas, "%", vírgula/ponto) NUNCA bate aqui, mesmo
# que geometricamente pareça empilhado sobre uma linha reta — precisa
# bater ISSO, além da geometria (rule 17 original), pra virar fração.
_FRACTION_OPERAND_RE = re.compile(r"^[A-Z0-9](?:[A-Z0-9+\- ]*[A-Z0-9])?$")


def _looks_like_fraction_operand(block: dict) -> bool:
    text = _block_text(block).strip()
    if not text:
        return False
    return bool(_FRACTION_OPERAND_RE.match(text))


def _fraction_bar_rects(page: "fitz.Page") -> list["fitz.Rect"]:
    bars = []
    for d in page.get_drawings():
        if d.get("type") not in ("s", "fs"):
            continue
        rect = d.get("rect")
        if rect is None:
            continue
        height = rect.y1 - rect.y0
        width = rect.x1 - rect.x0
        if height <= FRACTION_BAR_MAX_HEIGHT_PT and width >= FRACTION_BAR_MIN_WIDTH_PT:
            bars.append(rect)
    return bars


def _block_overlaps_bar_x(block: dict, bar) -> bool:
    x0, _, x1, _ = block["bbox"]
    return not (x1 < bar.x0 - FRACTION_HORIZONTAL_SLACK_PT or x0 > bar.x1 + FRACTION_HORIZONTAL_SLACK_PT)


def _closest_block_above_bar(bar, content_blocks: list[dict], used_ids: set) -> dict | None:
    best = None
    for b in content_blocks:
        if id(b) in used_ids or not b.get("lines"):
            continue
        y1 = b["bbox"][3]
        if y1 > bar.y0 + 1.0 or (bar.y0 - y1) > FRACTION_MAX_GAP_PT:
            continue
        if not _block_overlaps_bar_x(b, bar):
            continue
        if best is None or y1 > best["bbox"][3]:
            best = b
    return best


def _closest_block_below_bar(bar, content_blocks: list[dict], used_ids: set) -> dict | None:
    best = None
    for b in content_blocks:
        if id(b) in used_ids or not b.get("lines"):
            continue
        y0 = b["bbox"][1]
        if y0 < bar.y1 - 1.0 or (y0 - bar.y1) > FRACTION_MAX_GAP_PT:
            continue
        if not _block_overlaps_bar_x(b, bar):
            continue
        if best is None or y0 < best["bbox"][1]:
            best = b
    return best


def _extract_page_fractions(page: "fitz.Page", content_blocks: list[dict], table_regions: list[tuple]) -> list[dict]:
    """Pares (numerador, denominador) da página — ver rule 17. `table_regions`
    (bboxes das tabelas já detectadas, rule 16) filtra fora as linhas de
    grade de tabela, que também são retas/curtas e senão seriam confundidas
    com barra de fração."""
    groups: list[dict] = []
    used_ids: set = set()
    bars = _fraction_bar_rects(page)
    bars.sort(key=lambda r: r.y0)
    for bar in bars:
        bar_cy = (bar.y0 + bar.y1) / 2
        bar_cx = (bar.x0 + bar.x1) / 2
        if any(tx0 <= bar_cx <= tx1 and ty0 <= bar_cy <= ty1 for tx0, ty0, tx1, ty1 in table_regions):
            continue
        num = _closest_block_above_bar(bar, content_blocks, used_ids)
        den = _closest_block_below_bar(bar, content_blocks, used_ids)
        if num is None or den is None:
            continue
        if len(_block_text(num)) > FRACTION_MAX_OPERAND_CHARS or len(_block_text(den)) > FRACTION_MAX_OPERAND_CHARS:
            continue
        if not _looks_like_fraction_operand(num) or not _looks_like_fraction_operand(den):
            continue
        used_ids.add(id(num))
        used_ids.add(id(den))
        groups.append({"numerator_block": num, "denominator_block": den})
    return groups


# ─── Rule 18 — imagem genérica do corpo (ex. gráfico/figura) ────────────────

# Área mínima (pt²) pra uma imagem raster da página contar como "figura do
# corpo" — filtra ícones/decorações pequenas incidentalmente embutidas como
# raster (os ícones fixos do template, ICONE_ConceitoMatador/ComoCaiNaProva,
# NUNCA vêm do PDF de qualquer forma — são sempre assets próprios do app;
# este filtro é só defensivo contra outro raster pequeno não relacionado).
IMAGEM_MIN_AREA_PT2 = 2000.0

# Acima desse percentual da área da página, a imagem quase certo é um FUNDO
# decorativo full-bleed (capa/contracapa/página de crédito), não uma figura
# de conteúdo (gráfico/curva ROC etc.) — confirmado empiricamente: o 2º PDF
# de referência tem um fundo gradiente magenta/roxo cobrindo ~100% da página
# em 3 páginas (capa, uma marcada "direitos reservados" e a última página) —
# nenhuma delas devia gerar um bloco "imagem" no corpo do texto.
IMAGEM_MAX_AREA_RATIO = 0.5

# Tolerância (pt) pra considerar que uma imagem cobre a largura inteira da
# página e encosta na borda superior/inferior — banda decorativa de rodapé/
# cabeçalho (ex. uma faixa gráfica repetida em várias páginas do 2º PDF de
# referência, ~26% da área da página, mas claramente não é uma figura de
# conteúdo pelo formato e posição).
IMAGEM_EDGE_BAND_TOLERANCE_PT = 5.0


def _is_decorative_edge_band(bbox, page_rect) -> bool:
    x0, y0, x1, y1 = bbox
    full_width = (x1 - x0) >= (page_rect.width - IMAGEM_EDGE_BAND_TOLERANCE_PT)
    touches_top = y0 <= IMAGEM_EDGE_BAND_TOLERANCE_PT
    touches_bottom = y1 >= page_rect.height - IMAGEM_EDGE_BAND_TOLERANCE_PT
    return full_width and (touches_top or touches_bottom)


def _extract_page_images(page: "fitz.Page", doc: "fitz.Document", image_counter: list[int]) -> list[dict]:
    """Imagens rasters da página (rule 18) — via get_image_info(xrefs=True)
    + doc.extract_image(xref), bytes reais. `image_counter` é um contador
    global (mutável, compartilhado entre páginas) pra nome de arquivo único
    em todo o documento. Nunca trava: qualquer falha na extração de uma
    imagem específica só pula essa imagem (warning implícito via log, não
    interrompe a conversão)."""
    infos: list[dict] = []
    seen_xrefs: set = set()
    page_area = page.rect.width * page.rect.height
    try:
        image_infos = page.get_image_info(xrefs=True)
    except Exception:
        return infos
    for info in image_infos:
        xref = info.get("xref")
        bbox = info.get("bbox")
        if not xref or bbox is None:
            continue
        if xref in seen_xrefs:
            continue
        x0, y0, x1, y1 = bbox
        area = (x1 - x0) * (y1 - y0)
        if area < IMAGEM_MIN_AREA_PT2:
            continue
        if page_area > 0 and area > IMAGEM_MAX_AREA_RATIO * page_area:
            continue  # fundo decorativo full-bleed, não figura de conteúdo
        if _is_decorative_edge_band(bbox, page.rect):
            continue  # banda decorativa de topo/rodapé, não figura de conteúdo
        seen_xrefs.add(xref)
        # Sempre decodifica via Pixmap e reencoda como PNG, em vez de usar
        # doc.extract_image() (bytes crus) — confirmado no PDF de teste real
        # "Medidas de Diagnóstico": imagens do InDesign frequentemente vêm
        # comprimidas como JPEG2000 (ext "jpx"), formato QUE LEITORES DE EPUB
        # NÃO SUPORTAM. Reencodar garante um PNG universalmente compatível
        # independente da codificação/colorspace de origem (CMYK, JPX, etc.).
        try:
            pix = fitz.Pixmap(doc, xref)
            if pix.colorspace is None or pix.colorspace.n not in (1, 3):
                pix = fitz.Pixmap(fitz.csRGB, pix)
            data = pix.tobytes("png")
        except Exception:
            continue
        image_counter[0] += 1
        filename = f"figura_pdf_{image_counter[0]}.png"
        infos.append({
            "y0": y0,
            "filename": filename,
            "media_type": "image/png",
            "data_b64": base64.b64encode(data).decode("ascii"),
        })
    infos.sort(key=lambda i: i["y0"])
    return infos


# ─── Processador principal ───────────────────────────────────────────────────

def analyze_pdf_caderno_v2(pdf_path: str, original_filename: str = "") -> CadernoV2Structure:
    """Analisa o PDF no padrão "Caderno de Conceitos Matadores — v2"."""
    _dbg("analyze_pdf_caderno_v2", f"INICIO pdf_path={pdf_path} original_filename={original_filename}")
    doc = fitz.open(pdf_path)
    filename = original_filename or "Caderno de Conceitos Matadores"
    metadata_title = (doc.metadata or {}).get("title") or ""
    title = metadata_title.strip() or (filename.rsplit(".", 1)[0] if "." in filename else filename)

    blocks: list[CadernoV2Block] = []
    toc_entries: list[tuple] = []
    warnings: list[str] = []
    toc_counter = 0

    # Rule 18 — imagens genéricas extraídas do corpo do PDF, coletadas em
    # todas as páginas; image_counter é global (mutável) pra nome de
    # arquivo único no documento inteiro.
    images: list[CadernoV2Image] = []
    image_counter = [0]

    # Rule 4 (estendida) — "baldes" de indentação da família "◦" (níveis 1/2/3)
    # da LISTA CONTÍGUA atual. Resetado (ver abaixo) sempre que um bloco
    # não-list_item é emitido, atravessa páginas livremente (mesmo item de
    # lista pode continuar após quebra de página — rule 8).
    circle_bullet_buckets: list[float] = []

    last_block_page: int | None = None
    open_block_ref: CadernoV2Block | None = None  # último bloco de conteúdo emitido, pra continuação entre páginas

    # Cor REAL detectada na 1ª ocorrência de heading / "Como cai na prova" —
    # usada pro <style> de override no XHTML gerado (ver CadernoV2Structure).
    heading_color_detected: str | None = None
    como_prova_color_detected: str | None = None

    # Rule 14 — True logo após a tag "#IMPORTANTE", consumido (resetado)
    # no bloco de conteúdo IMEDIATAMENTE seguinte, independente do
    # resultado (só se aplica UMA vez — mesma semântica da rule 15).
    # Ajuste 6 (regressão 2026-08-31): SÓ adjacência estrita em ordem de
    # leitura — removido o modo "region" baseado em retângulo desenhado
    # (_merged_marker_box_regions), que engolia blocos demais por
    # proximidade geométrica aproximada (heading/legenda/destaque real
    # sem nenhuma relação com a tag). Resetado a cada página (não deve
    # vazar entre páginas).
    pending_importante_next = False

    # Rule 15 — True logo após emitir um heading numerado, consumido
    # (resetado) no bloco de conteúdo IMEDIATAMENTE seguinte, dentro da
    # mesma página, independente do resultado (só se aplica uma vez).
    heading_pending_box_check = False

    # Rule 19 — escopo pendente de caixa associada a um bullet lead-in
    # ("RV positiva:" etc.): ("pending",) logo após o bullet, ("active",
    # (y0,y1)) já confirmado (persiste por vários blocos, diferente da
    # rule 15). bullet_box_open_block é o bloco "destaque" já emitido
    # pra este escopo, em que os blocos seguintes mesclam conteúdo (ver
    # _resolve_bullet_box_scope). Resetados a cada página (a região é
    # sempre local à página).
    pending_bullet_lead_in_box: tuple | None = None
    bullet_box_open_block: CadernoV2Block | None = None

    # Rule 20 — retângulo (fitz.Rect) atualmente "aberto" via assinatura
    # geométrica (ícone dentro de caixa navy) e o bloco "destaque" que
    # está recebendo os blocos consecutivos cujo centro cai nesse mesmo
    # retângulo (mesclados, um ícone só — mesmo padrão da rule 19).
    # Resetado a cada página (o retângulo é local à página).
    icon_box_open_rect: "fitz.Rect | None" = None
    icon_box_open_block: CadernoV2Block | None = None

    total_pages = len(doc)

    for page_index, page in enumerate(doc):
        page_num = page_index + 1

        # Regra 11 — capa (convenção fixa: sempre a primeira página).
        if page_index == 0:
            continue

        page_dict = page.get_text("dict")
        page_height = page.rect.height

        page_text = page.get_text("text")
        if "direitos reservados" in _strip_accents_lower(page_text):
            heading_pending_box_check = False  # página de créditos interrompe o fluxo — não é o "bloco seguinte" real
            continue  # Regra 11 — página de créditos/direitos autorais.

        if _page_has_span_text(page_dict, "incidencia"):
            incidencia = _extract_incidencia(page_dict)
            if incidencia.items:
                blocks.append(CadernoV2Block("incidencia", incidencia=incidencia))
            else:
                warnings.append(
                    f"Página {page_num}: título 'INCIDÊNCIA' encontrado, mas o padrão "
                    f"número+rótulo não bateu — página de incidência pulada (não é obrigatória)."
                )
            last_block_page = page_num
            heading_pending_box_check = False  # idem — página especial interrompe o fluxo
            continue

        if _page_has_span_text(page_dict, "sumario"):
            # Regra 10 — sumário nativo do PDF descartado; o EPUB gera o seu.
            last_block_page = page_num
            heading_pending_box_check = False  # idem — página especial interrompe o fluxo
            continue

        # PyMuPDF retorna page_dict["blocks"] na ordem do content stream do
        # PDF, não necessariamente na ordem de leitura visual — confirmado
        # empiricamente no PDF de teste "Medidas de Diagnóstico": blocos de
        # fórmula/fração posicionados visualmente entre dois parágrafos
        # (ex. logo após "Cálculo da acurácia:") vêm DEPOIS, no content
        # stream, de blocos bem mais abaixo na página (ex. o próximo
        # capítulo inteiro), causando a fração aparecer fora de ordem no
        # resultado (regressão dos Bugs 3/4 relatados). Reordenado aqui por
        # posição vertical (y0) e, na mesma linha, horizontal (x0) — ordem
        # de leitura de cima pra baixo / esquerda pra direita, a mesma
        # assumida por toda a lógica de "bloco seguinte"/"bloco anterior"
        # do resto do módulo (continuação entre páginas, escopo de caixa
        # etc.), que dependia (incorretamente) da ordem nativa do PyMuPDF.
        content_blocks = [b for b in page_dict["blocks"] if b.get("type") == 0]
        content_blocks.sort(key=lambda b: (round(b["bbox"][1], 1), b["bbox"][0]))
        prova_caixa_regions = _merged_prova_caixa_regions(page)
        marker_box_regions = _merged_marker_box_regions(page)
        generic_box_regions = _merged_generic_box_regions(page)
        icon_box_rects = _conceito_matador_icon_box_rects(page)
        pending_importante_next = False  # não atravessa página
        pending_bullet_lead_in_box = None  # idem (rule 19) — não atravessa página
        bullet_box_open_block = None
        icon_box_open_rect = None  # idem (rule 20) — não atravessa página
        icon_box_open_block = None
        # heading_pending_box_check (rule 15) — DIFERENTE dos escopos acima,
        # PRECISA atravessar página normalmente (não resetado aqui): Ajuste
        # 7 (2026-08-31) — um heading numerado bem no fim de uma página,
        # com o bloco-caixa associado fluindo pra o topo da PRÓXIMA página
        # (paginação comum, mais frequente em documentos com muitos
        # headings profundos/aninhados, ex. "2.2.2.1"), fazia a caixa
        # nunca ser detectada — o flag era descartado ANTES de o loop
        # chegar no bloco real. generic_box_regions é recalculado por
        # página logo acima, então o bloco da nova página já é checado
        # contra as caixas desenhadas NESSA página (mesmo raciocínio da
        # rule 13 — caixa redesenhada em cada página que ocupa). Só
        # resetado explicitamente nas páginas especiais (capa/créditos/
        # incidência/sumário — ver os "continue" acima) e quando de fato
        # consumido (rule 15 abaixo, ou pulado por tabela/fração/tag da
        # rule 14 — ver comentários "não deve vazar" nesses pontos).

        # Rule 16 — tabelas da página, detectadas uma vez por página (não
        # depende de nenhum outro estado por bloco).
        page_tables = _extract_page_tables(page)
        tables_emitted = [False] * len(page_tables)

        # Rule 17 — pares numerador/denominador da página (barra desenhada
        # entre dois blocos curtos). block_id_to_fraction mapeia id(block)
        # -> índice do grupo em page_fractions, pros dois blocos do par.
        page_fractions = _extract_page_fractions(page, content_blocks, [t["bbox"] for t in page_tables])
        fractions_emitted = [False] * len(page_fractions)
        block_id_to_fraction: dict[int, int] = {}
        for group_idx, group in enumerate(page_fractions):
            block_id_to_fraction[id(group["numerator_block"])] = group_idx
            block_id_to_fraction[id(group["denominator_block"])] = group_idx

        # Rule 18 — imagens genéricas da página, em ordem de leitura (y0
        # crescente) — interleadas no fluxo de blocos conforme a posição
        # vertical de cada bloco de texto (ver next_image_idx no loop abaixo).
        page_images = _extract_page_images(page, doc, image_counter)
        next_image_idx = 0

        for block in content_blocks:
            if not block.get("lines"):
                continue

            # Regra 18 — insere qualquer imagem da página cujo topo esteja
            # acima do topo deste bloco de texto, antes de processá-lo (pode
            # inserir mais de uma, se houver várias imagens empilhadas antes
            # do próximo texto).
            while next_image_idx < len(page_images) and page_images[next_image_idx]["y0"] <= block["bbox"][1]:
                img = page_images[next_image_idx]
                images.append(CadernoV2Image(
                    filename=img["filename"], data_b64=img["data_b64"], media_type=img["media_type"]
                ))
                new_block = CadernoV2Block("imagem", content=img["filename"])
                blocks.append(new_block)
                open_block_ref = new_block
                last_block_page = page_num
                next_image_idx += 1

            # Regra 16 — bloco de célula de tabela: nunca processado como
            # parágrafo solto. Só o 1º bloco de célula encontrado (em ordem
            # de leitura) emite o "table" inteiro (já extraído estruturado);
            # os demais blocos da mesma tabela são pulados em silêncio.
            table_idx = _table_index_for_block(block, page_tables)
            if table_idx is not None:
                if not tables_emitted[table_idx]:
                    tinfo = page_tables[table_idx]
                    new_block = CadernoV2Block(
                        "table", table_header=tinfo["header"], table_rows=tinfo["rows"]
                    )
                    blocks.append(new_block)
                    open_block_ref = new_block
                    last_block_page = page_num
                    tables_emitted[table_idx] = True
                heading_pending_box_check = False  # rule 15 não deve vazar pra depois de uma tabela
                pending_bullet_lead_in_box = None  # rule 19 idem — tabela encerra o escopo
                continue

            # Regra 17 — bloco de numerador/denominador de fração: nunca
            # processado como parágrafo solto. Só o 1º dos dois blocos do
            # par encontrado (em ordem de leitura) emite a unidade "fracao"
            # inteira; o outro é pulado em silêncio (já faz parte dela).
            # Regra 20 (checada primeiro — mesma prioridade da rule 20 no
            # despacho normal) e regra 19 — se a fração cair no escopo de
            # uma caixa geométrica (ícone) ou pendente de bullet lead-in,
            # entra MESCLADA no bloco "destaque" aberto (mesmo ícone/borda
            # do parágrafo ao redor) em vez de virar um bloco "fracao"
            # independente. Sem checar a rule 20 aqui também, uma fração
            # dentro de uma caixa cujo parágrafo anterior já foi capturado
            # pela rule 20 virava "fracao" solta, fora da caixa — a rule
            # 20 rouba o bloco ANTES da rule 19 nunca marcar
            # pending_bullet_lead_in_box, então _resolve_bullet_box_scope
            # nunca veria escopo pra essa fração.
            fraction_group_idx = block_id_to_fraction.get(id(block))
            if fraction_group_idx is not None:
                if not fractions_emitted[fraction_group_idx]:
                    group = page_fractions[fraction_group_idx]
                    icon_rect = next(
                        (r for r in icon_box_rects if _block_center_in_rect(group["numerator_block"], r)), None
                    )
                    if icon_rect is not None:
                        fraction_html = _fraction_merge_html(group["numerator_block"], group["denominator_block"])
                        if icon_box_open_rect is not None and icon_rect is icon_box_open_rect:
                            icon_box_open_block.content += fraction_html
                        else:
                            new_block = CadernoV2Block("destaque", content=fraction_html)
                            blocks.append(new_block)
                            icon_box_open_block = new_block
                            open_block_ref = new_block
                        icon_box_open_rect = icon_rect
                        pending_bullet_lead_in_box = None
                    else:
                        was_pending = (
                            pending_bullet_lead_in_box is not None
                            and pending_bullet_lead_in_box[0] == "pending"
                        )
                        new_pending, box_region = _resolve_bullet_box_scope(
                            pending_bullet_lead_in_box, group["numerator_block"], marker_box_regions
                        )
                        pending_bullet_lead_in_box = new_pending
                        if box_region is not None:
                            fraction_html = _fraction_merge_html(group["numerator_block"], group["denominator_block"])
                            if was_pending:
                                new_block = CadernoV2Block("destaque", content=fraction_html)
                                blocks.append(new_block)
                                bullet_box_open_block = new_block
                                open_block_ref = new_block
                            else:
                                bullet_box_open_block.content += fraction_html
                        else:
                            new_block = CadernoV2Block(
                                "fracao",
                                content=_block_html(group["numerator_block"]),
                                denominator=_block_html(group["denominator_block"]),
                            )
                            blocks.append(new_block)
                            open_block_ref = new_block
                    last_block_page = page_num
                    fractions_emitted[fraction_group_idx] = True
                heading_pending_box_check = False  # rule 15 não deve vazar pra depois de uma fração
                continue

            if _is_header_footer_block(block, page_height):
                continue

            text_plain = _block_text(block)
            if not text_plain:
                continue

            marker = _block_first_line_marker(block)

            # Regra 20 — assinatura geométrica direta (retângulo navy +
            # ícone check desenhado dentro — ver módulo docstring):
            # qualquer bloco cujo centro caia num desses retângulos vira
            # "destaque" (mesclado com blocos consecutivos no MESMO
            # retângulo, um ícone só — mesmo padrão da rule 19),
            # independente do que precede no fluxo de texto (não depende
            # de vir logo após heading/bullet/tag). Prioridade alta —
            # roda antes das regras 14/15/19 (elas continuam ativas como
            # fallback pros PDFs sem essa assinatura desenhada — ver
            # módulo docstring). Blocos que bateriam como heading/
            # subtítulo/"como cai na prova"/totalmente estilizado NUNCA
            # são engolidos mesmo caindo geometricamente dentro (mesma
            # cautela de _bullet_box_scope_excludes).
            icon_rect = next((r for r in icon_box_rects if _block_center_in_rect(block, r)), None)
            if icon_rect is not None and not _bullet_box_scope_excludes(block):
                html = f"<p>{_block_html(block)}</p>"
                if icon_box_open_rect is not None and icon_rect is icon_box_open_rect:
                    icon_box_open_block.content += html
                else:
                    new_block = CadernoV2Block("destaque", content=html)
                    blocks.append(new_block)
                    icon_box_open_block = new_block
                    open_block_ref = new_block
                icon_box_open_rect = icon_rect
                last_block_page = page_num
                heading_pending_box_check = False
                pending_bullet_lead_in_box = None
                pending_importante_next = False
                continue
            else:
                icon_box_open_rect = None
                icon_box_open_block = None

            # Regra 14 — tag "#IMPORTANTE": o bloco da tag nunca aparece no
            # resultado (nem conta como conteúdo pra continuação entre
            # páginas — mesmo tratamento de cabeçalho/rodapé). Ajuste 6
            # (regressão fix) — dispara só por adjacência estrita em ordem
            # de leitura (o bloco seguinte), nunca por proximidade
            # geométrica aproximada (sem checagem de retângulo desenhado
            # aqui — ver módulo docstring rule 14 e _importante_scope_excludes).
            if _contains_importante_tag(block):
                pending_importante_next = True
                heading_pending_box_check = False  # rule 15 não deve vazar pra depois da tag
                continue

            # Regra 14 (continuação) — o bloco de conteúdo IMEDIATAMENTE
            # seguinte à tag vira "importante" (Ajuste 6 — recuo + cor
            # navy, SEM ícone/borda/caixa, diferente da caixa "conceito
            # matador" rule 5/15/19), MAS SÓ quando esse bloco não bate
            # com heading numerado, legenda de tabela/figura, ou nenhuma
            # heurística de "conceito matador" (Ajuste 6 regressão fix —
            # ver _importante_scope_excludes: nenhum desses tem relação
            # com a tag só por coincidir logo depois dela, e sempre vencem
            # sobre ela). O flag é consumido de qualquer forma — só se
            # aplica UMA vez, mesma semântica da rule 15.
            if pending_importante_next:
                pending_importante_next = False
                if not _importante_scope_excludes(block, page_tables, page_images):
                    new_block = CadernoV2Block("importante", content=_block_html(block))
                    blocks.append(new_block)
                    open_block_ref = new_block
                    last_block_page = page_num
                    heading_pending_box_check = False
                    continue
                # bateu heading/legenda/destaque — cai no fluxo normal
                # abaixo pra este bloco, como o próprio tipo que for.

            # Regra 15 — frase-definição curta logo abaixo de um heading
            # numerado, dentro de uma caixa desenhada (fill OU stroke,
            # qualquer cor). Só se aplica ao bloco IMEDIATAMENTE seguinte
            # ao heading — o flag é consumido aqui de qualquer forma,
            # mesmo quando os checks de tipo/geometria não batem.
            if heading_pending_box_check:
                heading_pending_box_check = False
                if (
                    marker is None
                    and not _is_numbered_heading(block)[0]
                    and not _is_subtitulo_candidate(block)
                    and not _is_como_cai_na_prova(block)[0]
                    and not _is_fully_styled(block, HEADING_COLORS)
                    and _block_in_prova_caixa(block, generic_box_regions)
                ):
                    new_block = CadernoV2Block("destaque", content=f"<p>{_block_html(block)}</p>")
                    blocks.append(new_block)
                    open_block_ref = new_block
                    last_block_page = page_num
                    continue

            # Regra 19 — bloco dentro do escopo pendente de uma caixa
            # associada a um bullet lead-in ("RV positiva:" etc. — ver
            # módulo docstring). Diferente da rule 15 (um bloco só), esse
            # escopo PERSISTE por vários blocos consecutivos (parágrafo +
            # frações), todos MESCLADOS num único bloco "destaque" (ver
            # bullet_box_open_block) em vez de um "destaque" por bloco.
            if pending_bullet_lead_in_box is not None:
                was_pending = pending_bullet_lead_in_box[0] == "pending"
                if _bullet_box_scope_excludes(block):
                    pending_bullet_lead_in_box = None
                else:
                    pending_bullet_lead_in_box, box_region = _resolve_bullet_box_scope(
                        pending_bullet_lead_in_box, block, marker_box_regions
                    )
                    if box_region is not None:
                        html = f"<p>{_block_html(block)}</p>"
                        if was_pending:
                            new_block = CadernoV2Block("destaque", content=html)
                            blocks.append(new_block)
                            bullet_box_open_block = new_block
                            open_block_ref = new_block
                        else:
                            bullet_box_open_block.content += html
                        last_block_page = page_num
                        continue
                # não entrou no escopo (novo ou já ativo) — segue o fluxo
                # normal abaixo pra este bloco, como o próprio tipo que for.

            # Regra 8 — continuação de parágrafo/item de lista quebrado
            # entre páginas: bloco sem marcador, cuja página difere da do
            # último bloco de conteúdo emitido, e que não bate com nenhum
            # padrão especial (título, prova, destaque) — só cai aqui
            # depois de garantir que não é heading/prova/destaque/bullet.
            is_continuation_candidate = (
                marker is None
                and open_block_ref is not None
                and last_block_page is not None
                and page_num != last_block_page
                and not _is_numbered_heading(block)[0]
                and not _is_subtitulo_candidate(block)
                and not _is_como_cai_na_prova(block)[0]
                and not _is_fully_styled(block, HEADING_COLORS)
                and not _is_destaque(block)
                and not _LETTERED_OPTION_RE.match(text_plain)
            )
            if is_continuation_candidate:
                new_html = _block_html(block)
                prev_content = open_block_ref.content
                first_char = _html_first_visible_char(new_html)
                if (
                    _html_ends_with_hyphenated_word(prev_content)
                    and first_char.isalpha()
                    and first_char.islower()
                ):
                    # Mesma palavra quebrada bem no fim da página anterior
                    # (rule fix da hifenização — a quebra de página é, na
                    # prática, uma quebra de linha como qualquer outra).
                    open_block_ref.content = _strip_trailing_hyphen(prev_content) + new_html
                else:
                    open_block_ref.content = f"{prev_content} {new_html}".strip()
                last_block_page = page_num
                continue

            last_block_page = page_num

            if marker is not None:
                if not blocks or blocks[-1].block_type != "list_item":
                    circle_bullet_buckets = []  # lista contígua quebrou — reinicia os baldes
                if marker == "•":
                    level = 0
                else:
                    level = _circle_bullet_level(block["bbox"][0], circle_bullet_buckets)
                html = _block_html(block, skip_first_line=True)
                new_block = CadernoV2Block("list_item", content=html, marker_level=level)
                blocks.append(new_block)
                open_block_ref = new_block
                # Regra 19 — bullet "lead-in" curto terminado em ":" (ex.
                # "RV positiva:") pode abrir uma caixa própria no bloco
                # seguinte (só confirmado geometricamente ali — ver
                # _resolve_bullet_box_scope); a maioria dos lead-ins (ex.
                # "Cálculo da acurácia:") NÃO tem caixa desenhada, então
                # isso só se torna visível quando o bloco seguinte de fato
                # cai numa região desenhada (_merged_marker_box_regions).
                if _bullet_lead_in_text(block) is not None:
                    pending_bullet_lead_in_box = ("pending",)
                continue

            is_numbered, heading_text, heading_level = _is_numbered_heading(block)
            if is_numbered:
                if heading_color_detected is None:
                    heading_color_detected = _color_hex(_first_real_span(block).get("color"))
                toc_counter += 1
                new_block = CadernoV2Block(
                    "capitulo_titulo",
                    content=heading_text,
                    toc_id=toc_counter,
                    heading_level=heading_level,
                )
                blocks.append(new_block)
                toc_entries.append((toc_counter, heading_text, heading_level))
                open_block_ref = new_block
                heading_pending_box_check = True
                continue

            # "Como cai na prova" checado ANTES do subtítulo genérico: os dois
            # sinais primários se sobrepõem (Bold + tamanho de heading + cor
            # de marca, sem número) — "Como cai na prova" é o caso mais
            # específico (padrão de texto próprio) e tem que vencer, senão
            # cairia sempre em "subtitulo" antes de chegar aqui.
            is_prova, prova_color = _is_como_cai_na_prova(block)
            if is_prova:
                if como_prova_color_detected is None:
                    como_prova_color_detected = prova_color
                new_block = CadernoV2Block("como_cai_na_prova", content=_block_text(block))
                blocks.append(new_block)
                open_block_ref = new_block
                continue

            if _is_subtitulo_candidate(block):
                if heading_color_detected is None:
                    heading_color_detected = _color_hex(_first_real_span(block).get("color"))
                new_block = CadernoV2Block("subtitulo", content=text_plain)
                blocks.append(new_block)
                open_block_ref = new_block
                continue

            if _is_fully_styled(block, HEADING_COLORS):
                # Regras 3 (identificador de prova) e 6 (Gabarito/Comentário) —
                # mesmo tratamento visual: <p><b>texto</b></p>. Regra 13 — o
                # identificador de prova cai dentro da caixa rosa, "Gabarito:"
                # nunca cai (a checagem geométrica distingue os dois sem
                # precisar olhar o texto). Aceita navy OU magenta — confirmado
                # no 2º PDF de referência que "Gabarito:" pode sair navy
                # mesmo com "Comentários:"/identificador em magenta no mesmo
                # documento; a cor de exibição final continua fixa (CSS).
                new_block = CadernoV2Block(
                    "gabarito_comentario",
                    content=_block_html(block),
                    in_prova_caixa=_block_in_prova_caixa(block, prova_caixa_regions),
                )
                blocks.append(new_block)
                open_block_ref = new_block
                continue

            if _is_destaque(block):
                new_block = CadernoV2Block("destaque", content=f"<p>{_block_html(block)}</p>")
                blocks.append(new_block)
                open_block_ref = new_block
                continue

            # Regra 11 — fallback: parágrafo comum. Regra 13 — enunciado e
            # itens de comentário (a/b/c/d) da prova caem dentro da caixa
            # rosa quando ela existir; alternativas soltas da pergunta nunca
            # caem (confirmado geometricamente no PDF de referência).
            new_block = CadernoV2Block(
                "paragraph",
                content=_block_html(block),
                in_prova_caixa=_block_in_prova_caixa(block, prova_caixa_regions),
            )
            blocks.append(new_block)
            open_block_ref = new_block

        # Regra 18 — imagens que sobraram (nenhum bloco de texto abaixo
        # delas nesta página — ex. imagem no fim da página).
        while next_image_idx < len(page_images):
            img = page_images[next_image_idx]
            images.append(CadernoV2Image(
                filename=img["filename"], data_b64=img["data_b64"], media_type=img["media_type"]
            ))
            new_block = CadernoV2Block("imagem", content=img["filename"])
            blocks.append(new_block)
            open_block_ref = new_block
            last_block_page = page_num
            next_image_idx += 1

    if not blocks:
        warnings.append("Nenhum bloco de conteúdo reconhecido no PDF — verifique se o arquivo segue o padrão esperado.")

    warnings.append(
        "AfyaSansPro (Light/Regular/Bold/ExtraBold) não está disponível como fonte completa. O "
        "subconjunto extraído do PDF de referência (backend/app/assets/fonts/afyasans_caderno_v2/) "
        "falha a sanitização de fonte usada por leitores baseados em Chromium/WebKit — verificado "
        "empiricamente: 2 dos 4 pesos (Light/ExtraBold) não têm tabela 'cmap' e não renderizam em "
        "nenhum leitor; os outros 2 (Regular/Bold), mesmo reparados, só cobrem os caracteres já "
        "usados no PDF de exemplo. Por isso a página INCIDÊNCIA e o Sumário gerado usam AfyaSans-"
        "Bold/Regular (fonte completa) como substituto visual, não AfyaSansPro. Ver README.md em "
        "backend/app/assets/fonts/afyasans_caderno_v2/ para repor com fontes completas no futuro."
    )

    logger.info(
        "caderno_v2_pdf_analysis_done",
        title=title,
        blocks=len(blocks),
        toc_entries=len(toc_entries),
        warnings=len(warnings),
        total_pages=total_pages,
    )
    _dbg("analyze_pdf_caderno_v2", f"FIM (sucesso) titulo={title!r} blocks={len(blocks)} toc_entries={len(toc_entries)}")

    return CadernoV2Structure(
        title=title,
        blocks=blocks,
        toc_entries=toc_entries,
        original_filename=filename,
        warnings=warnings,
        used_font_fallback=True,
        heading_color=heading_color_detected or NAVY,
        como_cai_na_prova_color=como_prova_color_detected or MAGENTA,
        images=images,
    )
