"""
pdf_processor_papers.py
Extração do template "Papers" (guias de estudo para prova de título, um por
especialidade) — fonte PDF InDesign. Completamente isolado dos demais
templates: nenhuma função é importada de pdf_processor*.py, docx_processor*.py
ou epub_generator*.py (trechos foram copiados/adaptados de
pdf_processor_caderno_v2.py como ponto de partida, de propósito).

Engenharia reversa de _referencia_papers/PEDPapers_miolo_2026_GRAFICA_VALE_ESTE_compressed.pdf
(578 páginas, 552x750pt, miolo em LibreFranklin + BalooThambi2):

- Marcas de gráfica (barras de cor, registro, corte, rodapé ".indb") ficam
  fora do TrimBox → todo texto/imagem/desenho é recortado em page.trimbox.
- Cabeçalho corrido em 2 padrões ("N • GUIA DE ESTUDO..." nas pares,
  "<Capítulo> • N" nas ímpares), BalooThambi2 ~10pt no topo → descartado.
- Coluna "ANOTAÇÕES" (retângulo só com contorno, ~140pt de largura, à
  esquerda nas pares e à direita nas ímpares) e páginas inteiras de
  ANOTAÇÕES → descartadas.
- O PyMuPDF NÃO agrupa parágrafos/itens em blocos confiáveis neste PDF (um
  bloco mistura fim de um item com o começo do próximo) → o fluxo é
  reconstruído LINHA a LINHA (FlowBuilder), por marcador + recuo + entrelinha.
- Títulos: regex numérica + BalooThambi2 Bold; nível = quantidade de números.
- Bullets: "•" (Montserrat/LibreFranklin) e "■" (Wingdings); o nível vem do
  recuo relativo à borda esquerda da coluna de texto da própria página
  (níveis 2 e 3 têm o MESMO código "•" no texto extraído — só o recuo muda).
- Quadros/Figuras: região entre a legenda ("Quadro 8.3"/"Figura 1.4" +
  título) e a linha "Fonte: ...", podendo continuar na página seguinte
  ("(Continua)"). Fase A: a região é rasterizada (texto dela não entra no
  fluxo).

Memória: uma página por vez (get_text/get_drawings/pixmap descartados ao fim
de cada página), imagens gravadas direto em disco, capítulos entregues ao
`sink` assim que fecham (o gerador grava o XHTML em disco e descarta os
blocos), documento fechado no fim (try/finally).
"""

from __future__ import annotations

import gc
import os
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Optional

import fitz
import structlog

logger = structlog.get_logger()

# Contadores de regras de correção (auditoria; lidos pelo script de regressão).
RULE_COUNTS: Counter = Counter()

try:  # opcional: RSS no log de progresso
    import psutil
    _PROC = psutil.Process()
except Exception:  # pragma: no cover
    _PROC = None


# ─── Especialidades ───────────────────────────────────────────────────────────
# Para adicionar uma especialidade, basta uma nova entrada aqui (o mode do
# backend é "papers_<slug>"). Páginas são 1-based, numeração do PDF.

PAPERS_SPECIALTIES: dict[str, dict] = {
    "pediatria": {
        "label": "Pediatria",
        "title": "Guia de Estudo para a Prova de Título de Especialista em Pediatria",
        "cover_page": 3,              # p.1 é falsa folha de rosto; p.3 é a capa real
        "skip_pages": [1, 2, 3, 7, 8, 9, 10, 11, 12],  # rosto, capa (vira imagem), Sumário, brancas
        "forced_sections": {4: "Créditos"},  # páginas pré-textuais sem título próprio
        "running_header_patterns": [
            r"^\d+\s*•\s*GUIA DE ESTUDO PARA A PROVA DE T[ÍI]TULO",
            r"^[^\d•]{3,60}•\s*\d+$",
        ],
    },
}


def get_specialty(slug: str) -> dict:
    if slug not in PAPERS_SPECIALTIES:
        raise ValueError(f"Especialidade Papers desconhecida: {slug!r}")
    return PAPERS_SPECIALTIES[slug]


# ─── Constantes de detecção ───────────────────────────────────────────────────

_HEADER_ZONE = 47.0          # pt abaixo do topo do TrimBox (≈ y<82 na página)
_TABLE_DPI = 200             # quadro que cai no fallback de imagem
_FIG_VECTOR_DPI = 150        # figura vetorial (fluxograma, ilustração)
_FIG_MAX_DPI = 220           # teto para figura com foto embutida (resolução nativa até aqui)
_JPEG_QUALITY = 80
_INDENT_STEP = 8.6           # pt por nível de recuo (medido: 120/129/137/146)
_BOX_LABELS = ("ATENÇÃO", "IMPORTANTE", "EXEMPLO", "MEMORIZE", "CAI NA PROVA", "DICA DE PROVA")
_CAPTION_RE = re.compile(r"^(Figura|Quadro|Tabela)\s+(\d+(?:\.\d+)*)$")
_HEADING_RE = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+(\S.*)$")
_ORDERED_RE = re.compile(r"^([a-z]|\d{1,2})[.)]\t")
_REF_START_RE = re.compile(r"^[A-ZÁÀÂÃÉÊÍÓÔÕÚÇ][A-ZÁÀÂÃÉÊÍÓÔÕÚÇ'’\-]+(?:\s+[A-ZÁÀÂÃÉÊÍÓÔÕÚÇ'’\-]+)*\s*[,.]\s")
_CONTINUA = ("(Continua)", "(Continuação)", "(Continuacao)")
_REGION_END_PREFIXES = ("Fonte:", "Legenda:", "Nota:", "Notas:")
_STRIP_CHARS = dict.fromkeys(map(ord, "​‌‍﻿\x07"), None)

# Prefixos que mantêm hífen (Acordo Ortográfico). Chave = prefixo sem acento.
# Sempre com hífen — comparação COM acento: só as formas tônicas (pré-, pró-,
# pós-, grã-) são prefixo; "pre/pro/pos/gra" sem acento são divisão silábica
# comum ("pro-|vas", "gra-|vidade"). "ex"/"sem" ficam de fora (colidem com
# "ex-|plicar", "sem-|pre").
_PREFIX_ALWAYS = {"vice", "pré", "pró", "pós", "recém", "além", "aquém", "grã", "grão",
                  "sota", "soto", "bem"}
_PREFIX_H_OR_R = {"inter", "hiper", "super", "nuper"}
_PREFIX_B_H_R = {"sub", "sob", "ab", "ob", "ad"}
_PREFIX_VOWEL = {"anti", "semi", "supra", "extra", "contra", "auto", "neo", "proto", "pseudo",
                 "ultra", "intra", "infra", "micro", "macro", "mini", "multi", "mega", "hipo",
                 "retro", "sobre", "tele", "arqui", "bio", "eletro", "geo", "hidro", "poli",
                 "foto", "radio", "endo", "peri", "meta", "onco", "imuno", "neuro", "cardio",
                 "gastro", "nefro", "pneumo", "psico", "socio", "entre", "infra", "pluri"}


# ─── Modelos ──────────────────────────────────────────────────────────────────

@dataclass
class Run:
    text: str
    bold: bool = False
    italic: bool = False
    script: str = ""  # "", "sub", "sup"
    color: str = ""   # só para símbolos traduzidos (seta/check), cor lida do PDF


# Glifos de fontes de símbolos que o PyMuPDF devolve como letras latinas
# (conferidos visualmente nos recortes das p.201, 205, 283, 329, 460).
_SYMBOL_MAP = {
    "Wingdings": {"\x83": "▪", "Æ": "→", "\uf0e0": "→", "à": "→", "\uf0e1": "↑", "\uf0e2": "↓"},
    "Wingdings2": {"\uf050": "✓", "P": "✓"},
    # Fonte de matemática do InDesign: "ñ" é a seta fina → (p.463, p.485; conferido renderizando).
    "SOMOS_Math": {"ñ": "→"},
}


def _symbol_text(span: dict, text: str) -> Optional[str]:
    font = span["font"]
    table = _SYMBOL_MAP["Wingdings2"] if "Wingdings2" in font else (
        _SYMBOL_MAP["Wingdings"] if "Wingdings" in font else (
            _SYMBOL_MAP["SOMOS_Math"] if "SOMOS_Math" in font else None))
    if table is None:
        return None
    if "SOMOS_Math" in font:
        RULE_COUNTS["simbolo_somos_math_mapeado"] += sum(1 for ch in text if ch in table)
    return "".join(table.get(ch, ch) for ch in text)


@dataclass
class PapersBlock:
    kind: str                         # heading|subtitle|para|li|box|figure|subhead
    runs: list[Run] = field(default_factory=list)
    level: int = 0                    # heading: 1-4; li: profundidade (recuo)
    number: str = ""                  # heading: "1.1"
    toc_id: str = ""
    list_kind: str = ""               # li: ul|ol
    bullet_class: str = ""            # li ul: b1..b4
    ol_type: str = ""                 # li ol: "1" | "a"
    ol_value: int = 0
    label: str = ""                   # box: ATENÇÃO...; figure: "Figura 1.4"
    children: list["PapersBlock"] = field(default_factory=list)  # box
    image: str = ""                   # figure: nome do arquivo em Images/
    image_w: int = 0
    image_h: int = 0
    width_pct: float = 0.0            # figure: largura relativa à coluna de texto do PDF
    table: Optional[dict] = None      # figure (Quadro/Tabela): {rows: [[cell]], col_widths: [%]}
    title_runs: list[Run] = field(default_factory=list)  # figure
    caption_runs: list[Run] = field(default_factory=list)  # figure ("Fonte: ...")
    continua: bool = False            # figure termina com "(Continua)"
    page: int = 0
    alt: str = ""                     # figure: texto alternativo da imagem
    label_hidden: bool = False        # figure: rótulo já está dentro da imagem (não repetir em HTML)
    fill: str = ""                    # callout: cor de fundo (#rrggbb) da caixa de destaque


@dataclass
class PapersChapter:
    index: int
    title: str
    filename: str
    blocks: list[PapersBlock]
    toc: list[tuple[int, str, str]]   # (nível, texto, toc_id) — nível 1..4
    first_page: int
    last_page: int
    is_front: bool = False


@dataclass
class PapersImage:
    filename: str
    media_type: str
    path: str


@dataclass
class PapersStructure:
    title: str
    specialty: str
    chapters: list[dict] = field(default_factory=list)     # metadados (sem blocos)
    images: list[PapersImage] = field(default_factory=list)
    cover: Optional[PapersImage] = None
    styles: dict = field(default_factory=dict)              # cores/tamanhos/fontes lidos do PDF
    hyphen_joins: list[str] = field(default_factory=list)
    hyphen_kept: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: Counter = field(default_factory=Counter)
    pages_processed: int = 0
    events: list[tuple[str, int, str]] = field(default_factory=list)  # (evento, página, detalhe) p/ auditoria
    table_log: list[str] = field(default_factory=list)                # p.N | Quadro X | html/imagem | motivo


# ─── Helpers de span ──────────────────────────────────────────────────────────

def _hex(color: int) -> str:
    return f"#{color:06x}"


def _clean(text: str) -> str:
    return text.translate(_STRIP_CHARS)


def _is_bold(span: dict) -> bool:
    f = span["font"]
    return bool(span["flags"] & 16) or any(k in f for k in ("Bold", "Black", "Heavy", "ExtraBold", "SemiBold"))


def _is_italic(span: dict) -> bool:
    f = span["font"]
    return bool(span["flags"] & 2) or "Italic" in f or "Itali" in f or "Oblique" in f


def _is_baloo(span: dict) -> bool:
    return "Baloo" in span["font"]


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()


def _rss_mb() -> float:
    if _PROC is None:
        return -1.0
    try:
        return _PROC.memory_info().rss / (1024 * 1024)
    except Exception:
        return -1.0


# ─── Linha reconstruída ───────────────────────────────────────────────────────

@dataclass
class Line:
    spans: list[dict]
    x0: float
    y0: float
    x1: float
    y1: float
    baseline: float
    size: float          # tamanho dominante (maior soma de caracteres)
    page: int
    col_shift: float = 0.0               # lista em 2 colunas: deslocamento do x-base da coluna da direita
    sort_key: Optional[float] = None     # ordem de leitura (coluna esquerda inteira, depois a direita)

    @property
    def text(self) -> str:
        return _clean("".join(s["text"] for s in self.spans)).strip()

    def first_real(self) -> Optional[dict]:
        for s in self.spans:
            if _clean(s["text"]).strip():
                return s
        return None


def _dominant_size(spans: list[dict]) -> float:
    c: Counter = Counter()
    for s in spans:
        n = len(_clean(s["text"]).strip())
        if n:
            c[round(s["size"], 1)] += n
    return c.most_common(1)[0][0] if c else 0.0


def _text_start_x(span: dict) -> float:
    """x do 1º caractere visível do span — spans com espaços à esquerda
    (recuo feito com espaços no InDesign) têm bbox começando nos espaços."""
    t = span["text"]
    lead = len(t) - len(t.lstrip(" 	 "))
    if not lead or not t:
        return span["bbox"][0]
    w = span["bbox"][2] - span["bbox"][0]
    return span["bbox"][0] + w * lead / len(t)


def _make_line(spans: list[dict], page_no: int) -> Line:
    xs0 = [_text_start_x(s) for s in spans if _clean(s["text"]).strip()] or [spans[0]["bbox"][0]]
    size = _dominant_size(spans)
    main = [s for s in spans if abs(s["size"] - size) < 0.6 and _clean(s["text"]).strip()] or spans
    return Line(
        spans=spans,
        x0=min(xs0),
        y0=min(s["bbox"][1] for s in spans),
        x1=max(s["bbox"][2] for s in spans),
        y1=max(s["bbox"][3] for s in spans),
        baseline=main[0]["origin"][1],
        size=size,
        page=page_no,
    )


def _main_geom(spans: list[dict]) -> Optional[tuple]:
    """(baseline, x0, x1) da linha pelos spans de tamanho dominante."""
    real = [s for s in spans if _clean(s["text"]).strip()]
    if not real:
        return None
    big = [s for s in real if s["size"] > 5.5] or real   # "– ↓": o "–" (5pt) é só script
    size = _dominant_size(big)
    main = [s for s in big if abs(s["size"] - size) < 0.6] or big
    return (main[0]["origin"][1], min(s["bbox"][0] for s in spans), max(s["bbox"][2] for s in spans), size)


def _merge_same_baseline(raw: list[list[dict]]) -> list[list[dict]]:
    """O PyMuPDF às vezes parte uma linha visual em duas "linhas" quando há
    sub/sobrescrito no meio (p.466: "...HCO₃" | "⁻ e excreção de H⁺,").
    Pedaços na mesma linha de base e encostados em x (folga ≤ 4,5pt) voltam
    a ser uma linha só — nunca viram parágrafo próprio."""
    geo = [_main_geom(sp) for sp in raw]
    order = sorted((i for i, g in enumerate(geo) if g and g[3] > 5.0), key=lambda i: (round(geo[i][0]), geo[i][1]))
    absorbed: set[int] = set()
    target: dict[int, int] = {}
    for a_pos, ia in enumerate(order):
        if ia in absorbed:
            continue
        end = geo[ia][2]
        for ib in order[a_pos + 1:]:
            if ib in absorbed or ib == ia:
                continue
            ga, gb = geo[ia], geo[ib]
            if abs(gb[0] - ga[0]) > 1.2 and gb[0] > ga[0] + 6:
                break
            if abs(gb[0] - ga[0]) <= 1.2 and abs(gb[3] - ga[3]) <= 0.8 and -1.0 <= gb[1] - end <= 4.5 and gb[1] >= ga[1]:
                # só junta se o pedaço de baixo/cima começa ou termina com script pequeno
                small_edge = any(s["size"] <= 5.5 for s in (raw[ib][:1] + raw[ia][-1:]) if _clean(s["text"]).strip())
                if small_edge:
                    target[ib] = ia
                    absorbed.add(ib)
                    end = max(end, gb[2])
    RULE_COUNTS["sub_sup_linhas_unidas"] += len(absorbed)
    if not target:
        return raw
    out = []
    for i, sp in enumerate(raw):
        if i in absorbed:
            continue
        merged = list(sp)
        for ib, ia in target.items():
            if ia == i:
                merged += raw[ib]
        merged.sort(key=lambda s: s["bbox"][0])
        out.append(merged)
    return out


def _page_lines(page_dict: dict, page_no: int) -> list[Line]:
    """Linhas do PyMuPDF → Line, com subscritos/sobrescritos que o PyMuPDF
    separou numa "linha" própria (ex.: PaO + linha "      2:FIO2") reanexados
    à linha hospedeira pela linha de base."""
    raw: list[list[dict]] = []
    for b in page_dict["blocks"]:
        if b.get("type") != 0:
            continue
        for l in b["lines"]:
            spans = [s for s in l["spans"] if s["text"]]
            if spans:
                raw.append(spans)

    raw = _merge_same_baseline(raw)
    lines: list[Line] = []
    orphans: list[dict] = []
    for spans in raw:
        real = [s for s in spans if _clean(s["text"]).strip()]
        if not real:
            continue
        sizes = [s["size"] for s in real]
        # Linha composta só por spans pequenos (≤5pt) + espaços → órfãos.
        if max(sizes) <= 5.0 and any(s["size"] <= 5.0 for s in real):
            mixed = [s for s in real if s["size"] > 5.0]
            if not mixed:
                orphans.extend(real)
                continue
        # Linha "      2:FIO2": mistura subscritos com pedaços de texto normal
        # que, na verdade, pertencem à linha de cima (mesma linha visual).
        leading_ws = _clean(spans[0]["text"]) and not _clean(spans[0]["text"]).strip() and len(spans[0]["text"]) > 8
        if leading_ws and any(s["size"] <= 5.0 for s in real):
            orphans.extend(real)
            continue
        lines.append(_make_line(spans, page_no))

    for sp in orphans:
        sb = sp["origin"][1]
        sx = sp["bbox"][0]
        best, best_d = None, 99.0
        for ln in lines:
            d = sb - ln.baseline
            if -9.0 <= d <= 7.0 and ln.x0 - 4 <= sx <= ln.x1 + 60:
                if abs(d) < best_d:
                    best, best_d = ln, abs(d)
        if best is None:
            continue
        best.spans.append(sp)
        best.spans.sort(key=lambda s: s["bbox"][0])
        best.x1 = max(best.x1, sp["bbox"][2])

    lines.sort(key=lambda ln: (round(ln.baseline, 0), ln.x0))
    return lines


def _span_script(span: dict, line: Line) -> str:
    if line.size <= 0 or span["size"] >= line.size * 0.72:
        return ""
    d = span["origin"][1] - line.baseline
    if d > 0.4:
        return "sub"
    if d < -1.2:
        return "sup"
    return "sub" if span["bbox"][3] > line.baseline else "sup"


# ─── Marcadores ───────────────────────────────────────────────────────────────

@dataclass
class Marker:
    list_kind: str        # ul|ol
    wingdings: bool
    color: str
    size: float
    font: str
    ol_type: str = ""
    ol_value: int = 0
    text_x: float = 0.0
    content_start: int = 0   # índice do 1º span de conteúdo


def _detect_marker(line: Line) -> Optional[Marker]:
    spans = line.spans
    for i, s in enumerate(spans):
        t = _clean(s["text"])
        if not t.strip():
            continue
        st = t.lstrip()
        if "Wingdings" in s["font"] or (st[:1] in "\x83■▪"):
            return Marker("ul", True, _hex(s["color"]), s["size"], s["font"],
                          text_x=_next_text_x(spans, i, s), content_start=i + 1)
        if st[:1] == "•" and (len(st.strip()) == 1 or st[1:2] in "\t "):
            rest = st[1:].strip()
            m = Marker("ul", False, _hex(s["color"]), s["size"], s["font"],
                       text_x=_next_text_x(spans, i, s), content_start=i + 1)
            if rest:  # "• texto" no mesmo span
                m.content_start = i
            return m
        mo = _ORDERED_RE.match(st)
        if mo:
            tok = mo.group(1)
            is_alpha = tok.isalpha()
            return Marker("ol", False, _hex(s["color"]), s["size"], s["font"],
                          ol_type="a" if is_alpha else "1",
                          ol_value=(ord(tok) - 96) if is_alpha else int(tok),
                          text_x=_next_text_x(spans, i, s, after=mo.end()),
                          content_start=i)
        return None
    return None


def _next_text_x(spans: list[dict], i: int, marker_span: dict, after: int = -1) -> float:
    if after >= 0:
        # Texto continua no mesmo span após "a.\t" — estima pela largura média.
        t = marker_span["text"]
        w = marker_span["bbox"][2] - marker_span["bbox"][0]
        n = max(len(t), 1)
        return marker_span["bbox"][0] + w * (len(t[:after]) / n) + 3.0
    for s in spans[i + 1:]:
        if _clean(s["text"]).strip():
            return s["bbox"][0]
    return marker_span["bbox"][2]


def _strip_marker_runs(line: Line, marker: Marker) -> list[dict]:
    """Spans de conteúdo (sem o marcador), com o texto do 1º span aparado."""
    spans = [dict(s) for s in line.spans[marker.content_start:]]
    if not spans:
        return []
    t = _clean(spans[0]["text"]).lstrip()
    if marker.list_kind == "ol":
        mo = _ORDERED_RE.match(t)
        if mo:
            t = t[mo.end():]
    elif t.startswith("•"):
        t = t[1:]
    spans[0]["text"] = t
    return spans


# ─── Runs / HTML ──────────────────────────────────────────────────────────────

def _spans_to_runs(spans: list[dict], line: Line) -> list[Run]:
    runs: list[Run] = []
    for s in spans:
        t = _clean(s["text"]).replace("\t", " ")
        if not t:
            continue
        script = _span_script(s, line)
        bold = _is_bold(s) and bool(t.strip())
        italic = _is_italic(s) and bool(t.strip())
        color = ""
        sym = _symbol_text(s, t) if t.strip() else None
        if sym is not None:
            t, bold, italic, script, color = sym, False, False, "", _hex(s["color"])
            if color.lower() in ("#ffffff", "#fefefe"):
                color = ""     # branco só vale sobre fundo (destaque/cabeçalho), herdado do CSS
                RULE_COUNTS["simbolo_branco_sem_span"] += 1
        if not t.strip():
            bold = italic = False
            script = ""
        if runs and runs[-1].bold == bold and runs[-1].italic == italic and runs[-1].script == script                 and runs[-1].color == color:
            runs[-1].text += t
        else:
            runs.append(Run(t, bold, italic, script, color))
    return _normalize_runs(runs)


def _normalize_runs(runs: list[Run]) -> list[Run]:
    out: list[Run] = []
    for r in runs:
        r.text = re.sub(r"[ \t]+", " ", r.text)
        if not r.text:
            continue
        if out and out[-1].bold == r.bold and out[-1].italic == r.italic and out[-1].script == r.script                 and out[-1].color == r.color:
            out[-1].text += r.text
        else:
            out.append(r)
    # Espaços de borda de runs estilizados saem pra fora do estilo.
    if out:
        out[0].text = out[0].text.lstrip()
        out[-1].text = out[-1].text.rstrip()
    return [r for r in out if r.text]


def runs_plain(runs: list[Run]) -> str:
    return "".join(r.text for r in runs).strip()


def _escape(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def runs_to_html(runs: list[Run]) -> str:
    parts: list[str] = []
    for r in runs:
        t = _escape(r.text)
        if r.script:
            t = f"<{r.script}>{t}</{r.script}>"
        if r.italic:
            t = f"<i>{t}</i>"
        if r.bold:
            t = f"<b>{t}</b>"
        t = re.sub(r"([←↑→↓⇐⇒⇑⇓↔])", r'<span class="seta">\1</span>', t)
        if r.color and r.text.strip():
            t = f'<span class="simbolo" style="color: {r.color}">{t}</span>'
        parts.append(t)
    html = "".join(parts)
    return re.sub(r"</b><b>", "", re.sub(r"</i><i>", "", html))


# ─── Hifenização ──────────────────────────────────────────────────────────────

def _keeps_hyphen(fragment: str, next_char: str) -> bool:
    f = _strip_accents(fragment)
    n = _strip_accents(next_char)[:1]
    if fragment.lower() in _PREFIX_ALWAYS:
        return True
    if f in _PREFIX_H_OR_R:
        return n in ("h", "r")
    if f in _PREFIX_B_H_R:
        return n in ("b", "h", "r")
    if f in ("pan", "circum"):
        return n in "aeiouhmn"
    if f == "mal":
        return n in "aeiouhl"
    if f in _PREFIX_VOWEL:
        return n == "h" or n == f[-1:]
    return False


class _HyphenLog:
    def __init__(self, structure: PapersStructure):
        self.s = structure
        # Compostos com hífen vistos no MEIO de linha em todo o livro
        # ("acanthosis-nigricans", "dose-resposta"): se a quebra de linha cai
        # exatamente no hífen deles, o hífen é real e fica.
        self.compounds: set[str] = set()
        self.vocab: set[str] = set()   # palavras inteiras vistas no livro (minúsculas)

    def join(self, prev_runs: list[Run], next_runs: list[Run], page: int) -> bool:
        """Se prev termina em hífen e next começa em minúscula, junta (sem
        espaço) removendo ou mantendo o hífen. Retorna True se tratou."""
        if not prev_runs or not next_runs:
            return False
        last = prev_runs[-1].text.rstrip()
        first = next_runs[0].text.lstrip()
        if not last or not first:
            return False
        hy = last[-1]
        if hy not in "-­‑" or len(last) < 2:
            return False
        if hy == "­":
            # hífen "macio": sempre sai e a linha seguinte cola sem espaço,
            # qualquer que seja o primeiro caractere (maiúscula, minúscula, número).
            prev_runs[-1].text = last[:-1]
            next_runs[0].text = first
            self.s.hyphen_joins.append(f"p.{page}: {last[-12:-1]}-|{first[:10]} → [soft hyphen removido]")
            return True
        if last[-2].isdigit():
            # faixa numérica quebrada no hífen real: "(2016-|2018)" → "(2016-2018)"
            if first[0].isdigit() or first[0] in "(":
                next_runs[0].text = first
                self.s.hyphen_kept.append(f"p.{page}: …{last[-6:]}|{first[:6]} → hífen real mantido, sem espaço [número]")
                return True
            return False
        if not last[-2].isalpha():
            return False
        if first[0] in "-‑" and len(first) > 1 and first[1].isalpha():
            # Convenção tipográfica: quebra num hífen real repete o hífen no
            # começo da linha seguinte ("Lennox-|-Gastaut", "TB-|-HIV").
            frag = re.search(r"([A-Za-zÀ-ÿ]+)[-‑]$", last)
            nxt_r = re.match(r"[-‑]([A-Za-zÀ-ÿ]+)", first)
            next_runs[0].text = first[1:]
            prev_runs[-1].text = last[:-1] + "-"
            self.s.hyphen_kept.append(
                f"p.{page}: {frag.group(1) if frag else ''}-|-{nxt_r.group(1) if nxt_r else ''} → "
                f"{frag.group(1) if frag else ''}-{nxt_r.group(1) if nxt_r else ''} [hífen repetido na linha seguinte]")
            return True
        if not first[0].islower():
            if not (first[0].isupper() or first[0].isdigit() or first[0] == "("):
                return False
            m0 = re.search(r"([A-Za-zÀ-ÿ]+)[-‑]$", last)
            frag0 = m0.group(1) if m0 else ""
            if frag0 in _GAS_PREFIXES and re.match(r"(CO|O|HCO)", first):
                # "Pa-|CO₂" é a quebra de "PaCO₂" (símbolo gasométrico): sem hífen
                prev_runs[-1].text = last[:-1]
                next_runs[0].text = first
                self.s.hyphen_joins.append(f"p.{page}: {frag0}-|{first[:6]} → {frag0}{first[:6]} [símbolo gasométrico]")
            elif first[0].isupper() and f"{frag0}{(re.match(r'[A-Za-zÀ-ÿ]+', first) or [''])[0]}".lower() in self.vocab:
                # palavra em CAIXA ALTA quebrada ("ESTABILIDA-|DE"): a junção existe no livro
                prev_runs[-1].text = last[:-1]
                next_runs[0].text = first
                self.s.hyphen_joins.append(f"p.{page}: {frag0}-|{first[:8]} → junção sem hífen [caixa alta, palavra existe no livro]")
            else:
                # hífen real antes de maiúscula/número ("anti-|HIV"): fica, sem espaço
                next_runs[0].text = first
                self.s.hyphen_kept.append(f"p.{page}: {frag0}-|{first[:8]} → hífen real mantido, sem espaço [maiúscula/número]")
            return True
        m = re.search(r"([A-Za-zÀ-ÿ]+)[-­‑]$", last)
        fragment = m.group(1) if m else ""
        nxt = re.match(r"[A-Za-zÀ-ÿ]+", first)
        nxt_word = nxt.group(0) if nxt else first[:10]
        compound = f"{fragment}-{nxt_word}".lower() in self.compounds
        url = _is_url_token(_last_token(prev_runs))
        # "index-|for-age": a linha seguinte começa com outro composto → o
        # hífen da quebra faz parte de uma cadeia de compostos.
        # Só vale se a junção não existe como palavra no livro e há evidência
        # do composto: o fragmento existe solto, ou a cadeia seguinte
        # ("for-age") aparece inteira em outro ponto ("BMI-for-age").
        # "de-|ve-se" → "deve" existe no livro → junta.
        chain = re.match(r"([A-Za-zÀ-ÿ]+-[A-Za-zÀ-ÿ]+)", first)
        chained = bool(chain) and f"{fragment}{nxt_word}".lower() not in self.vocab             and nxt_word.lower() in self.vocab             and (fragment.lower() in self.vocab or chain.group(1).lower() in self.compounds)
        # Prefixo só mantém o hífen se a forma junta não existir no livro
        # ("pré-|via" → "prévia" existe → junta).
        prefix = _keeps_hyphen(fragment, first[0]) and f"{fragment}{nxt_word}".lower() not in self.vocab
        keep = hy != "­" and (url or compound or chained or prefix)
        if keep:
            prev_runs[-1].text = last[:-1] + "-"
            reason = ("URL" if url else "composto visto no livro" if compound
                      else "composto encadeado" if chained else "prefixo")
            self.s.hyphen_kept.append(f"p.{page}: {fragment}-|{nxt_word} → {fragment}-{nxt_word} [{reason}]")
        else:
            prev_runs[-1].text = last[:-1]
            self.s.hyphen_joins.append(f"p.{page}: {fragment}-|{nxt_word} → {fragment}{nxt_word}")
        next_runs[0].text = first
        return True


_EDGE_TEXT_RE = re.compile(r"^(Fontes?\s*:|Fig(ura)?\.?\s+\d+\.\d+|Quadro\s+\d+\.\d+)")

_GAS_PREFIXES = {"Pa", "Pv", "Sp", "Sa", "Sv", "Fi"}

_URL_RE = re.compile(r"(https?://|www\.)", re.I)


def _last_token(runs: list[Run]) -> str:
    text = "".join(r.text for r in runs[-3:]).rstrip()
    return text.rsplit(None, 1)[-1] if text else ""


def _is_url_token(token: str) -> bool:
    return bool(_URL_RE.search(token))


def _url_continues(target: list[Run], new: list[Run]) -> bool:
    """URL quebrada no fim da linha (após "/", ".", "-", "=", "?"...):
    a próxima linha continua a URL e não leva espaço."""
    tok = _last_token(target)
    nxt = new[0].text.lstrip()
    if not _is_url_token(tok) or not nxt:
        return False
    return tok[-1] in "/.-_=?&#%~" and tok[-1] != "." or (tok[-1] == "." and nxt[:1].islower())         or (nxt[:1].islower() and "/" in tok and not tok.endswith((".", ",", ";")))


def _append_runs(target: list[Run], new: list[Run], hy: _HyphenLog, page: int) -> None:
    if not new:
        return
    new = [Run(r.text, r.bold, r.italic, r.script, r.color) for r in new]
    if target and not hy.join(target, new, page):
        # Subscrito colado (PaO|2) e URL quebrada não levam espaço; demais linhas sim.
        if not (new[0].script and not target[-1].script) and not _url_continues(target, new):
            target.append(Run(" "))
    target.extend(new)
    merged = _normalize_runs(target)
    target[:] = merged


# ─── Regiões de figura/quadro ─────────────────────────────────────────────────

@dataclass
class Region:
    kind: str            # Figura|Quadro|Tabela|"" (sem legenda)
    label: str
    title_lines: list[Line]
    rect: list[float]    # x0,y0,x1,y1
    fonte_lines: list[Line]
    continua: bool
    open_end: bool       # região vai até o fim da página (continua na próxima)
    continued: bool      # começou na página anterior
    dpi: int = 0         # >0: força a resolução da rasterização
    title_in_image: bool = False   # título dentro da moldura da figura → já está na imagem
    label_in_image: bool = False   # rótulo "Figura X.Y" também dentro da moldura
    order_y: Optional[float] = None  # figura lateral: posição de leitura (antes do texto ao lado)
    alt: str = ""        # texto alternativo (fórmulas, quadros rasterizados)
    mask: list = field(default_factory=list)   # retângulos (pt) pintados de branco na imagem (resto de "Fonte:" na mesma faixa)


# ─── Fluxo (parágrafos, listas, caixas, títulos) ─────────────────────────────

class FlowBuilder:
    def __init__(self, structure: PapersStructure, on_chapter: Callable[[PapersChapter], None], spec: dict):
        self.s = structure
        self.on_chapter = on_chapter
        self.spec = spec
        self.hy = _HyphenLog(structure)
        self.chapter: Optional[PapersChapter] = None
        self.chapter_count = 0
        self.toc_counter = 0
        self.box: Optional[PapersBlock] = None
        self.box_rect_key: Optional[tuple] = None
        self.box_last_page = 0
        self.box_touch_bottom = False
        self.current: Optional[PapersBlock] = None   # bloco de texto aberto (para/li)
        self.current_line: Optional[Line] = None
        self.current_x = 0.0                         # x de continuação esperado
        self.open_items: list[tuple[PapersBlock, float]] = []  # (li, x do marcador) por profundidade
        self.heading_open: Optional[PapersBlock] = None
        self.heading_line: Optional[Line] = None
        self.after_chapter_heading = False
        # Estilos observados (cor/tamanho/fonte) — moda por categoria
        self.obs: dict[str, Counter] = {}

    # — estilos —
    def _obs(self, key: str, value) -> None:
        self.obs.setdefault(key, Counter())[value] += 1

    # — capítulos —
    def _target(self) -> list[PapersBlock]:
        if self.box is not None:
            return self.box.children
        if self.chapter is None:
            self._new_chapter("Início", is_front=True, page=0)
        return self.chapter.blocks

    def _new_chapter(self, title: str, is_front: bool, page: int) -> None:
        self.close_all()
        self._flush_chapter()
        self.chapter_count += 1
        self.chapter = PapersChapter(
            index=self.chapter_count, title=title,
            filename=f"ch{self.chapter_count:03d}.xhtml",
            blocks=[], toc=[], first_page=page, last_page=page, is_front=is_front,
        )

    def _flush_chapter(self) -> None:
        if self.chapter is None:
            return
        ch = self.chapter
        self.chapter = None
        if not ch.blocks:
            return
        ch.toc = []
        for b in ch.blocks:
            if b.kind == "heading":
                plain = runs_plain(b.runs)
                ch.toc.append((b.level, f"{b.number}{'.' if b.level == 1 else ''} {plain}".strip() if b.number else plain, b.toc_id))
            elif b.kind == "anchor":
                ch.toc.append((1, ch.title, b.toc_id))
        if ch.toc and not ch.is_front and ch.toc[0][0] == 1:
            ch.title = ch.toc[0][1]
        self.s.chapters.append({
            "index": ch.index, "title": ch.title, "filename": ch.filename,
            "toc": ch.toc, "first_page": ch.first_page, "last_page": ch.last_page,
            "is_front": ch.is_front,
        })
        self.on_chapter(ch)
        logger.info("papers_chapter_done", chapter=ch.index, title=ch.title,
                    pages=f"{ch.first_page}-{ch.last_page}", blocks=len(ch.blocks), rss_mb=round(_rss_mb(), 1))

    def finish(self) -> None:
        self.close_all()
        self._flush_chapter()

    # — fechamento de estruturas —
    def close_text(self) -> None:
        self.current = None
        self.current_line = None

    def close_lists(self) -> None:
        self.open_items = []
        self.close_text()

    def close_box(self) -> None:
        self.close_lists()
        self.box = None
        self.box_rect_key = None

    def close_all(self) -> None:
        self.close_heading()
        self.close_box()

    def close_heading(self) -> None:
        self.heading_open = None
        self.heading_line = None

    # — caixas —
    def enter_box(self, rect_key: Optional[tuple], label: str, fill: str, label_color: str, page: int, at_top: bool) -> None:
        if rect_key == self.box_rect_key and self.box is not None:
            return
        if rect_key is None:
            if self.box is not None:
                self.close_box()
            return
        # Caixa sem rótulo no topo da página, logo depois de uma caixa que
        # encostava no rodapé da página anterior → continuação da mesma caixa.
        if (not label and self.box is not None and at_top and self.box_touch_bottom
                and page == self.box_last_page + 1):
            self.box_rect_key = rect_key
            return
        self.close_heading()
        self.close_box()
        blk = PapersBlock(kind="box", label=label, page=page)
        self._target().append(blk)
        self.box = blk
        self.box_rect_key = rect_key
        if fill:
            self._obs("box_fill", fill)
        if label_color:
            self._obs("box_label_color", label_color)
        kind = label if (not label or label in _BOX_LABELS) else "título próprio"
        self.s.stats[f"caixa:{kind or 'sem rótulo'}"] += 1
        self.s.events.append((f"caixa:{kind or 'sem rótulo'}", page, label))

    # — páginas —
    def page_started(self, page: int) -> None:
        if self.chapter is not None:
            self.chapter.last_page = page

    # — linhas —
    def add_heading(self, line: Line, level: int, number: str, page: int) -> None:
        first = line.first_real()
        num_span = first
        rest_spans = [dict(s) for s in line.spans]
        # remove o número do 1º span de texto
        for s in rest_spans:
            t = _clean(s["text"])
            if t.strip():
                stripped = t.lstrip()
                if stripped.startswith(number):
                    s["text"] = stripped[len(number):].lstrip(". \t")
                break
        runs = _spans_to_runs(rest_spans, line)
        for r in runs:
            r.bold = False  # o peso vem do CSS do nível (lido do PDF)
        text_span = next((s for s in line.spans if _clean(s["text"]).strip() and s is not num_span), num_span)
        self._obs(f"h{level}_num_color", _hex(num_span["color"]))
        self._obs(f"h{level}_text_color", _hex(text_span["color"]))
        self._obs(f"h{level}_size", round(num_span["size"], 1))
        self._obs(f"h{level}_num_font", num_span["font"])
        self._obs(f"h{level}_text_font", text_span["font"])

        if level == 1:
            title = f"{number}. {runs_plain(runs)}"
            self._new_chapter(title, is_front=False, page=page)
        else:
            self.close_box()
            self.close_lists()
            self._target()  # garante capítulo aberto (intervalo de teste começando no nível 2+)
        self.toc_counter += 1
        blk = PapersBlock(kind="heading", runs=runs, level=level, number=number,
                          toc_id=f"toc{self.toc_counter}", page=page)
        self.chapter.blocks.append(blk)
        self.heading_open = blk
        self.heading_line = line
        self.after_chapter_heading = level == 1
        self.s.stats[f"titulo_n{level}"] += 1
        self.s.events.append((f"titulo_n{level}", page, number))

    def add_unnumbered_chapter(self, line: Line, page: int, is_front: bool) -> None:
        runs = _spans_to_runs(line.spans, line)
        for r in runs:
            r.bold = False
        title = runs_plain(runs)
        self._new_chapter(title.capitalize() if is_front else title, is_front=is_front, page=page)
        self.toc_counter += 1
        blk = PapersBlock(kind="heading", runs=runs, level=1, number="",
                          toc_id=f"toc{self.toc_counter}", page=page)
        self.chapter.blocks.append(blk)
        self.heading_open = blk
        self.heading_line = line
        self.after_chapter_heading = True
        s0 = line.first_real()
        self._obs("h1u_color", _hex(s0["color"]))
        self._obs("h1u_size", round(s0["size"], 1))

    def continue_heading(self, line: Line) -> bool:
        h, hl = self.heading_open, self.heading_line
        if h is None or hl is None:
            return False
        s0 = line.first_real()
        if not s0 or not _is_baloo(s0) or abs(s0["size"] - hl.first_real()["size"]) > 1.2:
            return False
        if line.page != hl.page or line.baseline - hl.baseline > s0["size"] * 1.9:
            return False
        runs = _spans_to_runs(line.spans, line)
        for r in runs:
            r.bold = False
        _append_runs(h.runs, runs, self.hy, line.page)  # mesma hifenização do texto corrido
        self.heading_line = line
        return True

    def add_subtitle(self, line: Line, page: int) -> None:
        runs = _spans_to_runs(line.spans, line)
        for r in runs:
            r.bold = False
        self.chapter.blocks.append(PapersBlock(kind="subtitle", runs=runs, page=page))
        s0 = line.first_real()
        self._obs("subtitle_color", _hex(s0["color"]))
        self._obs("subtitle_size", round(s0["size"], 1))

    def add_line(self, line: Line, col_left: float, page: int, first_on_page: bool) -> None:
        self.after_chapter_heading = False
        self.close_heading()
        marker = _detect_marker(line)
        if marker:
            self._add_item(line, marker, col_left, page)
            return
        runs = _spans_to_runs(line.spans, line)
        if not runs:
            return
        # Continuação de item de lista aberto: linha sem marcador recuada
        # além do marcador do item (o texto do item, ou uma linha ainda mais
        # recuada como "(ou SpO2:FIO2 ...)", pertence ao item).
        for depth in range(len(self.open_items) - 1, -1, -1):
            li, mx = self.open_items[depth]
            if line.x0 - col_left >= mx + 3.0 and self._gap_ok(line, first_on_page):
                del self.open_items[depth + 1:]
                _append_runs(li.runs, runs, self.hy, page)
                self.current, self.current_line = li, line
                return
        # Continuação de parágrafo aberto (na virada de página, só se o
        # parágrafo anterior não terminou em pontuação final).
        cur = self.current
        if cur is not None and cur.kind == "para" and self._is_bold_title(cur, line, runs):
            # título em negrito de uma linha (ex.: "Tempo de compensação", p.466)
            # não absorve o texto normal que vem logo abaixo.
            cur.kind = "titulo_bold"
            self.s.stats["titulo_negrito_separado"] += 1
            cur = None
        if cur is not None and cur.kind == "para" and abs((line.x0 - col_left) - self.current_x) <= 3.2 \
                and self._gap_ok(line, first_on_page) and not self._ref_break(line, runs, first_on_page) \
                and not self._box_para_break(line, cur, first_on_page) \
                and not (first_on_page and runs_plain(cur.runs)[-1:] in (".", ":", ";", "!", "?")):
            _append_runs(cur.runs, runs, self.hy, page)
            self.current_line = line
            return
        # Novo parágrafo
        self.close_lists()
        s0 = line.first_real()
        kind = "para"
        if s0 and _is_baloo(s0) and _is_bold(s0):
            kind = "subhead"
            self._obs("subhead_color", _hex(s0["color"]))
            self._obs("subhead_size", round(s0["size"], 1))
        blk = PapersBlock(kind=kind, runs=runs, page=page)
        self._target().append(blk)
        self.current, self.current_line, self.current_x = blk, line, line.x0 - col_left
        self._first_line = line
        if kind == "para":
            self._obs("body_size", line.size)

    def _is_bold_title(self, cur: PapersBlock, line: Line, runs: list[Run]) -> bool:
        """`cur` é um parágrafo de UMA linha inteira em negrito, curto e sem
        pontuação final, e `line` (próxima) começa em peso normal."""
        if self.current_line is None or self.in_refs_guard():
            return False
        if not cur.runs or not all(r.bold for r in cur.runs if r.text.strip()):
            return False
        txt = runs_plain(cur.runs).strip()
        if not (3 <= len(txt) <= 60) or txt[-1] in ".:;,!?)" or line.page != self.current_line.page:
            return False
        if abs(line.size - self.current_line.size) > 0.6 or abs(line.x0 - self.current_line.x0) > 3.2:
            return False
        first = next((r for r in runs if r.text.strip()), None)
        # a linha corrente tem de ser a única do parágrafo (mesma baseline do início)
        return first is not None and not first.bold and self._single_line(cur)

    def in_refs_guard(self) -> bool:
        return self._in_references()

    def _single_line(self, cur: PapersBlock) -> bool:
        return self.current_line is getattr(self, "_first_line", None)

    def _box_para_break(self, line: Line, cur: PapersBlock, first_on_page: bool) -> bool:
        """Dentro de caixa: parágrafo que terminou em ponto final e cuja próxima
        linha vem com espaçamento maior que o entrelinha normal (≈1,41×; aqui
        > 1,55×) é outro parágrafo (p.466: "...em HORAS." / "A resposta renal...")."""
        prev = self.current_line
        if self.box is None or prev is None or first_on_page or line.page != prev.page:
            return False
        if runs_plain(cur.runs)[-1:] not in (".", "!", "?"):
            return False
        if line.baseline - prev.baseline > 1.55 * line.size:
            self.s.stats["caixa_paragrafo_separado_por_espaco"] += 1
            return True
        return False

    def _in_references(self) -> bool:
        return self.chapter is not None and self.chapter.title.strip().upper() in ("REFERÊNCIAS", "REFERENCIAS")

    def _ref_break(self, line: Line, runs: list[Run], first_on_page: bool) -> bool:
        """Na seção Referências cada entrada é 1 parágrafo: quebra pelo espaço
        vertical (> 1,3 × altura da linha) ou pelo início de entrada
        (SOBRENOME EM MAIÚSCULAS seguido de "," ou ".") quando a entrada
        anterior já terminou em ponto."""
        if not self._in_references() or self.current is None or self.current_line is None:
            return False
        prev = self.current_line
        if not first_on_page and line.page == prev.page:
            if line.baseline - prev.baseline > 1.3 * (line.size * 1.2):
                self.s.stats["referencia_quebra_gap"] += 1
                return True
        txt = "".join(r.text for r in runs).lstrip()
        if _REF_START_RE.match(txt) and runs_plain(self.current.runs)[-1:] in (".", ")", "]"):
            self.s.stats["referencia_quebra_sobrenome"] += 1
            return True
        return False

    def _gap_ok(self, line: Line, first_on_page: bool) -> bool:
        prev = self.current_line
        if prev is None:
            return False
        if first_on_page or line.page != prev.page:
            return True
        dy = line.baseline - prev.baseline
        return 0 < dy <= max(line.size, prev.size) * 1.75

    def _add_item(self, line: Line, marker: Marker, col_left: float, page: int) -> None:
        depth = max(0, min(4, round((line.x0 - col_left) / _INDENT_STEP)))
        bullet_class = ""
        if marker.list_kind == "ul":
            bullet_class = "b4" if marker.wingdings else f"b{min(depth, 2) + 1}"
            self._obs(f"{bullet_class}_color", marker.color)
            self._obs(f"{bullet_class}_size", round(marker.size, 1))
        content = _strip_marker_runs(line, marker)
        runs = _spans_to_runs(content, line)
        li = PapersBlock(kind="li", runs=runs, level=depth, list_kind=marker.list_kind,
                         bullet_class=bullet_class, ol_type=marker.ol_type,
                         ol_value=marker.ol_value, page=page)
        # Itens abertos mais profundos ou no mesmo nível são fechados.
        while self.open_items and self.open_items[-1][0].level >= depth:
            self.open_items.pop()
        self.open_items.append((li, line.x0 - col_left))
        self._target().append(li)
        self.current, self.current_line = li, line
        self.s.stats[f"lista:{bullet_class or 'ol-' + marker.ol_type}"] += 1


# ─── Página ───────────────────────────────────────────────────────────────────

def _two_column_lists(lines: list[Line], col_left: float, col_x1: float) -> int:
    """Listas em duas colunas lado a lado (p.230, 245...): marcadores da
    direita (x além de ~38% da coluna de texto) com um marcador da esquerda na
    mesma linha de base. Reordena a leitura — coluna esquerda inteira, depois
    a direita — e mede o recuo de cada coluna relativo ao x-base da própria
    coluna (`col_shift`). Retorna o nº de faixas de 2 colunas encontradas."""
    width = max(col_x1 - col_left, 100.0)
    mid = col_left + 0.38 * width
    marked = [(ln, _detect_marker(ln)) for ln in lines]
    left_marks = [ln for ln, m in marked if m and ln.x0 < mid]
    right_marks = sorted((ln for ln, m in marked if m and ln.x0 >= mid), key=lambda l: l.baseline)
    used: set[int] = set()
    bands = 0
    for r0 in right_marks:
        if id(r0) in used:
            continue
        if not any(abs(l.baseline - r0.baseline) <= 2.5 and l.x1 < r0.x0 - 2 for l in left_marks):
            continue
        xr = r0.x0
        # linhas da coluna direita: x0 >= xr-1.5 (inclui continuações), contíguas
        right = [r0]
        last = r0
        for l in sorted((l for l in lines if l.x0 >= xr - 1.5 and l.x0 >= mid and l.baseline > r0.baseline
                         and id(l) not in used), key=lambda l: l.baseline):
            if l.baseline - last.baseline > max(l.size, last.size) * 1.9:
                break
            right.append(l)
            last = l
        top, bottom = r0.baseline - 1.0, last.baseline + 1.0
        rid = {id(l) for l in right}
        left = [l for l in lines if id(l) not in rid and top <= l.baseline <= bottom
                and l.x0 < mid and l.x1 <= xr - 3]
        if not left:
            continue
        # A coluna esquerda pode ser mais longa que a direita (p.245).
        lb_min = min([l.x0 for l in left if _detect_marker(l)] or [mid])
        more = True
        while more:
            more = False
            lastl = max(left, key=lambda l: l.baseline)
            for l in lines:
                if (l not in left and id(l) not in rid and l.x0 < mid and l.x1 <= xr - 3
                        and 0 < l.baseline - lastl.baseline <= max(l.size, lastl.size) * 1.9
                        and (l.x0 >= lb_min - 1.5 if _detect_marker(l) else l.x0 >= lb_min + 3)
                        and not _is_baloo(l.first_real() or {"font": ""})):
                    left.append(l)
                    bottom = max(bottom, l.baseline + 1.0)
                    more = True
                    break
        left_bullets = [l.x0 for l in left if _detect_marker(l)]
        right_bullets = [l.x0 for l in right if _detect_marker(l)]
        if not left_bullets or not right_bullets:
            continue
        shift = min(right_bullets) - min(left_bullets)
        for l in left:
            l.sort_key = l.baseline
        for l in right:
            l.col_shift = shift
            l.sort_key = bottom + 0.5 + (l.baseline - top) * 1e-3
            used.add(id(l))
        bands += 1
    return bands


def _is_box_label(line: Line) -> bool:
    """Rótulo de caixa: um dos 6 tipos conhecidos, ou título próprio da caixa
    ("PLANO A – ZINCO") — linha curta, em negrito, toda em maiúsculas e com
    cor diferente do texto corrido."""
    s0 = line.first_real()
    if s0 is None or not _is_bold(s0):
        return False
    t = line.text
    if t in _BOX_LABELS:
        return True
    return (len(t) <= 60 and t == t.upper() and sum(c.isalpha() for c in t) >= 4
            and _hex(s0["color"]) != "#231f20" and not _HEADING_RE.match(t) and _detect_marker(line) is None)


def _rect_tuple(r) -> tuple:
    return (round(r[0], 1), round(r[1], 1), round(r[2], 1), round(r[3], 1))


def _is_peach(fill) -> bool:
    if not fill or len(fill) < 3:
        return False
    r, g, b = fill[:3]
    return r > 0.93 and 0.74 <= g <= 0.93 and 0.45 <= b <= 0.78


def _cluster_coords(values: list[float], tol: float = 2.5) -> list[float]:
    """Agrupa coordenadas próximas (bordas de células) numa grade única."""
    out: list[float] = []
    for v in sorted(values):
        if out and v - out[-1] <= tol:
            continue
        out.append(v)
    return out


def _save_optimized(pix, path: str, fmt: str) -> None:
    """Grava o pixmap RGB direto em disco: JPEG (foto) ou PNG quantizado
    para 256 cores (vetorial/tabela). Objetos liberados ao sair."""
    from PIL import Image
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    try:
        if fmt == "jpg":
            img.save(path, "JPEG", quality=_JPEG_QUALITY, optimize=True, progressive=True)
        else:
            q = img.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
            q.save(path, "PNG", optimize=True)
            q.close()
    finally:
        img.close()


def _fill_hex(fill) -> str:
    return "#%02x%02x%02x" % tuple(int(round(c * 255)) for c in fill[:3])


def _inside(line: Line, rect, tol: float = 1.5) -> bool:
    cx = (line.x0 + min(line.x1, line.x0 + 40)) / 2
    cy = (line.y0 + line.y1) / 2
    return rect[0] - tol <= cx <= rect[2] + tol and rect[1] - tol <= cy <= rect[3] + tol


class PageAnalyzer:
    def __init__(self, doc, structure: PapersStructure, spec: dict, images_dir: str):
        self.doc = doc
        self.s = structure
        self.spec = spec
        self.images_dir = images_dir
        self.header_res = [re.compile(p, re.I) for p in spec["running_header_patterns"]]
        self.col_left_learned: dict[tuple, float] = {}
        self.open_region: Optional[dict] = None   # região que continua na próxima página
        self.img_counter = 0
        self.render_images = True
        self._spread: Optional[dict] = None     # figura em página dupla: metade esquerda pendente

    # — limpeza —
    def _is_running_header(self, line: Line, tb) -> bool:
        if line.y1 > tb.y0 + _HEADER_ZONE:
            return False
        t = line.text
        if any(r.search(t) for r in self.header_res):
            return True
        s0 = line.first_real()
        return bool(s0 and _is_baloo(s0) and abs(s0["size"] - 10) <= 1.0 and "•" in t)

    def _anotacoes_rect(self, drawings, tb, lines: list[Line]):
        # Retângulo só com contorno, estreito, com o rótulo "ANOTAÇÕES" no
        # topo. Altura mínima baixa: em páginas com quadro de largura total
        # embaixo (ex.: p.412) a coluna é bem mais curta.
        labels = [ln for ln in lines if ln.text == "ANOTAÇÕES"]
        for d in drawings:
            r = d["rect"]
            if d.get("fill") is None and d.get("color") and r.height > 120 and 90 < r.width < 200:
                if r.x0 >= tb.x0 - 25 and r.x1 <= tb.x1 + 25 and any(_inside(l, r, 2) for l in labels):
                    return r
        return None

    def _full_anotacoes(self, drawings, lines, tb) -> bool:
        has_big = any(d.get("fill") is None and d.get("color") and d["rect"].height > 300 and d["rect"].width > 300
                      and d["rect"].width < 520 for d in drawings)
        texts = [l.text for l in lines if not self._is_running_header(l, tb)]
        return has_big and texts == ["ANOTAÇÕES"]

    # — regiões (figuras/quadros) —
    def _regions(self, page, lines: list[Line], drawings, body_top: float, body_bottom: float,
                 col_x0: float, col_x1: float, page_no: int) -> tuple[list[Region], set[int]]:
        consumed: set[int] = set()
        regions: list[Region] = []
        n = len(lines)

        graphics = [d["rect"] for d in drawings if d["rect"].width < 470 and d["rect"].height < 600]
        graphics += [fitz.Rect(im["bbox"]) for im in page.get_image_info()
                     if page.trimbox.intersects(fitz.Rect(im["bbox"]))]
        # Caixas de destaque com rótulo (ATENÇÃO, "PLANO A – ZINCO"...) não são
        # parte de figura: uma "Legenda:"/"Fonte:" logo abaixo não pode
        # engoli-las ao agrupar desenhos (p.353, p.412).
        labeled_boxes = [d["rect"] for d in drawings if _is_peach(d.get("fill")) and d["rect"].width > 150
                         and any(_inside(ln, d["rect"], 1.0) and _is_box_label(ln) for ln in lines)]
        orphan_graphics = [r for r in graphics if not any(b.contains(r) for b in labeled_boxes)]

        def is_end_line(ln: Line) -> bool:
            return ln.size <= 7.2 and ln.text.startswith(_REGION_END_PREFIXES)

        def fonte_block(start: int) -> list[int]:
            # "Legenda: ..." + "Fonte: ..." (várias linhas pequenas seguidas). Em
            # figura lateral (p.202) linhas da coluna de texto ao lado, mais à
            # esquerda, se intercalam por y: são puladas, não encerram o bloco.
            idx = [start]
            base_x = lines[start].x0
            for j in range(start + 1, n):
                lj = lines[j]
                last = lines[idx[-1]]
                if lj.baseline - last.baseline >= 30:
                    break
                ok = lj.size <= 7.2 and (
                    lj.baseline - last.baseline < 12
                    or (is_end_line(lj) and lj.baseline - last.baseline < 30))
                if ok and (lj.x0 >= base_x - 12 or is_end_line(lj)):
                    idx.append(j)
                elif lj.x0 < base_x - 12 and lj.baseline - last.baseline < 30:
                    continue   # coluna da esquerda, outra estrutura
                else:
                    break
            return idx

        def find_end(from_y: float) -> tuple[Optional[int], Optional[int]]:
            for j in range(n):
                if j in consumed or lines[j].y0 < from_y:
                    continue
                t = lines[j].text
                if is_end_line(lines[j]):
                    return j, None
                if t in _CONTINUA[:1]:
                    return None, j
                if _CAPTION_RE.match(t):
                    return None, None
            return None, None

        def cluster_bottom(top: float) -> float:
            bottom = top
            changed = True
            while changed:
                changed = False
                for r in graphics:
                    if r.y0 >= top - 4 and r.y0 <= bottom + 14 and r.y1 > bottom:
                        bottom = r.y1
                        changed = True
            return bottom

        def make(kind, label, title_idx, top, start_y):
            fj, cj = find_end(start_y)
            fonte_idx = fonte_block(fj) if fj is not None else []
            open_end = False
            if fj is not None:
                bottom = lines[fj].y0 - 1.5
            elif cj is not None:
                bottom = lines[cj].y0 - 1.5
                open_end = True
            else:
                # Sem "Fonte:"/"Legenda:" nesta página: a região vai até onde
                # os desenhos/imagens agrupados terminam; só continua na
                # próxima página se encostar no fim da área de texto.
                if cluster_bottom(top) - top < 12:
                    # Legenda órfã no pé da página, sem nenhum desenho abaixo
                    # (p.136 "Figura 6.3"): a figura está na próxima página.
                    for k in title_idx:
                        consumed.add(k)
                    return None
                bottom = cluster_bottom(top) + 1.0
                open_end = bottom >= body_bottom - 25
                if open_end:
                    # a base da moldura pode passar da área de texto por poucos pt (Fig. 15.6, p.382: 660 × 654,7)
                    bottom = min(max(body_bottom, bottom), body_bottom + 12)
            # Desenhos/imagens da região podem passar das bordas da coluna.
            x0, x1 = col_x0, col_x1
            for r in graphics:
                if r.y0 >= top - 2 and r.y1 <= bottom + 2:
                    x0, x1 = min(x0, r.x0), max(x1, r.x1)
            # União de bbox da figura: moldura/elemento que atravessa o topo ou
            # o rodapé do recorte entra inteiro (p.136 e 299: título dentro da
            # moldura; p.212: último balão encostado na "Fonte:").
            in_frame = False
            label_in = False
            if title_idx:
                tcy = [(lines[k].y0 + lines[k].y1) / 2 for k in title_idx]
                # (moldura pode passar da página — p.136 vai até a seta na margem)
                frames = [d["rect"] for d in drawings if d["rect"].height > 40 and d["rect"].width > 60
                          and d["rect"].width <= 900 and d["rect"].y0 < top - 1
                          and d["rect"].y0 >= top - 60 and all(d["rect"].y0 - 6 <= c <= d["rect"].y1 for c in tcy)
                          and d["rect"].x1 > col_x0 and d["rect"].x0 < col_x1
                          and not (d["rect"].x0 <= page.trimbox.x0 + 10 and d["rect"].x1 >= page.trimbox.x1 - 10)]
                if frames:
                    fr = min(frames, key=lambda r: r.y0)
                    top = min(fr.y0, min(lines[k].y0 for k in title_idx)) - 1.0
                    x0, x1 = min(x0, fr.x0 - 1), max(x1, fr.x1 + 1)
                    in_frame = True
                    self.s.stats["fig_moldura_com_titulo_na_imagem"] += 1
                    lbl = next((l for l in lines if l.text == label and fr.y0 <= (l.y0 + l.y1) / 2 <= fr.y1), None)
                    label_in = lbl is not None
            # Elemento que atravessa o TOPO por poucos pontos (p.319, Fig. 12.20: as
            # cabeças dos bebês passam da moldura) entra inteiro, sem invadir o título.
            if not in_frame:
                t_floor = max([lines[k].y1 for k in title_idx] or [top - 30])
                for r in graphics:
                    if (r.y0 < top - 0.3 and r.y1 > top + 1.5 and r.y0 >= max(top - 30, t_floor - 0.5)
                            and r.x1 > x0 and r.x0 < x1 and r.height < 200):
                        top = min(top, r.y0 - 0.5)
                        self.s.stats["fig_topo_estendido_forma"] += 1
            # Uma passada só (sem encadear): elemento que atravessa a linha de corte
            # por poucos pontos (balão encostado na "Fonte:", p.212) entra inteiro.
            base_bottom = bottom
            legend_bottom = -1.0
            for r in orphan_graphics:
                if (top <= r.y0 < base_bottom - 1 and base_bottom < r.y1 <= base_bottom + 3.5 and r.x1 > x0 and r.x0 < x1
                        and r.height < 120 and r.width < 0.8 * (col_x1 - col_x0)):
                    if r.y1 + 0.5 > bottom:
                        self.s.stats["fig_rodape_estendido_forma"] += 1
                    bottom = max(bottom, r.y1 + 0.5)
                    x0, x1 = min(x0, r.x0), max(x1, r.x1)
            if fj is not None:
                # Legenda de escala/ícones logo abaixo do desenho (p.349: "Maior
                # incômodo imaginável" em 2 linhas): linhas pequenas e centradas
                # coladas no rodapé entram na imagem.
                skip_ids = set(title_idx) | set(fonte_idx)
                for _ in range(3):
                    cand = [k for k, l in enumerate(lines)
                            if k not in consumed and k not in skip_ids and l.size <= 9.5
                            and bottom - 6 <= l.y0 <= bottom + 4 and l.y1 > bottom and l.y1 < lines[fj].y0 + 6
                            and l.x0 >= x0 - 4 and l.x1 <= x1 + 4 and _detect_marker(l) is None
                            and not (l.first_real() and _is_baloo(l.first_real()) and l.size >= 10.5)]
                    if not cand:
                        break
                    bottom = max(lines[k].y1 for k in cand)
                    legend_bottom = bottom
                    self.s.stats["fig_rodape_estendido_texto"] += 1
            # Figura lateral (p.202, Fig. 8.13): texto corrido ao lado da moldura
            # fica no fluxo; só o que está dentro do x da figura é consumido.
            gfx = [r for r in graphics if r.y0 >= top - 18 and r.y1 <= bottom + 4 and r.width > 8]
            side_only = False
            side_key = None
            if gfx and fj is not None:
                gx0, gx1 = min(r.x0 for r in gfx), max(r.x1 for r in gfx)
                skip_ids = set(title_idx) | set(fonte_idx)
                side = [l for k, l in enumerate(lines) if k not in consumed and k not in skip_ids
                        and top - 18 <= l.baseline <= bottom and l.x1 <= gx0 + 2
                        and (l.y0 + l.y1) / 2 >= top - 4]
                if side and gx0 > col_x0 + 0.3 * (col_x1 - col_x0) and not in_frame:
                    x0, x1 = gx0 - 1, gx1 + 1
                    side_only = True
                    self.s.stats["fig_lateral"] += 1
                    side_key = min(l.baseline for l in side) - 6
            # Recorte limpo: nenhum pedaço do rótulo "Figura X.Y" (a descendente do
            # "g" virava um "⌣" no topo) nem da linha "Fonte:" (p.349, duplicada)
            # fica dentro da imagem. Topo logo abaixo do rótulo, base logo acima
            # do "Fonte:", com margem de 0,5–1 pt. Rótulo DENTRO da moldura
            # (título na imagem, p.136) é intencional e não é cortado.
            for ln in lines:
                if not _EDGE_TEXT_RE.match(ln.text):
                    continue
                if in_frame and label_in and ln.text == label:
                    continue
                if not (ln.y1 > top + 0.2 and ln.y0 < bottom - 0.2 and ln.x1 > x0 and ln.x0 < x1):
                    continue
                if (ln.y0 + ln.y1) / 2 < (top + bottom) / 2:
                    if ln.y1 + 1.0 < bottom - 8:
                        top = max(top, ln.y1 + 1.0)
                        self.s.stats["fig_recorte_topo_abaixo_do_rotulo"] += 1
                else:
                    cut = max(ln.baseline - 0.75 * ln.size - 0.5, legend_bottom + 0.3)   # legenda da escala fica inteira
                    for _ in range(2):
                        # forma que atravessa a linha de corte (balão encostado na Fonte, p.212)
                        # entra inteira; o resto de texto da Fonte é apagado pela máscara.
                        for gr in graphics:
                            if (gr.y0 < cut < gr.y1 and gr.y1 <= cut + 6 and gr.x1 > x0 and gr.x0 < x1
                                    and gr.height < 120 and gr.width < 0.8 * (col_x1 - col_x0)):
                                cut = max(cut, gr.y1 + 0.3)
                    if cut > top + 8:
                        bottom = min(bottom, cut)
                        self.s.stats["fig_recorte_base_acima_da_fonte"] += 1
            # "Fonte:" na MESMA faixa vertical de um elemento da figura (p.349: a
            # fonte à esquerda, "Maior incômodo imaginável" à direita) não dá para
            # excluir só com o corte horizontal: o que restar dentro é apagado (branco).
            mask: list = []
            for ln in lines:
                if not _EDGE_TEXT_RE.match(ln.text) or (in_frame and label_in and ln.text == label):
                    continue
                if ln.baseline - 0.75 * ln.size < bottom and ln.y1 > top and ln.x1 > x0 and ln.x0 < x1:
                    mask.append([ln.x0 - 0.6, ln.y0 - 0.2, ln.x1 + 0.6, ln.y1 + 0.2])
                    self.s.stats["fig_recorte_resto_de_fonte_mascarado"] += 1
            rect = [max(x0, page.trimbox.x0), top, min(x1, page.trimbox.x1), bottom]
            for k, ln in enumerate(lines):
                if rect[1] - 1 <= (ln.y0 + ln.y1) / 2 <= rect[3] + 1:
                    if side_only and not (rect[0] - 2 <= (ln.x0 + ln.x1) / 2 <= rect[2] + 2):
                        continue
                    consumed.add(k)
            for k in title_idx + fonte_idx:
                consumed.add(k)
            if cj is not None:
                consumed.add(cj)
            legend_txt = " ".join(ln.text for k, ln in enumerate(lines)
                                  if k not in title_idx and k not in fonte_idx and re.match(r"^Legenda\s*:", ln.text)
                                  and rect[1] - 1 <= (ln.y0 + ln.y1) / 2 <= rect[3] + 1)
            reg = Region(kind, label, [lines[k] for k in title_idx], rect,
                         [lines[k] for k in fonte_idx], continua=cj is not None,
                         open_end=open_end, continued=False, title_in_image=in_frame, label_in_image=label_in,
                         order_y=side_key)
            reg.mask = mask
            if legend_txt:
                # "Legenda: ..." desenhada dentro da moldura (p.246, Fig. 9.6): só existe na imagem → vai no alt
                ttl = " ".join(lines[k].text for k in title_idx)
                reg.alt = f"{label}: {ttl}. {legend_txt}".replace(": .", ":").strip()
                self.s.stats["fig_legenda_dentro_no_alt"] += 1
            regions.append(reg)
            return reg

        def cluster_top(end_idx: int) -> float:
            """Topo do agrupamento de desenhos/imagens logo acima da linha
            `end_idx` ("Fonte:"/"Legenda:"), sem passar de título/item de
            lista do fluxo que esteja fora dos desenhos."""
            band_bottom = lines[end_idx].y0
            band_top = band_bottom
            # Nunca invade uma região já reconhecida acima (p.44: fluxograma
            # sem legenda logo abaixo da Figura 2.8).
            floor = max([rg.rect[3] for rg in regions if rg.rect[3] <= band_bottom + 1] or [body_top - 2])
            changed = True
            while changed:
                changed = False
                for r in orphan_graphics:
                    if r.y1 <= band_bottom + 2 and r.y1 >= band_top - 14 and r.y0 < band_top and r.y0 >= floor - 1:
                        band_top = r.y0
                        changed = True
            for k, l2 in enumerate(lines):
                if k in consumed or not (band_top - 1 <= l2.y0 and l2.y1 <= band_bottom):
                    continue
                s2 = l2.first_real()
                flow_line = (_HEADING_RE.match(l2.text) and s2 and _is_baloo(s2)) or _detect_marker(l2)
                if flow_line and not any(r.contains(fitz.Rect(l2.x0, l2.y0, l2.x1, l2.y1)) for r in orphan_graphics):
                    band_top = max(band_top, l2.y1 + 1)
            return band_top

        # 1) Região que continua da página anterior (ou legenda pendente)
        if self.open_region is not None:
            prev = self.open_region
            self.open_region = None
            top = None
            for k, ln in enumerate(lines):
                if ln.text in _CONTINUA[1:] and ln.y0 < body_top + 30:
                    consumed.add(k)
                    top = ln.y1 + 1
            if top is None:
                # Sem "(Continuação)" no topo: a figura pode vir depois de
                # texto corrido — começa no agrupamento acima do "Fonte:".
                fj, _ = find_end(body_top)
                top = cluster_top(fj) - 1 if fj is not None else body_top
            reg = make(prev["kind"], prev["label"], [], top, top)
            if reg is not None:
                reg.continued = not prev.get("pending")
                if prev.get("pending"):
                    reg.title_lines = prev["title_lines"]
                if reg.open_end:
                    self.open_region = {"kind": reg.kind, "label": reg.label}

        # 2) Legendas
        for i, ln in enumerate(lines):
            if i in consumed:
                continue
            m = _CAPTION_RE.match(ln.text)
            s0 = ln.first_real()
            if not m or not s0 or s0["size"] > 9.5:
                continue
            consumed.add(i)
            title_idx = []
            j = i + 1
            last = ln
            while j < n and lines[j].first_real() and _is_baloo(lines[j].first_real()) \
                    and lines[j].first_real()["size"] >= 10.5 and lines[j].baseline - last.baseline < 24:
                title_idx.append(j)
                last = lines[j]
                j += 1
            top = (lines[title_idx[-1]].y1 if title_idx else ln.y1) + 1.0
            # Subtítulo centrado, em corpo pequeno, colado no título ("Diferenças
            # anatômicas..." da p.67): faz parte da figura, entra na imagem.
            if title_idx and j < n and j not in consumed:
                sub, tl = lines[j], lines[title_idx[-1]]
                tcx, scx = (tl.x0 + tl.x1) / 2, (sub.x0 + sub.x1) / 2
                if (sub.size <= 9.5 and _detect_marker(sub) is None and not is_end_line(sub)
                        and sub.baseline - tl.baseline < 14 and abs(tcx - scx) <= 12
                        and (sub.x1 - sub.x0) < 0.97 * (col_x1 - col_x0)
                        and not _CAPTION_RE.match(sub.text)):
                    top = sub.y0 - 1.0
                    self.s.stats["fig_subtitulo_na_imagem"] += 1
            reg = make(m.group(1), ln.text, title_idx, top, top)
            if reg is None:
                self.open_region = {"kind": m.group(1), "label": ln.text, "pending": True,
                                    "title_lines": [lines[k] for k in title_idx]}
            elif reg.open_end:
                self.open_region = {"kind": reg.kind, "label": reg.label}

        # 3) "Fonte:" órfã (figura sem legenda) → agrupamento de desenhos/imagens acima
        for i, ln in enumerate(lines):
            if i in consumed or not is_end_line(ln):
                continue
            band_bottom = ln.y0
            band_top = cluster_top(i)
            if band_bottom - band_top < 12:
                continue
            fj_idx = fonte_block(i)
            rect = [col_x0, band_top - 1, col_x1, band_bottom - 1.5]
            for k, l2 in enumerate(lines):
                if rect[1] - 1 <= (l2.y0 + l2.y1) / 2 <= rect[3] + 1:
                    consumed.add(k)
            for k in fj_idx:
                consumed.add(k)
            regions.append(Region("", "", [], rect, [lines[k] for k in fj_idx], False, False, False))

        regions.sort(key=lambda r: r.rect[1])
        return regions, consumed

    def _formula_regions(self, page, lines: list[Line], drawings, thin_bars, regions: list[Region],
                         consumed: set[int]) -> list[Region]:
        """Fórmulas com fração (p.466 Henderson-Hasselbalch...): barra de fração
        = traço horizontal fino com texto logo acima e logo abaixo, sobreposto
        em x. A fórmula inteira (todas as linhas da faixa, + a moldura de fundo
        se houver) vira uma imagem rasterizada, com texto alternativo."""
        bars = [r for r in thin_bars if r.width <= 260
                and not any(fitz.Rect(rg.rect).intersects(fitz.Rect(r.x0, r.y0 - 0.5, r.x1, r.y1 + 0.5)) for rg in regions)]
        if not bars:
            return []
        free = [(i, ln) for i, ln in enumerate(lines) if i not in consumed]
        found: list[tuple[fitz.Rect, list[int]]] = []
        used_bars: set[int] = set()
        for bi, b in enumerate(bars):
            if bi in used_bars:
                continue
            above = [(i, l) for i, l in free if b.y0 - 16 <= l.y1 <= b.y0 + 2.5 and l.x1 > b.x0 and l.x0 < b.x1 and l.size <= 10]
            below = [(i, l) for i, l in free if b.y1 - 2.5 <= l.y0 <= b.y1 + 16 and l.x1 > b.x0 and l.x0 < b.x1 and l.size <= 10]
            if not above or not below:
                continue
            band_top = min(l.y0 for _, l in above) - 1
            band_bot = max(l.y1 for _, l in below) + 1
            # outras barras da mesma fórmula (mesma faixa)
            grp = [b]
            for bj, b2 in enumerate(bars):
                if bj != bi and band_top <= b2.y0 <= band_bot:
                    grp.append(b2)
                    used_bars.add(bj)
            used_bars.add(bi)
            gx0 = min(r.x0 for r in grp) - 40
            gx1 = max(r.x1 for r in grp) + 40
            members = [(i, l) for i, l in free if band_top <= (l.y0 + l.y1) / 2 <= band_bot and l.x1 >= gx0 and l.x0 <= gx1
                       and l.size <= 10]
            if len(members) < 3:
                continue
            ur = fitz.Rect(min(l.x0 for _, l in members), band_top, max(l.x1 for _, l in members), band_bot)
            for r in grp:
                ur |= r
            # moldura de fundo (qualquer preenchimento) que envolve a fórmula
            frames = [d["rect"] for d in drawings if d.get("fill") and d["rect"].contains(ur)
                      and d["rect"].width < 330 and d["rect"].height < ur.height + 40]
            if frames:
                ur = min(frames, key=lambda r: r.get_area())
                members = [(i, l) for i, l in free if ur.contains(fitz.Point((l.x0 + l.x1) / 2, (l.y0 + l.y1) / 2))] or members
            found.append((ur, [i for i, _ in members]))
        out: list[Region] = []
        for ur, idxs in found:
            rows: dict[int, list[Line]] = {}
            for i in idxs:
                consumed.add(i)
                rows.setdefault(round(lines[i].baseline / 3), []).append(lines[i])
            alt = " / ".join(" ".join(l.text for l in sorted(rw, key=lambda l: l.x0)) for _, rw in sorted(rows.items()))
            out.append(Region("Fórmula", "", [], [ur.x0 - 3, ur.y0 - 3, ur.x1 + 3, ur.y1 + 3], [], False, False, False,
                              dpi=220, alt=f"Fórmula: {alt}"))
        return out

    def _shape_regions(self, page, lines: list[Line], drawings, regions: list[Region], consumed: set[int],
                       body_top: float, page_no: int) -> list[Region]:
        """Esquemas feitos de formas, sem fluxo de texto, viram figura:
        (a) página inteira de caixas/setas/ícones com só blocos curtos (p.397,
            continuação da Fig. 15.13) → 1 imagem da página;
        (b) caixa de formas com 3+ células curtas lado a lado (p.285, "3
            compressões : sincronizadas : 1 ventilação") → 1 imagem da caixa."""
        out: list[Region] = []
        free = [(i, ln) for i, ln in enumerate(lines) if i not in consumed]
        tb = page.trimbox
        # (a) página-esquema
        if not regions and len(free) >= 12:
            long_ = [l for _, l in free if len(l.text) >= 55]
            heads = [l for _, l in free if _HEADING_RE.match(l.text) and l.first_real() and _is_baloo(l.first_real())]
            marks = [l for _, l in free if _detect_marker(l) and "Wingdings" not in l.first_real()["font"]
                     and not l.text.startswith("→")]
            n_shapes = len(drawings) + len(page.get_image_info())
            if len(long_) <= max(3, 0.1 * len(free)) and not heads and len(marks) <= 2 and n_shapes >= 60:
                gx0 = min([l.x0 for _, l in free] + [d["rect"].x0 for d in drawings if d["rect"].width < tb.width * 0.95])
                gx1 = max([l.x1 for _, l in free] + [d["rect"].x1 for d in drawings if d["rect"].width < tb.width * 0.95])
                gy0 = max(body_top, min([l.y0 for _, l in free] + [d["rect"].y0 for d in drawings
                                                                  if d["rect"].height < tb.height * 0.95]) - 2)
                gy1 = max([l.y1 for _, l in free] + [d["rect"].y1 for d in drawings if d["rect"].height < tb.height * 0.95]) + 2
                for i, _ in free:
                    consumed.add(i)
                alt = " ".join(l.text for _, l in sorted(free, key=lambda t: (round(t[1].baseline / 4), t[1].x0)))
                label = ""
                lf = getattr(self, "_last_fig", None)
                if lf and lf[0] == page_no - 1 and lf[1]:
                    label = re.sub(r"\s*\(continuação\)\s*$", "", lf[1]) + " (continuação)"
                out.append(Region("Figura", label, [], [max(gx0, tb.x0), gy0, min(gx1, tb.x1), min(gy1, tb.y1)], [],
                                  False, False, bool(label), alt=f"{label or 'Esquema'}: {alt}"))
                self.s.stats["esquema_pagina_imagem"] += 1
                return out
        # (b) caixa de células curtas lado a lado
        for d in drawings:
            r = d["rect"]
            if not (150 < r.width < 470 and 25 < r.height < 95):
                continue
            if any(fitz.Rect(rg.rect).intersects(r) for rg in regions + out):
                continue
            inside = [(i, l) for i, l in free if i not in consumed and _inside(l, r, 1.0)]
            if len(inside) < 3 or any(len(l.text) > 28 for _, l in inside):
                continue
            xs = sorted(l.x0 for _, l in inside)
            clusters = 1 + sum(1 for a, b in zip(xs, xs[1:]) if b - a > 40)
            rows = {round(l.baseline / 6) for _, l in inside}
            if clusters >= 3 and len(rows) <= 3:
                for i, _ in inside:
                    consumed.add(i)
                alt = " / ".join(" ".join(l.text for l in sorted((l for _, l in inside if round(l.baseline / 6) == rw),
                                                                 key=lambda l: l.x0)) for rw in sorted(rows))
                out.append(Region("Figura", "", [], [r.x0 - 2, r.y0 - 2, r.x1 + 2, r.y1 + 2], [], False, False, False,
                                  dpi=200, alt=f"Esquema: {alt}"))
                self.s.stats["esquema_caixa_imagem"] += 1
        # (c) caixa pequena formada só por retângulos arredondados que contêm 2+
        # linhas de texto (p.315 "II / VII IX / 2 + 7 = 9 E 10"): figura (imagem + alt).
        rr = [d["rect"] for d in drawings if d.get("fill") and any(it[0] == "c" for it in d["items"])
              and 20 <= d["rect"].width < 150 and 8 <= d["rect"].height < 70 and tb.contains(d["rect"].tl)
              and sum(d["fill"][:3]) < 2.9]
        clusters: list[list] = []
        for r in sorted(rr, key=lambda r: (r.y0, r.x0)):
            for c in clusters:
                if (c[0] + (-1.5, -1.5, 1.5, 1.5)).intersects(r):
                    c[0] |= r
                    c[1].append(r)
                    break
            else:
                clusters.append([fitz.Rect(r), [r]])
        for bb, parts in clusters:
            if bb.height < 22 or any(fitz.Rect(rg.rect).intersects(bb) for rg in regions + out):
                continue
            inside = [(i, l) for i, l in free if i not in consumed and _inside(l, bb, 1.0)]
            if len(inside) < 2 or not all(any(_inside(l, pr, 1.0) for pr in parts) for _, l in inside):
                continue
            for i, _ in inside:
                consumed.add(i)
            rows = {}
            for _, l in inside:
                rows.setdefault(round(l.baseline / 5), []).append(l)
            alt = " / ".join(" ".join(l.text for l in sorted(v, key=lambda l: l.x0)) for _, v in sorted(rows.items()))
            out.append(Region("Figura", "", [], [bb.x0 - 2, bb.y0 - 2, bb.x1 + 2, bb.y1 + 2], [], False, False, False,
                              dpi=200, alt=f"Esquema: {alt}"))
            self.s.stats["esquema_retangulos_arredondados_imagem"] += 1
            self.s.events.append(("esquema_retangulos", page_no, alt[:60]))
        return out

    def _rasterize(self, page, reg: Region, page_no: int) -> PapersImage | None:
        """Recorte da região → imagem RGB otimizada, gravada direto em disco.

        - Quadro/Tabela (fallback quando a tabela HTML não é confiável): 200 dpi, PNG quantizado.
        - Figura com imagem embutida (foto): resolução nativa da imagem
          (limitada a _FIG_MAX_DPI), JPEG. O recorte é renderizado pela
          página (não extraído do xref) — isso já converte CMYK→RGB e respeita
          máscara/recorte do InDesign e textos/setas desenhados por cima.
        - Figura vetorial: _FIG_VECTOR_DPI, PNG quantizado (256 cores).
        """
        if not self.render_images:
            return None
        rect = fitz.Rect(reg.rect) & page.trimbox
        if rect.is_empty or rect.height < 8 or rect.width < 8:
            return None
        is_table = reg.kind in ("Quadro", "Tabela")
        photo_dpi = 0.0
        if not is_table:
            for info in page.get_image_info():
                ib = fitz.Rect(info["bbox"]) & rect
                if ib.is_empty or ib.get_area() < rect.get_area() * 0.15:
                    continue
                full = fitz.Rect(info["bbox"])
                if full.width > 0 and info.get("width"):
                    photo_dpi = max(photo_dpi, info["width"] / full.width * 72.0)
        if reg.dpi:
            dpi, fmt = reg.dpi, "png"
        elif is_table:
            dpi, fmt = _TABLE_DPI, "png"
        elif photo_dpi:
            dpi, fmt = int(max(_FIG_VECTOR_DPI, min(photo_dpi, _FIG_MAX_DPI))), "jpg"
        else:
            dpi, fmt = _FIG_VECTOR_DPI, "png"
        self.img_counter += 1
        fname = f"p{page_no:03d}_{self.img_counter:04d}.{fmt}"
        path = os.path.join(self.images_dir, fname)
        pix = page.get_pixmap(clip=rect, dpi=dpi, colorspace=fitz.csRGB, alpha=False)
        for m in reg.mask:
            mr = fitz.Rect(m) & rect
            if not mr.is_empty:
                k = dpi / 72.0
                ox, oy = pix.x, pix.y   # o pixmap tem origem própria (coordenadas de página em px)
                pix.set_rect(fitz.IRect(ox + int((mr.x0 - rect.x0) * k), oy + int((mr.y0 - rect.y0) * k),
                                        ox + int((mr.x1 - rect.x0) * k) + 1, oy + int((mr.y1 - rect.y0) * k) + 1),
                             (255, 255, 255))
        w, h = pix.width, pix.height
        _save_optimized(pix, path, fmt)
        pix = None
        img = PapersImage(fname, "image/jpeg" if fmt == "jpg" else "image/png", path)
        self.s.images.append(img)
        img.w, img.h = w, h  # type: ignore[attr-defined]
        self.s.events.append(("fig_rect", page_no, f"{fname}|{reg.kind}|{reg.label}|" + ",".join(f"{v:.1f}" for v in rect)
                              + "|" + ";".join(",".join(f"{v:.1f}" for v in m) for m in reg.mask)))
        self.s.stats[f"imagem:{fmt}"] += 1
        self.s.stats["imagem_bytes"] += os.path.getsize(path)
        return img

    # — quadros como tabela HTML —
    def _try_table(self, page, reg: Region, lines: list[Line], drawings) -> tuple[Optional[dict], str]:
        """Tabela HTML a partir de page.find_tables no recorte da região.
        Retorna (tabela, "") ou (None, motivo do fallback para imagem)."""
        clip = fitz.Rect(reg.rect) & page.trimbox
        region = fitz.Rect(clip)
        # Folga vertical: o retângulo do cabeçalho magenta costuma começar
        # 1–2pt acima do fim do bbox do título (p.200, Quadro 8.3); cortado,
        # o cabeçalho some da detecção e o texto dele "sobra" fora da tabela.
        clip = fitz.Rect(clip.x0, clip.y0 - 5, clip.x1, clip.y1 + 3) & page.trimbox
        try:
            tabs = page.find_tables(clip=clip).tables
        except Exception as e:  # pragma: no cover
            return None, f"find_tables falhou: {e}"
        tabs = [t for t in tabs if t.col_count >= 2 and t.row_count >= 1]
        if not tabs:
            return None, "nenhuma tabela detectada"
        t = max(tabs, key=lambda t: fitz.Rect(t.bbox).get_area())
        tb = fitz.Rect(t.bbox)
        # Cabeçalho magenta sem linhas de grade próprias: o PyMuPDF o devolve
        # como cabeçalho "externo" (fora do bbox do corpo) — vira 1ª linha.
        header_cells = []
        if getattr(t, "header", None) is not None and t.header.external:
            header_cells = [fitz.Rect(c) for c in t.header.cells if c]
            tb |= fitz.Rect(t.header.bbox)
        if (tb & clip).get_area() < clip.get_area() * 0.6:
            return None, f"tabela cobre só {int((tb & clip).get_area() / clip.get_area() * 100)}% da região"
        own = {id(l) for l in reg.title_lines + reg.fonte_lines}
        reg_lines = [l for l in lines if id(l) not in own and region.contains(fitz.Point((l.x0 + l.x1) / 2, (l.y0 + l.y1) / 2))]
        outside = [l for l in reg_lines if not tb.contains(fitz.Point((l.x0 + min(l.x1, l.x0 + 30)) / 2, (l.y0 + l.y1) / 2))]
        # Linhas inteiramente acima/abaixo da grade são notas do próprio
        # quadro ("*Não conta o SABA...", bullets explicativos da p.143) e
        # ficam como texto junto da tabela. Texto AO LADO da grade = estrutura
        # não reconhecida → fallback para imagem.
        above = [l for l in outside if l.y1 <= tb.y0 + 2]
        below = [l for l in outside if l.y0 >= tb.y1 - 2]
        beside = [l for l in outside if l not in above and l not in below]
        if beside:
            return None, f"{len(beside)} linha(s) de texto ao lado da tabela (ex.: {beside[0].text[:40]!r})"
        reg_lines = [l for l in reg_lines if l not in outside]

        cells = header_cells + [fitz.Rect(c) for row in t.rows for c in row.cells if c]
        cells = list({(round(c.x0, 1), round(c.y0, 1), round(c.x1, 1), round(c.y1, 1)): c for c in cells}.values())
        # Linha do PyMuPDF que atravessa 2+ células (p.495: "...(menor que 3
        # meses)" + "Observação" na mesma linha de base) é partida por célula.
        split_reg: list[Line] = []
        for l in reg_lines:
            groups: dict = {}
            for sp in l.spans:
                if not _clean(sp["text"]).strip():
                    continue
                pt = fitz.Point((sp["bbox"][0] + sp["bbox"][2]) / 2, (l.y0 + l.y1) / 2)
                ci = next((k for k, c in enumerate(cells) if c.contains(pt)), None)
                groups.setdefault(ci, []).append(sp)
            if len(groups) <= 1:
                split_reg.append(l)
            else:
                self.s.stats["tabela_linha_partida_por_celula"] += 1
                for sps in groups.values():
                    split_reg.append(_make_line(sps, l.page))
        reg_lines = split_reg
        xs = _cluster_coords([c.x0 for c in cells] + [c.x1 for c in cells])
        ys = _cluster_coords([c.y0 for c in cells] + [c.y1 for c in cells])
        if len(xs) < 3 or len(ys) < 2:
            return None, "grade degenerada"

        def idx(v: float, coords: list[float]) -> int:
            return min(range(len(coords)), key=lambda i: abs(coords[i] - v))

        fills = [(d["rect"], d["fill"]) for d in drawings if d.get("fill") and clip.intersects(d["rect"])]
        # Filetes tracejados horizontais DENTRO das células = separadores de
        # sub-linhas (p.318: "Distensão / Intolerância"): cada lado vira um item.
        dotted = [d["rect"] for d in drawings if d["rect"].height <= 1.2 and d["rect"].width >= 20
                  and d.get("dashes") and d["dashes"].replace(" ", "") not in ("[]0", "") and clip.intersects(d["rect"])]
        grid: dict[tuple[int, int], dict] = {}
        assigned: set[int] = set()
        for c in sorted(cells, key=lambda c: (c.y0, c.x0)):
            r0, r1 = idx(c.y0, ys), idx(c.y1, ys)
            c0, c1 = idx(c.x0, xs), idx(c.x1, xs)
            if r1 <= r0 or c1 <= c0 or (r0, c0) in grid:
                continue
            cell_lines = [l for l in reg_lines if id(l) not in assigned
                          and c.contains(fitz.Point((l.x0 + min(l.x1, l.x0 + 30)) / 2, (l.y0 + l.y1) / 2))]
            for l in cell_lines:
                assigned.add(id(l))
            runs: list[Run] = []
            prev: Optional[Line] = None
            for l in cell_lines:
                rr = _spans_to_runs(l.spans, l)
                sub_break = prev is not None and (
                    l.baseline - prev.baseline > 1.9 * l.size
                    or any(prev.y1 - 1 <= sp_.y0 <= l.y0 + 1 and sp_.x0 < c.x1 and sp_.x1 > c.x0 for sp_ in dotted))
                if sub_break:
                    self.s.stats["tabela_subitem_quebrado"] += 1
                if prev is not None and rr and (sub_break or rr[0].text[:1].isupper() or rr[0].text[:1].isdigit()
                                                or _detect_marker(l) or l.text[:1] in "→Æ•↑↓"):
                    runs.append(Run("\n"))
                    runs.extend(rr)
                else:
                    _append_runs(runs, rr, self._hy, l.page)
                prev = l
            # Fundo: o menor retângulo preenchido que contém o centro da célula
            center = fitz.Point((c.x0 + c.x1) / 2, (c.y0 + c.y1) / 2)
            under = [(r, f) for r, f in fills if r.contains(center) and r.get_area() < tb.get_area() * 0.95]
            bg = _fill_hex(min(under, key=lambda rf: rf[0].get_area())[1]) if under else ""
            s0 = next((l.first_real() for l in cell_lines if l.first_real()), None)
            fg = _hex(s0["color"]) if s0 else ""
            grid[(r0, c0)] = {"runs": runs, "rowspan": r1 - r0, "colspan": c1 - c0, "bg": bg, "fg": fg,
                              "th": fg.lower() in ("#ffffff", "#fefefe") and bool(bg)}
            for rr_ in range(r0, r1):
                for cc in range(c0, c1):
                    if (rr_, cc) != (r0, c0):
                        grid[(rr_, cc)] = {"covered": True}
        lost = [l for l in reg_lines if id(l) not in assigned]
        if lost:
            return None, f"{len(lost)} linha(s) sem célula (ex.: {lost[0].text[:40]!r})"
        nrows, ncols = len(ys) - 1, len(xs) - 1
        rows = []
        for r in range(nrows):
            row = [grid[(r, c)] for c in range(ncols) if (r, c) in grid and not grid[(r, c)].get("covered")]
            if row:
                rows.append(row)
        total = xs[-1] - xs[0]
        widths = [round((xs[i + 1] - xs[i]) / total * 100, 1) for i in range(ncols)]
        return {"rows": rows, "col_widths": widths,
                "notes_before": self._note_paragraphs(above), "notes_after": self._note_paragraphs(below)}, ""

    def _note_paragraphs(self, note_lines: list[Line]) -> list[list[Run]]:
        """Linhas de nota → parágrafos (novo parágrafo a cada marcador)."""
        paras: list[list[Run]] = []
        for l in sorted(note_lines, key=lambda l: (l.baseline, l.x0)):
            marker = _detect_marker(l)
            if marker:
                rr = _spans_to_runs(_strip_marker_runs(l, marker), l)
                prefix = "• " if marker.list_kind == "ul" else (
                    f"{chr(96 + marker.ol_value) if marker.ol_type == 'a' else marker.ol_value}. ")
                paras.append([Run(prefix)] + rr)
            elif paras:
                _append_runs(paras[-1], _spans_to_runs(l.spans, l), self._hy, l.page)
            else:
                paras.append(_spans_to_runs(l.spans, l))
        return [_normalize_runs(p) for p in paras if p]

    # — setas de continuação entre páginas —
    @staticmethod
    def _is_pink(c) -> bool:
        return c is not None and len(c) >= 3 and abs(c[0] - 0.83) < 0.07 and abs(c[1] - 0.11) < 0.09 and abs(c[2] - 0.34) < 0.09

    def _fold_shafts(self, page, pn: int, drawings=None) -> list[dict]:
        """Traços/caminhos magenta que encostam na DOBRA do livro (borda direita de página par,
        esquerda de página ímpar). Molduras (retângulo arredondado fechado, 8 itens) não contam."""
        tb = page.trimbox
        out = []
        for d in (drawings if drawings is not None else page.get_drawings()):
            r = d["rect"]
            if not (self._is_pink(d.get("color")) and not d.get("fill")):
                continue
            kinds = {i[0] for i in d["items"]}
            if "re" in kinds or "qu" in kinds or len(d["items"]) >= 8 or r.height > 700:
                continue
            touch = (r.x1 >= tb.x1 - 2.5 and r.x0 < tb.x1 - 2) if pn % 2 == 0 else (r.x0 <= tb.x0 + 2.5 and r.x1 > tb.x0 + 2)
            if touch:
                out.append(d)
        return out

    def _erase_fold_markers(self, page, page_no: int, drawings) -> None:
        """Decisão editorial: a seta/conector que marca a continuação da figura na outra
        página NÃO faz parte da figura. Detecta (desenho magenta que encosta na dobra e tem
        par equivalente na página vizinha, mesma faixa vertical) e o apaga (pintado de branco)
        antes de qualquer renderização, junto com as pontas de seta (polígonos magenta
        próximos). Setas DENTRO da figura não encostam na dobra e não são tocadas."""
        cands = self._fold_shafts(page, page_no)
        if not cands:
            return
        nb_no = page_no + 1 if page_no % 2 == 0 else page_no - 1
        if not (1 <= nb_no <= len(self.doc)):
            return
        nb_sh = self._fold_shafts(self.doc[nb_no - 1], nb_no)
        shafts = []
        for d in cands:
            r = d["rect"]
            match = any(min(r.y1, n["rect"].y1) - max(r.y0, n["rect"].y0) >= 0.8 * min(max(r.height, 1), max(n["rect"].height, 1))
                        or (abs(r.y0 - n["rect"].y0) < 3 and abs(r.y1 - n["rect"].y1) < 3) for n in nb_sh)
            if match:
                shafts.append(d)
            else:
                self.s.events.append(("seta_na_dobra_sem_par", page_no, str([round(v) for v in r])))
        if not shafts:
            return
        heads = []
        for d in drawings:
            r = d["rect"]
            if (d.get("fill") and self._is_pink(d["fill"]) and {i[0] for i in d["items"]} <= {"l"}
                    and r.width <= 45 and r.height <= 35
                    and any((sd["rect"] + (-14, -14, 14, 14)).intersects(r) for sd in shafts)):
                heads.append(d)
        sh = page.new_shape()
        for d in shafts:
            w = (d.get("width") or 1.0) + 4.0   # + tampas redondas: cobre o antialiasing nas pontas do traço
            for it in d["items"]:
                if it[0] == "l":
                    sh.draw_line(it[1], it[2])
                elif it[0] == "c":
                    sh.draw_bezier(it[1], it[2], it[3], it[4])
            sh.finish(color=(1, 1, 1), width=w, closePath=False, fill=None, lineCap=1, lineJoin=1)
        for d in heads:
            pts = []
            for it in d["items"]:
                pts.append(it[1]); pts.append(it[2])
            if len(pts) >= 3:
                sh.draw_polyline(pts)
                sh.finish(color=(1, 1, 1), fill=(1, 1, 1), width=1.6, closePath=True)
        sh.commit()
        self.s.stats["seta_continuacao_apagada"] += 1
        self.s.events.append(("seta_continuacao", page_no,
                              f"traços={len(shafts)} pontas={len(heads)} y={min(d['rect'].y0 for d in shafts):.0f}-{max(d['rect'].y1 for d in shafts):.0f}"))

    # — processamento —
    def process(self, page_no: int, flow: FlowBuilder) -> None:
        page = self.doc[page_no - 1]
        tb = page.trimbox
        page_dict = page.get_text("dict", clip=tb, flags=fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_MEDIABOX_CLIP)
        lines = _page_lines(page_dict, page_no)
        del page_dict
        raw_drawings = page.get_drawings()
        # Traços de altura zero (barras de fração) não "intersectam" nada no
        # PyMuPDF; guardados à parte para o detector de fórmulas.
        thin_bars = [d["rect"] for d in raw_drawings if d["rect"].height <= 1.6 and d["rect"].width >= 12
                     and tb.contains(d["rect"].tl)]
        drawings = [d for d in raw_drawings if tb.intersects(d["rect"])
                    and not (d["rect"].width > tb.width * 0.95 and d["rect"].height > tb.height * 0.95)]
        raw_drawings = None
        self._erase_fold_markers(page, page_no, drawings)

        if not lines and not page.get_image_info():
            self.s.stats["pagina_branca"] += 1
            return
        if self._full_anotacoes(drawings, lines, tb):
            self.s.stats["pagina_anotacoes"] += 1
            for ln in lines:
                if self._is_running_header(ln, tb):
                    self.s.stats["cabecalho_removido"] += 1
                    self.s.stats["cabecalho_par (N • GUIA...)" if ln.text[:1].isdigit() else "cabecalho_impar (Capítulo • N)"] += 1
            return

        # Cabeçalho corrido
        kept = []
        for ln in lines:
            if self._is_running_header(ln, tb):
                self.s.stats["cabecalho_removido"] += 1
                self.s.stats["cabecalho_par (N • GUIA...)" if ln.text[:1].isdigit() else "cabecalho_impar (Capítulo • N)"] += 1
                continue
            kept.append(ln)
        lines = kept

        # Coluna ANOTAÇÕES
        anot = self._anotacoes_rect(drawings, tb, lines)
        anot_side = ""
        if anot is not None:
            anot_side = "L" if anot.x0 < (tb.x0 + tb.x1) / 2 else "R"
            lines = [ln for ln in lines if not _inside(ln, anot, 2) and ln.text != "ANOTAÇÕES"]
            drawings = [d for d in drawings if not anot.contains(d["rect"]) and d["rect"] != anot]
            self.s.stats["coluna_anotacoes"] += 1
            self.s.events.append(("coluna_anotacoes", page_no, ""))
        lines = [ln for ln in lines if ln.text != "ANOTAÇÕES"]

        # Texto invisível: branco sem fundo preenchido por baixo (sobra do
        # InDesign — p.122 tem um "Quadro 5.3" branco sobre branco que criava
        # uma região fantasma). Texto branco sobre cabeçalho magenta fica.
        dark_fills = [d["rect"] for d in drawings if d.get("fill") and sum(d["fill"][:3]) < 2.85]
        visible = []
        for ln in lines:
            real = [s for s in ln.spans if _clean(s["text"]).strip()]
            if real and all(s["color"] == 0xFFFFFF for s in real):
                c = fitz.Point((ln.x0 + ln.x1) / 2, (ln.y0 + ln.y1) / 2)
                if not any(r.contains(c) for r in dark_fills):
                    self.s.stats["texto_invisivel_removido"] += 1
                    self.s.events.append(("texto_invisivel", page_no, ln.text[:60]))
                    continue
            visible.append(ln)
        lines = visible

        if not lines:
            return

        # Geometria da coluna de texto
        col_x1 = (anot.x0 - 8) if anot_side == "R" else (tb.x1 - 40)
        key = (page_no % 2, anot_side)
        anchors = [ln.x0 for ln in lines if ln.size >= 7.5 and ln.first_real()
                   and (_detect_marker(ln) is None or ln.first_real()["font"].startswith("Montserrat"))]
        page_min = min(anchors) if anchors else min(ln.x0 for ln in lines)
        learned = self.col_left_learned.get(key)
        col_left = page_min if learned is None or page_min <= learned + 3 else learned
        if learned is None or abs(page_min - learned) <= 3:
            self.col_left_learned[key] = page_min if learned is None else learned
        self.col_width = max(col_x1 - col_left, 100.0)
        body_top = tb.y0 + _HEADER_ZONE + 2
        body_bottom = max(ln.y1 for ln in lines) + 2

        regions, consumed = self._regions(page, lines, drawings, body_top, body_bottom,
                                          col_left - 6, col_x1, page_no)
        fregs = self._formula_regions(page, lines, drawings, thin_bars, regions, consumed)
        if fregs:
            regions = sorted(regions + fregs, key=lambda r: r.rect[1])
            self.s.stats["formula_imagem"] += len(fregs)
        sregs = self._shape_regions(page, lines, drawings, regions, consumed, body_top, page_no)
        if sregs:
            regions = sorted(regions + sregs, key=lambda r: r.rect[1])
        n_cols = _two_column_lists([ln for i, ln in enumerate(lines) if i not in consumed], col_left, col_x1)
        if n_cols:
            self.s.stats["lista_2_colunas"] += n_cols
            self.s.events.append(("lista_2_colunas", page_no, str(n_cols)))

        # Caixas de destaque (retângulos pêssego com/sem rótulo)
        boxes = []
        for d in drawings:
            r = d["rect"]
            if _is_peach(d.get("fill")) and r.width > 150 and r.height > 18:
                if any(r.intersects(fitz.Rect(rg.rect)) and r.y0 >= rg.rect[1] - 2 and r.y1 <= rg.rect[3] + 2
                       for rg in regions):
                    continue
                boxes.append((r, _fill_hex(d["fill"])))
        boxes.sort(key=lambda b: b[0].y0)

        # Destaques coloridos arredondados com texto BRANCO (p.485): viram
        # <p class="destaque"> com o fundo da cor do PDF; o texto branco só
        # existe dentro dele (nunca solto sobre o fundo da página).
        callouts: list[tuple[fitz.Rect, str, list[Line]]] = []
        for d in drawings:
            r = d["rect"]; f = d.get("fill")
            if not f or len(f) < 3 or sum(f[:3]) > 2.2 or _is_peach(f) or not (40 <= r.width <= tb.width) or not (12 <= r.height <= 140):
                continue
            if not any(it[0] == "c" for it in d["items"]):
                continue
            if any(r.intersects(fitz.Rect(rg.rect)) for rg in regions):
                continue
            inside = [(i, ln) for i, ln in enumerate(lines) if i not in consumed and _inside(ln, r, 1.0)]
            if not inside:
                continue
            real = [s_ for _, ln in inside for s_ in ln.spans if _clean(s_["text"]).strip()]
            if not real or any(s_["color"] != 0xFFFFFF for s_ in real):
                continue
            if any(_is_baloo(ln.first_real()) for _, ln in inside if ln.first_real()):
                continue
            for i, _ in inside:
                consumed.add(i)
            callouts.append((r, _fill_hex(f), [ln for _, ln in inside]))
            self.s.stats["destaque_colorido_texto_branco"] += 1
            self.s.events.append(("destaque_colorido", page_no, inside[0][1].text[:60]))

        # Fluxo em ordem de leitura: linhas + regiões
        items: list[tuple[float, str, object]] = []
        for i, ln in enumerate(lines):
            if i not in consumed:
                items.append((ln.baseline if ln.sort_key is None else ln.sort_key, "line", ln))
        for rg in regions:
            items.append((rg.rect[1] if rg.order_y is None else rg.order_y, "region", rg))
        for co in callouts:
            items.append((co[0].y0, "callout", co))
        items.sort(key=lambda it: it[0])

        flow.page_started(page_no)
        first = True
        forced = self.spec.get("forced_sections", {}).get(page_no)
        if forced:
            flow._new_chapter(forced, is_front=True, page=page_no)
            flow.toc_counter += 1
            flow.chapter.blocks.append(PapersBlock(kind="anchor", toc_id=f"toc{flow.toc_counter}", page=page_no))

        for _, typ, obj in items:
            if typ == "callout":
                flow.enter_box(None, "", "", "", page_no, False)
                co_rect, co_fill, co_lines = obj  # type: ignore[misc]
                runs: list[Run] = []
                for cl in sorted(co_lines, key=lambda l: (l.baseline, l.x0)):
                    _append_runs(runs, _spans_to_runs(cl.spans, cl), flow.hy, page_no)
                flow.close_lists(); flow.close_heading()
                flow._target().append(PapersBlock(kind="callout", runs=_normalize_runs(runs), fill=co_fill, page=page_no))
                first = False
                continue
            if typ == "region":
                flow.enter_box(None, "", "", "", page_no, False)
                self._emit_region(page, obj, flow, page_no, lines, drawings)
                first = False
                continue
            ln: Line = obj  # type: ignore[assignment]
            # Caixa?
            box_hit = None
            for r, fill in boxes:
                if _inside(ln, r, 1.0):
                    box_hit = (r, fill)
                    break
            if box_hit:
                r, fill = box_hit
                label = ln.text if _is_box_label(ln) else ""
                at_top = r.y0 <= body_top + 6
                flow.enter_box(_rect_tuple(r), label, fill, _hex(ln.first_real()["color"]) if label else "",
                               page_no, at_top)
                if flow.box is not None:
                    flow.box_last_page = page_no
                    flow.box_touch_bottom = r.y1 >= body_bottom - 6
                if label and not (flow.box.label and label != flow.box.label and label not in _BOX_LABELS):
                    if not flow.box.label:
                        flow.box.label = label
                    first = False
                    continue
                if label:
                    # 2º "rótulo" dentro da mesma caixa (p.361 "(GINA 2026)"): é texto da caixa.
                    self.s.stats["caixa_subtitulo_mantido"] += 1
                flow.add_line(ln, self._box_left(lines, r) + ln.col_shift, page_no, first)
                first = False
                continue
            flow.enter_box(None, "", "", "", page_no, False)
            self._dispatch_line(ln, flow, col_left + ln.col_shift, page_no, first)
            first = False

        del drawings, lines
        page = None

    def _box_left(self, lines: list[Line], r) -> float:
        xs = [ln.x0 for ln in lines if _inside(ln, r, 1.0) and ln.text not in _BOX_LABELS]
        return min(xs) if xs else r.x0 + 15

    def _dispatch_line(self, ln: Line, flow: FlowBuilder, col_left: float, page_no: int, first: bool) -> None:
        s0 = ln.first_real()
        text = ln.text
        if s0 is None:
            return
        size = s0["size"]
        # Título de capítulo/seção sem número (≥ 18pt)
        if _is_baloo(s0) and size >= 18 and not _HEADING_RE.match(text):
            if flow.continue_heading(ln):
                return
            is_front = size < 24
            flow.add_unnumbered_chapter(ln, page_no, is_front=is_front)
            return
        m = _HEADING_RE.match(text)
        if m and _is_baloo(s0) and _is_bold(s0) and size >= 8.8:
            number = m.group(1)
            level = number.count(".") + 1
            flow.add_heading(ln, level, number, page_no)
            return
        if flow.heading_open is not None and flow.continue_heading(ln):
            return
        if flow.after_chapter_heading and _is_baloo(s0) and not _is_bold(s0) and 11 <= size <= 15:
            flow.add_subtitle(ln, page_no)
            return
        flow.add_line(ln, col_left, page_no, first)

    def _close_seam_gap(self, canvas, seam_x: int):
        """Sem a seta de continuação, sobra um vão largo na junção das duas páginas. Reduz
        o vão (colunas totalmente vazias dentro da moldura) a ~1 espaçamento típico entre os
        elementos da própria figura."""
        import numpy as np
        from PIL import Image
        a = np.asarray(canvas.convert("L"))
        H, W = a.shape
        row_fill = (a < 246).mean(axis=1)
        keep_rows = row_fill < 0.6                           # fora das bordas horizontais da moldura (linhas quase cheias)
        keep_rows[:2] = False
        keep_rows[-2:] = False
        band = a[keep_rows, :] if keep_rows.any() else a
        filled = (band < 246).any(axis=0)
        margin = max(6, int(W * 0.02))
        filled[:margin] = True
        filled[W - margin:] = True                         # bordas verticais da moldura
        # vazio contínuo que contém a junção
        if filled[seam_x - 1] and filled[min(seam_x, W - 1)]:
            return canvas
        l = seam_x
        while l > 0 and not filled[l - 1]:
            l -= 1
        r = seam_x
        while r < W and not filled[r]:
            r += 1
        gap = r - l
        # vãos entre elementos no resto da figura (referência de espaçamento)
        runs, cur = [], 0
        for i in range(margin, W - margin):
            if not filled[i]:
                cur += 1
            elif cur:
                runs.append(cur); cur = 0
        others = sorted(x for x in runs if 6 <= x < gap)
        target = others[len(others) // 2] if others else int(W * 0.015)
        target = max(target, 12)
        if gap <= target * 1.5:
            return canvas
        cut = gap - target
        keep_l = l + target // 2
        out = Image.new("RGB", (W - cut, canvas.height), (255, 255, 255))
        out.paste(canvas.crop((0, 0, keep_l, canvas.height)), (0, 0))
        out.paste(canvas.crop((keep_l + cut, 0, W, canvas.height)), (keep_l, 0))
        self.s.stats["figura_vao_fechado_px"] += cut
        self.s.events.append(("vao_fechado", 0, f"{gap}px → {target}px"))
        return out

    def _stitch_spread(self, left: dict, right_img: PapersImage, right_rect, page, page_no: int, bottom_pt: float,
                       right_x1: Optional[float] = None) -> bool:
        """Figura que atravessa a dobra do livro (Fig. 11.25, p.296→297): cola a
        metade da página anterior (esquerda) com a desta (direita) numa imagem
        só, alinhada pelo topo, na mesma resolução."""
        from PIL import Image
        try:
            li = Image.open(left["img"].path).convert("RGB")
            ri = Image.open(right_img.path).convert("RGB")
        except Exception:
            return False
        lh_pt = left["rect"][3] - left["rect"][1]
        rh_pt = right_rect[3] - right_rect[1]
        if abs(lh_pt - rh_pt) > 60:
            li.close(); ri.close()
            return False
        dpi = int(round(li.height / lh_pt * 72.0))
        # A moldura atravessa a dobra: a metade direita é recortada no MESMO
        # intervalo vertical da esquerda (mesmas coordenadas nas duas páginas),
        # o que mantém topo/base da moldura alinhados e a legenda dentro dela.
        tb = page.trimbox
        top_pt, bot_pt = left["rect"][1], max(left["rect"][3], bottom_pt)
        clip = fitz.Rect(tb.x0, top_pt, (right_x1 if right_x1 is not None else right_rect[2] + 1.0), bot_pt) & tb
        pix = page.get_pixmap(clip=clip, dpi=dpi, colorspace=fitz.csRGB, alpha=False)
        ri.close()
        ri = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        pix = None
        # esquerda: mesmo intervalo vertical (a moldura fecha abaixo da "Fonte:")
        lpage = self.doc[left["page"] - 1]
        lclip = fitz.Rect(left["rect"][0], top_pt, left["rect"][2], bot_pt) & lpage.trimbox
        lpix = lpage.get_pixmap(clip=lclip, dpi=dpi, colorspace=fitz.csRGB, alpha=False)
        li.close()
        li = Image.frombytes("RGB", (lpix.width, lpix.height), lpix.samples)
        lpix = None
        H = max(li.height, ri.height)
        canvas = Image.new("RGB", (li.width + ri.width, H), (255, 255, 255))
        canvas.paste(li, (0, 0))
        canvas.paste(ri, (li.width, 0))
        canvas = self._close_seam_gap(canvas, li.width)
        photo = left["img"].path.lower().endswith(".jpg") or right_img.path.lower().endswith(".jpg")
        fmt = "jpg" if photo else "png"
        fname = f"p{left['page']:03d}_{page_no:03d}_dupla.{fmt}"
        path = os.path.join(self.images_dir, fname)
        if fmt == "jpg":
            canvas.save(path, "JPEG", quality=_JPEG_QUALITY, optimize=True, progressive=True)
        else:
            q = canvas.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
            q.save(path, "PNG", optimize=True)
            q.close()
        w, h = canvas.size
        li.close(); ri.close(); canvas.close()
        for old in (left["img"], right_img):
            try:
                os.unlink(old.path)
            except OSError:
                pass
            if old in self.s.images:
                self.s.images.remove(old)
        new = PapersImage(fname, "image/jpeg" if fmt == "jpg" else "image/png", path)
        new.w, new.h = w, h  # type: ignore[attr-defined]
        self.s.images.append(new)
        blk = left["blk"]
        blk.image, blk.image_w, blk.image_h = fname, w, h
        blk.width_pct = 100.0
        blk.alt = f"{blk.label}: figura em página dupla (páginas {left['page']}–{page_no})"
        self.s.stats["figura_pagina_dupla"] += 1
        self.s.events.append(("figura_pagina_dupla", page_no, blk.label))
        return True

    def _emit_region(self, page, reg: Region, flow: FlowBuilder, page_no: int,
                     lines: list[Line], drawings) -> None:
        self._hy = flow.hy
        table, why = (None, "")
        if reg.kind in ("Quadro", "Tabela"):
            table, why = self._try_table(page, reg, lines, drawings)
        img = None if table else self._rasterize(page, reg, page_no)
        if img is not None and reg.kind in ("Quadro", "Tabela") and not reg.alt:
            # Quadro rasterizado (fallback): o texto das células vai no alt/<details>
            own = {id(l) for l in reg.title_lines + reg.fonte_lines}
            rc = fitz.Rect(reg.rect)
            inside = [l for l in lines if id(l) not in own and rc.contains(fitz.Point((l.x0 + l.x1) / 2, (l.y0 + l.y1) / 2))]
            rows: dict = {}
            for l in inside:
                rows.setdefault(round(l.baseline / 5), []).append(l)
            body = " / ".join(" | ".join(l.text for l in sorted(v, key=lambda l: l.x0)) for _, v in sorted(rows.items()))
            reg.alt = f"{reg.label}: {body}" if body else ""
            self.s.stats["quadro_imagem_com_texto_alt"] += 1
        sp = self._spread
        if sp is not None and sp["page"] != page_no - 1:
            sp = self._spread = None
        # Moldura que sai pela borda direita da página anterior e entra pela esquerda
        # desta (Fig. 6.3, p.136→137): as duas metades viram 1 imagem, na mesma
        # faixa vertical, com a moldura completa.
        tbp = page.trimbox
        fr_left = [d["rect"] for d in drawings if d["rect"].x0 < tbp.x0 - 1 and d["rect"].x1 > tbp.x0 + 5
                   and d["rect"].width > 60 and d["rect"].height > 40]
        if (sp is not None and img is not None and reg.continued and fr_left and sp["page"] == page_no - 1
                and sp["chapter"] is flow.chapter and sp["blk"] in flow.chapter.blocks):
            fr = max(fr_left, key=lambda r: r.get_area())
            if abs(fr.y0 - sp["rect"][1]) < 12 and self._stitch_spread(
                    sp, img, reg.rect, page, page_no, fr.y1 + 1.0, right_x1=min(fr.x1 + 1.0, tbp.x1)):
                cap_txt = " ".join(fl.text for fl in reg.fonte_lines)
                sp["blk"].alt = f"{sp['blk'].label} (páginas {sp['page']}–{page_no}). {cap_txt}".strip()
                self._spread = None
                self.s.stats["figura_moldura_colada_borda"] += 1
                return
        # Mesma coisa sem moldura desenhada com folga (Fig. 15.13, p.396→397): a figura
        # anterior encosta na borda direita e a continuação encosta na esquerda.
        if (sp is not None and img is not None and reg.continued and sp["page"] == page_no - 1
                and reg.kind == "Figura" and sp["blk"].label.replace(" (continuação)", "") == reg.label.replace(" (continuação)", "")
                and fitz.Rect(reg.rect).x0 <= tbp.x0 + 3 and sp["chapter"] is flow.chapter and sp["blk"] in flow.chapter.blocks
                and abs(sp["rect"][1] - reg.rect[1]) <= 35 and abs(sp["rect"][3] - reg.rect[3]) <= 70):
            # só cola quando as duas metades estão na MESMA faixa vertical (moldura que
            # atravessa a dobra); figura que continua em outra altura (Fig. 15.6, p.382→383) fica separada.
            u0, u1 = min(sp["rect"][1], reg.rect[1]), max(sp["rect"][3], reg.rect[3])
            sp["rect"][1], sp["rect"][3] = u0, u1
            if self._stitch_spread(sp, img, [reg.rect[0], u0, reg.rect[2], u1], page, page_no, u1,
                                   right_x1=min(reg.rect[2] + 1.0, tbp.x1)):
                cap = " ".join(fl.text for fl in reg.fonte_lines + [])
                sp["blk"].caption_runs = []   # a "Fonte:" fica dentro da moldura (na imagem)
                sp["blk"].alt = f"{sp['blk'].label} (páginas {sp['page']}–{page_no}). {reg.alt or ''} {cap}".strip()
                self._spread = None
                self.s.stats["figura_moldura_colada_borda"] += 1
                return
        if (sp is not None and img is not None and not sp.get("has_fonte") and sp["page"] == page_no - 1 and reg.kind == "" and reg.fonte_lines
                and sp["chapter"] is flow.chapter and sp["blk"] in flow.chapter.blocks
                and self._stitch_spread(sp, img, reg.rect, page, page_no, max(fl.y1 for fl in reg.fonte_lines) + 4.0)):
            self._spread = None
            # metade direita absorvida: só falta a legenda/fonte da figura inteira
            # Legenda/Fonte ficam DENTRO da moldura: já estão na imagem; vão só
            # no texto alternativo (sem duplicar na página).
            cap_txt = " ".join(fl.text for fl in reg.fonte_lines)
            sp["blk"].alt = f"{sp['blk'].label} (páginas {sp['page']}–{page_no}). {cap_txt}".strip()
            return
        title_runs: list[Run] = []
        for tl in reg.title_lines:
            rr = _spans_to_runs(tl.spans, tl)
            for r in rr:
                r.bold = False
            _append_runs(title_runs, rr, flow.hy, page_no)
            s0 = tl.first_real()
            flow._obs("figtitle_color", _hex(s0["color"]))
            flow._obs("figtitle_size", round(s0["size"], 1))
        cap_runs: list[Run] = []
        for fl in reg.fonte_lines:
            _append_runs(cap_runs, _spans_to_runs(fl.spans, fl), flow.hy, page_no)
        if reg.title_in_image and title_runs:
            reg.alt = reg.alt or f"{reg.label}: {runs_plain(title_runs)}".strip(": ")
            title_runs = []   # o título já faz parte da imagem (dentro da moldura)
        blk = PapersBlock(kind="figure", label=reg.label if not reg.continued else (
            (reg.label if reg.label.endswith("(continuação)") else f"{reg.label} (continuação)") if reg.label else ""),
            image=img.filename if img else "", title_runs=title_runs, caption_runs=cap_runs,
            continua=reg.continua, page=page_no, table=table, alt=reg.alt,
            label_hidden=reg.label_in_image)
        if img:
            blk.image_w, blk.image_h = img.w, img.h  # type: ignore[attr-defined]
            blk.width_pct = round(min(100.0, (reg.rect[2] - reg.rect[0]) / self.col_width * 100.0), 1)
        flow.close_lists()
        flow.close_heading()
        flow._target().append(blk)
        if (img is not None and reg.kind == "Figura" and reg.label and not reg.continued
                and reg.rect[2] >= page.trimbox.x1 - 3 and flow.box is None):
            self._spread = {"page": page_no, "blk": blk, "img": img, "rect": list(reg.rect), "chapter": flow.chapter,
                            "has_fonte": bool(reg.fonte_lines)}
        if reg.kind == "Figura" and reg.label:
            self._last_fig = (page_no, reg.label.replace(" (continuação)", ""))
        kind = reg.kind or "Figura s/ legenda"
        self.s.stats[f"regiao:{kind}"] += 1
        self.s.events.append((f"regiao:{kind}", page_no, f"{reg.label}{' (cont.)' if reg.continued else ''}"))
        if reg.kind in ("Quadro", "Tabela"):
            mode = "html" if table else "imagem"
            self.s.stats[f"quadro_modo:{mode}"] += 1
            self.s.table_log.append(f"p.{page_no} | {reg.label}{' (continuação)' if reg.continued else ''} | {mode}"
                                    + (f" | {why}" if why else ""))
        else:
            mode = "imagem"
        logger.info("papers_region", page=page_no, kind=kind, label=reg.label, mode=mode, reason=why or None,
                    continued=reg.continued, open_end=reg.open_end)


# ─── Capa ─────────────────────────────────────────────────────────────────────

def _render_cover(doc, page_no: int, images_dir: str) -> Optional[PapersImage]:
    if page_no < 1 or page_no > doc.page_count:
        return None
    page = doc[page_no - 1]
    pix = page.get_pixmap(clip=page.trimbox, dpi=110, colorspace=fitz.csRGB, alpha=False)
    path = os.path.join(images_dir, "cover.jpg")
    pix.save(path, jpg_quality=85)
    pix = None
    return PapersImage("cover.jpg", "image/jpeg", path)


# ─── Entrada principal ────────────────────────────────────────────────────────

_COMPOUND_RE = re.compile(r"\b([A-Za-zÀ-ÿ]{2,}(?:-[A-Za-zÀ-ÿ]{2,})+)\b")


def _collect_compounds(doc, pages: list[int]) -> tuple[set[str], set[str]]:
    """Pré-varredura leve (texto puro, página a página): compostos com hífen
    que aparecem no meio de uma linha (o hífen de fim de linha não conta,
    porque é justamente o que se quer decidir) e o vocabulário de palavras
    inteiras do livro."""
    found: set[str] = set()
    vocab: set[str] = set()
    for page_no in pages:
        page = doc[page_no - 1]
        for raw in page.get_text("text", clip=page.trimbox).splitlines():
            line = _clean(raw).strip()
            if line.endswith("-"):
                line = line[:-1]
            words = re.findall(r"[A-Za-zÀ-ÿ]+", line)
            if raw.rstrip().endswith("-") and words:
                words = words[:-1]  # fragmento de fim de linha não é palavra inteira
            if words and raw[:1].islower():
                words = words[1:]   # nem o começo de linha que completa uma quebra
            vocab.update(w.lower() for w in words)
            for m in _COMPOUND_RE.finditer(line):
                parts = m.group(1).lower().split("-")
                for i in range(len(parts) - 1):
                    found.add(f"{parts[i]}-{parts[i + 1]}")
        page = None
    return found, vocab


def _expand_ranges(page_ranges, total: int) -> list[int]:
    if not page_ranges:
        return list(range(1, total + 1))
    pages: list[int] = []
    for a, b in page_ranges:
        pages.extend(range(max(1, a), min(total, b) + 1))
    return sorted(set(pages))


def analyze_pdf_papers(
    pdf_path: str,
    specialty: str,
    work_dir: str,
    on_chapter: Callable[[PapersChapter], None],
    page_ranges: Optional[list[tuple[int, int]]] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    render_images: bool = True,
) -> PapersStructure:
    """Processa o PDF página a página. Cada capítulo concluído é entregue a
    `on_chapter` (que deve gravá-lo em disco e descartar os blocos). Imagens
    vão direto para `work_dir/Images`. `page_ranges` (1-based, inclusivo),
    ex. [(20, 60), (110, 130)], limita o processamento para testes.
    `render_images=False` (auditoria só de texto): regiões de figura/quadro
    continuam detectadas e excluídas do fluxo, mas nada é rasterizado."""
    spec = get_specialty(specialty)
    images_dir = os.path.join(work_dir, "Images")
    os.makedirs(images_dir, exist_ok=True)
    structure = PapersStructure(title=spec["title"], specialty=specialty)
    t0 = time.time()

    doc = fitz.open(pdf_path)
    try:
        total = doc.page_count
        if render_images:
            structure.cover = _render_cover(doc, spec.get("cover_page", 1), images_dir)
        pages = _expand_ranges(page_ranges, total)
        skip = set(spec.get("skip_pages", []))

        def chapter_cb(ch: PapersChapter) -> None:
            on_chapter(ch)
            if progress_cb:
                progress_cb(f"Capítulo concluído: {ch.title} (p.{ch.first_page}–{ch.last_page})")

        flow = FlowBuilder(structure, chapter_cb, spec)
        flow.hy.compounds, flow.hy.vocab = _collect_compounds(doc, pages)
        analyzer = PageAnalyzer(doc, structure, spec, images_dir)
        analyzer.render_images = render_images
        prev_page = None
        for n, page_no in enumerate(pages, start=1):
            if page_no in skip:
                structure.stats["pagina_pulada_config"] += 1
                continue
            if prev_page is not None and page_no != prev_page + 1:
                # Intervalo não contíguo (teste): não emenda estruturas abertas
                # nem cola o trecho no capítulo anterior.
                flow._new_chapter(f"Trecho a partir da p.{page_no}", is_front=False, page=page_no)
                analyzer.open_region = None
            prev_page = page_no
            analyzer.process(page_no, flow)
            structure.pages_processed += 1
            if n % 25 == 0:
                fitz.TOOLS.store_shrink(100)  # esvazia o cache interno do MuPDF
                gc.collect()
                msg = f"página {page_no}/{total} ({n}/{len(pages)}), RSS={_rss_mb():.0f}MB, {time.time() - t0:.0f}s"
                logger.info("papers_progress", page=page_no, done=n, of=len(pages), rss_mb=round(_rss_mb(), 1))
                if progress_cb:
                    progress_cb(msg)
        flow.finish()
        structure.styles = {k: v.most_common(1)[0][0] for k, v in flow.obs.items() if v}
    finally:
        doc.close()

    logger.info("papers_analysis_done", pages=structure.pages_processed, chapters=len(structure.chapters),
                images=len(structure.images), hyphen_joins=len(structure.hyphen_joins),
                hyphen_kept=len(structure.hyphen_kept), seconds=round(time.time() - t0, 1),
                rss_mb=round(_rss_mb(), 1))
    return structure
