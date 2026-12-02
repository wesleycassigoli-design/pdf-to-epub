"""
epub_generator_papers.py
Gera EPUB3 reflow no template "Papers" a partir dos capítulos produzidos por
pdf_processor_papers.py. Completamente isolado de epub_generator*.py — nada
é importado dos outros templates (fontes/CSS/manifest montados aqui).

Estrutura gerada:
- mimetype
- META-INF/container.xml
- OEBPS/content.opf               (EPUB 3.0, cover-image + nav)
- OEBPS/nav.xhtml                 (hierárquico até o nível 3)
- OEBPS/toc.ncx                   (compatibilidade EPUB2, mesma hierarquia)
- OEBPS/Text/cover.xhtml
- OEBPS/Text/chNNN.xhtml          (1 por título de nível 1 + pré-textuais)
- OEBPS/Styles/brand_papers.css   (layout estático)
- OEBPS/Styles/papers_pdf.css     (cores/tamanhos/fontes LIDOS do PDF)
- OEBPS/Fonts/*.ttf               (LibreFranklin + BalooThambi2, OFL)
- OEBPS/Images/*

Memória: PapersEpubBuilder.add_chapter grava o XHTML do capítulo em disco
assim que o processador o entrega (os blocos são descartados em seguida); o
zip final é montado a partir dos arquivos em disco (zf.write, streaming).
"""

from __future__ import annotations

import os
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import structlog

from app.services.pdf_processor_papers import (
    _clean as _clean_text,
    PapersBlock,
    PapersChapter,
    PapersStructure,
    runs_to_html,
)

logger = structlog.get_logger()

_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
_FONTS_DIR = _ASSETS_DIR / "fonts" / "papers"
_CSS_PATH = Path(__file__).resolve().parent / "brand_papers.css"

_FONT_FILES = [
    "LibreFranklin-Light.ttf",
    "LibreFranklin-Regular.ttf",
    "LibreFranklin-Bold.ttf",
    "LibreFranklin-Italic.ttf",
    "LibreFranklin-BoldItalic.ttf",
    "BalooThambi2-Regular.ttf",
    "BalooThambi2-SemiBold.ttf",
    "BalooThambi2-Bold.ttf",
    "BalooThambi2-ExtraBold.ttf",
]

_NAV_MAX_LEVEL = 3


def _esc(t: str) -> str:
    return (t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def _xhtml_head(title: str, template: str) -> list[str]:
    # data-hub-template: o /reader lê isso pra desativar a edição no Papers
    # (o mode não fica salvo no banco).
    return [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<!DOCTYPE html>',
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="pt-BR" '
        f'xml:lang="pt-BR" data-hub-template="{_esc(template)}">',
        '<head>',
        '  <meta charset="utf-8"/>',
        f'  <title>{_esc(title)}</title>',
        '  <link href="../Styles/brand_papers.css" type="text/css" rel="stylesheet"/>',
        '  <link href="../Styles/papers_pdf.css" type="text/css" rel="stylesheet"/>',
        '</head>',
    ]


# ─── Corpo ────────────────────────────────────────────────────────────────────

class _Renderer:
    def __init__(self) -> None:
        self.out: list[str] = []
        # pilha de listas abertas: (profundidade, list_kind, ol_type, li_aberto)
        self.stack: list[list] = []

    def _close_li(self) -> None:
        if self.stack and self.stack[-1][3]:
            self.out.append("</li>")
            self.stack[-1][3] = False

    def close_lists(self, to_depth: int = -1) -> None:
        while self.stack and self.stack[-1][0] > to_depth:
            self._close_li()
            kind = self.stack[-1][1]
            self.out.append(f"</{kind}>")
            self.stack.pop()

    def li(self, b: PapersBlock) -> None:
        d = b.level
        # Fecha listas mais profundas
        self.close_lists(d)
        if self.stack and self.stack[-1][0] == d and (self.stack[-1][1] != b.list_kind or self.stack[-1][2] != b.ol_type):
            self.close_lists(d - 1)
        if not self.stack or self.stack[-1][0] < d:
            if b.list_kind == "ol":
                start = f' start="{b.ol_value}"' if b.ol_value and b.ol_value != 1 else ""
                cls = "lista-alfa" if b.ol_type == "a" else "lista-num"
                self.out.append(f'<ol class="{cls}" type="{b.ol_type}"{start}>')
            else:
                self.out.append('<ul class="lista">')
            self.stack.append([d, b.list_kind, b.ol_type, False])
        else:
            self._close_li()
        cls = f' class="{b.bullet_class}"' if b.bullet_class else ""
        self.out.append(f"<li{cls}>{runs_to_html(b.runs)}")
        self.stack[-1][3] = True

    def block(self, b: PapersBlock) -> None:
        if b.kind == "li":
            self.li(b)
            return
        self.close_lists()
        if b.kind == "heading":
            tag = f"h{min(b.level, 4)}"
            num = ""
            if b.number:
                num = f'<span class="hnum">{_esc(b.number)}{"." if b.level == 1 else ""}</span> '
            cls = ' class="sem-numero"' if not b.number else ""
            self.out.append(f'<{tag} id="{b.toc_id}"{cls}>{num}<span class="htxt">{runs_to_html(b.runs)}</span></{tag}>')
        elif b.kind == "anchor":
            self.out.append(f'<div id="{b.toc_id}" class="ancora"></div>')
        elif b.kind == "subtitle":
            self.out.append(f'<p class="autor">{runs_to_html(b.runs)}</p>')
        elif b.kind == "subhead":
            self.out.append(f'<p class="subhead">{runs_to_html(b.runs)}</p>')
        elif b.kind == "para":
            self.out.append(f"<p>{runs_to_html(b.runs)}</p>")
        elif b.kind == "callout":
            self.out.append(f'<p class="destaque" style="background-color: {b.fill}">{runs_to_html(b.runs)}</p>')
        elif b.kind == "titulo_bold":
            self.out.append(f'<p class="titulo-negrito">{runs_to_html(b.runs)}</p>')
        elif b.kind == "box":
            self.out.append('<div class="caixa">')
            if b.label:
                self.out.append(f'<p class="caixa-rotulo"><span class="caixa-icone">!</span>{_esc(b.label)}</p>')
            inner = _Renderer()
            for c in b.children:
                inner.block(c)
            inner.close_lists()
            self.out.extend(inner.out)
            self.out.append("</div>")
        elif b.kind == "figure":
            cls = "figura quadro" if b.label.startswith(("Quadro", "Tabela")) else "figura"
            if b.table:
                cls += " quadro-html"
            elif b.image:
                cls += f" {_figure_size_class(b)}"
            self.out.append(f'<figure class="{cls}" id="{_figure_id(b)}">')
            head = []
            if b.label and not b.label_hidden:
                head.append(f'<p class="fig-rotulo">{_esc(b.label)}</p>')
            if b.title_runs:
                head.append(f'<p class="fig-titulo">{runs_to_html(b.title_runs)}</p>')
            if b.table:
                # Rótulo + título + 1ª linha de dados num bloco que não quebra
                # (break-after: avoid entre <p> e <table> não é respeitado pelo
                # Chrome/epub.js em colunas); o resto da tabela segue numa 2ª
                # tabela com as mesmas colunas, visualmente contínua.
                first, rest = _table_html(b.table, split=True)
                self.out.append('<div class="quadro-inicio">')
                self.out.extend(head + first)
                self.out.append("</div>")
                self.out.extend(rest)
            elif b.image:
                self.out.extend(head)
                full_alt = (b.alt or "").strip()
                long_alt = len(full_alt) > _ALT_MAX or (bool(full_alt) and b.label.startswith(("Quadro", "Tabela")))
                if long_alt:
                    # texto longo: alt curto + texto completo acessível (<details>)
                    alt = _esc((b.label or "Figura") + ": texto completo logo abaixo da imagem")
                else:
                    alt = _esc(full_alt or b.label or "Figura")
                # max-width (não width): a imagem nunca passa da largura que tinha
                # na coluna do PDF, e pode encolher por altura (max-height no CSS).
                decl = [f"max-width: {b.width_pct:g}% !important"] if b.width_pct else []
                if "fig-pagina" in cls:
                    decl.append(f"max-height: min(80vh, calc(100vh - {_text_reserve_em(b):.1f}em)) !important")
                style = f' style="{"; ".join(decl)}"' if decl else ""
                self.out.append(f'<div class="fig-imagem"><img src="../Images/{b.image}" alt="{alt}"{style}/></div>')
                if long_alt:
                    self.out.append(f'<details class="fig-texto"><summary>Texto da figura</summary><p>{_esc(full_alt)}</p></details>')
            if b.continua:
                self.out.append('<p class="continua">(Continua)</p>')
            if b.caption_runs:
                self.out.append(f'<figcaption class="fig-fonte">{runs_to_html(b.caption_runs)}</figcaption>')
            self.out.append("</figure>")


_ALT_MAX = 250   # acima disso o texto vai em <details>, não no atributo alt

_FIG_IDS: set[str] = set()

# Classificação de tamanho das figuras em imagem (inclui os quadros que caíram
# no fallback de imagem). Altura relativa = altura exibida / largura da coluna
# do leitor = (width_pct/100) × (altura/largura do arquivo). Referência: uma
# coluna do /reader em tela larga com 2 colunas (~1860×840) tem altura ≈ 0,95×
# a largura — o pior caso (no celular a página é ~2× mais alta que larga).
_PAGE_ASPECT_REF = 0.95
_FIG_ALTA = 0.40     # > 40% da altura de uma página
_FIG_PAGINA = 0.85   # > 85% da altura de uma página → começa em página própria
_FIG_CLASS_LOG: list[tuple[str, int, str, float]] = []  # (classe, página, rótulo, fração)


def _text_reserve_em(b: PapersBlock) -> float:
    """Altura (em) a reservar para rótulo + título + legenda + margens, para a
    imagem de uma fig-pagina caber com eles na mesma página. Estimativa de
    linhas para a coluna estreita do celular (~400px), o pior caso."""
    import math
    from app.services.pdf_processor_papers import runs_plain
    title = len(runs_plain(b.title_runs)) if b.title_runs else 0
    caption = len(runs_plain(b.caption_runs)) if b.caption_runs else 0
    em = 4.5                                   # margens do figure/parágrafos + linha de base da imagem + respiro
    em += 1.6 if b.label else 0                # rótulo
    em += math.ceil(title / 22) * 2.3 if title else 0      # título (~1.5em, 22 car./linha medido no celular)
    em += math.ceil(caption / 60) * 1.05 if caption else 0  # legenda (0.75em, 60 car./linha)
    em += 1.4 if b.continua else 0
    return em


def _figure_size_class(b: PapersBlock) -> str:
    if not b.image_w or not b.image_h:
        cls, frac = "fig-normal", 0.0
    else:
        rel_h = (b.width_pct or 100.0) / 100.0 * (b.image_h / b.image_w)
        frac = rel_h / _PAGE_ASPECT_REF
        cls = "fig-pagina" if frac > _FIG_PAGINA else ("fig-alta" if frac > _FIG_ALTA else "fig-normal")
    _FIG_CLASS_LOG.append((cls, b.page, b.label or f"(sem legenda, p.{b.page})", round(frac, 2)))
    return cls


def _figure_id(b: PapersBlock) -> str:
    """id estável para âncora: "quadro-8-4", "quadro-8-4-cont", "figura-p55"."""
    if b.label:
        base = b.label.lower().replace(" (continuação)", "-cont").replace(" ", "-").replace(".", "-")
    else:
        base = f"figura-p{b.page}"
    fid, n = base, 1
    while fid in _FIG_IDS:
        n += 1
        fid = f"{base}-{n}"
    _FIG_IDS.add(fid)
    return fid


def _cell_html(runs) -> str:
    # Quebra de linha entre itens de uma célula (ex.: lista de sinais) vem
    # como "\n" no texto dos runs — vira <br/> depois do escape.
    return runs_to_html(runs).strip().replace(chr(10), "<br/>")


def _first_split(rows: list[list[dict]]) -> int:
    """Índice da 1ª fronteira de linha, depois da 1ª linha de dados, que
    nenhum rowspan atravessa (0 = não dá pra dividir)."""
    first_data = next((i for i, r in enumerate(rows) if any(not c["th"] for c in r)), None)
    if first_data is None:
        return 0
    open_until = 0  # linhas cobertas por rowspans já abertos (exclusivo)
    for i, row in enumerate(rows):
        if i > first_data and i >= open_until:
            return i if i < len(rows) else 0
        for c in row:
            open_until = max(open_until, i + c["rowspan"])
    return 0


def _table_open(table: dict, cls: str = "quadro") -> list[str]:
    out = [f'<table class="{cls}">', "<colgroup>"]
    out += [f'<col style="width: {w:g}%"/>' for w in table["col_widths"]]
    out.append("</colgroup>")
    return out


def _row_html(row: list[dict]) -> str:
    cells = []
    for c in row:
        tag = "th" if c["th"] else "td"
        attrs = ""
        if c["colspan"] > 1:
            attrs += f' colspan="{c["colspan"]}"'
        if c["rowspan"] > 1:
            attrs += f' rowspan="{c["rowspan"]}"'
        style = []
        if c["bg"]:
            style.append(f"background-color: {c['bg']}")  # cor lida do PDF
        if c["fg"] and c["fg"] != "#231f20":
            style.append(f"color: {c['fg']}")
        if style:
            attrs += f' style="{"; ".join(style)}"'
        cells.append(f"<{tag}{attrs}>{_cell_html(c['runs'])}</{tag}>")
    return "<tr>" + "".join(cells) + "</tr>"


def _table_html(table: dict, split: bool = False):
    """Sem split: lista de linhas HTML. Com split: (início, resto) — o início
    (notas de cima + cabeçalho + 1ª linha de dados) fica junto do título."""
    notes_before = [f'<p class="fig-nota">{runs_to_html(n)}</p>' for n in table.get("notes_before", [])]
    notes_after = [f'<p class="fig-nota">{runs_to_html(n)}</p>' for n in table.get("notes_after", [])]
    rows = table["rows"]
    k = _first_split(rows) if split else 0
    if split and k:
        first = notes_before + _table_open(table, "quadro quadro-parte1") + [_row_html(r) for r in rows[:k]] + ["</table>"]
        rest = _table_open(table, "quadro quadro-parte2") + [_row_html(r) for r in rows[k:]] + ["</table>"] + notes_after
        return first, rest
    whole = notes_before + _table_open(table) + [_row_html(r) for r in rows] + ["</table>"] + notes_after
    return (whole, []) if split else whole


def _chapter_xhtml(ch: PapersChapter, template: str) -> str:
    lines = _xhtml_head(ch.title, template)
    body_cls = "pretextual" if ch.is_front else "capitulo"
    lines.append(f'<body class="{body_cls}">')
    lines.append('<section epub:type="chapter">')
    r = _Renderer()
    for b in ch.blocks:
        r.block(b)
    r.close_lists()
    lines.extend(r.out)
    lines.append("</section>")
    lines.append("</body>")
    lines.append("</html>")
    return "\n".join(lines)


# ─── CSS dinâmico (valores lidos do PDF) ─────────────────────────────────────

def _font_weight(font_name: str) -> int:
    f = font_name or ""
    if "ExtraBold" in f:
        return 800
    if "SemiBold" in f:
        return 600
    if "Bold" in f:
        return 700
    if "Light" in f:
        return 300
    return 400


def _family(font_name: str) -> str:
    return '"BalooThambi2", sans-serif' if "Baloo" in (font_name or "") else '"LibreFranklin", sans-serif'


def _em(size: float, body: float, cap: float) -> str:
    if not size or not body:
        return "1em"
    return f"{min(size / body, cap):.2f}em"


def _pdf_css(styles: dict) -> str:
    g = styles.get
    body = float(g("body_size", 8.5) or 8.5)
    css: list[str] = ["/* Gerado a partir do PDF de origem (cores, tamanhos e pesos observados). */"]
    if "h1_num_color" in styles:
        css.append(f"ol.sumario li.sum-n1 > a, h1.sumario-titulo {{ color: {g('h1_num_color')}; }}")
    caps = {1: 2.6, 2: 1.75, 3: 1.4, 4: 1.2}
    for lvl in (1, 2, 3, 4):
        if f"h{lvl}_size" not in styles:
            continue
        sel = f"h{lvl}"
        css.append(f"{sel} {{ font-size: {_em(g(f'h{lvl}_size'), body, caps[lvl])}; "
                   f"color: {g(f'h{lvl}_text_color')}; font-family: {_family(g(f'h{lvl}_text_font'))}; "
                   f"font-weight: {_font_weight(g(f'h{lvl}_text_font'))}; }}")
        css.append(f"{sel} .hnum {{ color: {g(f'h{lvl}_num_color')}; "
                   f"font-weight: {_font_weight(g(f'h{lvl}_num_font'))}; }}")
    if "h1u_color" in styles:
        css.append(f"h1.sem-numero {{ color: {g('h1u_color')}; font-size: {_em(g('h1u_size'), body, 2.2)}; }}")
    if "subtitle_color" in styles:
        css.append(f"p.autor {{ color: {g('subtitle_color')}; font-size: {_em(g('subtitle_size'), body, 1.5)}; }}")
    if "subhead_color" in styles:
        css.append(f"p.subhead {{ color: {g('subhead_color')}; font-size: {_em(g('subhead_size'), body, 1.4)}; }}")
    for b in ("b1", "b2", "b3", "b4"):
        if f"{b}_color" in styles:
            css.append(f"li.{b}::before {{ color: {g(f'{b}_color')}; }}")
    if "box_fill" in styles:
        css.append(f"div.caixa {{ background-color: {g('box_fill')}; }}")
    if "box_label_color" in styles:
        css.append(f"p.caixa-rotulo {{ color: {g('box_label_color')}; }}")
        css.append(f"span.caixa-icone {{ background-color: {g('box_label_color')}; }}")
    if "figtitle_color" in styles:
        css.append(f"p.fig-titulo {{ color: {g('figtitle_color')}; font-size: {_em(g('figtitle_size'), body, 1.5)}; }}")
    return "\n".join(css) + "\n"


# ─── Nav / NCX / OPF ──────────────────────────────────────────────────────────

def _nav_tree(chapters: list[dict]) -> list[dict]:
    """Árvore [{text, href, children}] até _NAV_MAX_LEVEL."""
    roots: list[dict] = []
    for ch in chapters:
        stack: list[tuple[int, dict]] = []
        for level, text, toc_id in ch["toc"]:
            if level > _NAV_MAX_LEVEL:
                continue
            node = {"text": text, "href": f"Text/{ch['filename']}#{toc_id}", "children": []}
            while stack and stack[-1][0] >= level:
                stack.pop()
            if stack:
                stack[-1][1]["children"].append(node)
            else:
                roots.append(node)
            stack.append((level, node))
        if not ch["toc"]:
            roots.append({"text": ch["title"], "href": f"Text/{ch['filename']}", "children": []})
    return roots


def _nav_ol(nodes: list[dict], indent: str = "    ") -> list[str]:
    out = [f"{indent}<ol>"]
    for n in nodes:
        out.append(f'{indent}  <li><a href="{_esc(n["href"])}">{_esc(n["text"])}</a>')
        if n["children"]:
            out.extend(_nav_ol(n["children"], indent + "    "))
        out.append(f"{indent}  </li>")
    out.append(f"{indent}</ol>")
    return out


# ─── Sumário gerado ───────────────────────────────────────────────────────────
# O PDF não tem outline nem links internos, e as p.7–11 (Sumário impresso) são
# descartadas; este Sumário clicável é gerado a partir dos títulos detectados
# (nível 1 = capítulos, incluindo REFERÊNCIAS; nível 2 = seções).

_SUMARIO_FILE = "sumario.xhtml"
_SUMARIO_ID = "sumario"


def _sumario_entries(chapters: list[dict]) -> list[dict]:
    """[{text, href, children: [{text, href}]}] — só capítulos do miolo."""
    out: list[dict] = []
    for ch in chapters:
        if ch.get("is_front") or ch.get("generated"):
            continue
        current = None
        for level, text, toc_id in ch["toc"]:
            label = " ".join(_clean_text(text).split())
            href = f"{ch['filename']}#{toc_id}"
            if level == 1:
                current = {"text": label, "href": href, "children": []}
                out.append(current)
            elif level == 2:
                if current is None:  # trecho sem título de capítulo (intervalo de teste)
                    current = {"text": ch["title"], "href": ch["filename"], "children": []}
                    out.append(current)
                current["children"].append({"text": label, "href": href})
    return out


def _sumario_xhtml(title: str, entries: list[dict], template: str) -> str:
    lines = _xhtml_head("Sumário", template)
    lines.append('<body class="sumario">')
    lines.append(f'<section epub:type="toc" id="{_SUMARIO_ID}">')
    lines.append('<h1 class="sumario-titulo">Sumário</h1>')
    lines.append('<ol class="sumario">')
    for e in entries:
        lines.append(f'<li class="sum-n1"><a href="{_esc(e["href"])}">{_esc(e["text"])}</a>')
        if e["children"]:
            lines.append('<ol class="sumario-secoes">')
            for c in e["children"]:
                lines.append(f'<li class="sum-n2"><a href="{_esc(c["href"])}">{_esc(c["text"])}</a></li>')
            lines.append("</ol>")
        lines.append("</li>")
    lines.append("</ol>")
    lines.append("</section>")
    lines.append("</body>")
    lines.append("</html>")
    return "\n".join(lines)


def _with_sumario(chapters: list[dict]) -> list[dict]:
    """Ordem da spine: pré-textuais → Sumário → miolo."""
    item = {"filename": _SUMARIO_FILE, "title": "Sumário", "toc": [(1, "Sumário", _SUMARIO_ID)],
            "is_front": True, "generated": True}
    i = next((k for k, ch in enumerate(chapters) if not ch.get("is_front")), len(chapters))
    return chapters[:i] + [item] + chapters[i:]


def _make_nav(title: str, tree: list[dict], has_cover: bool) -> str:
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<!DOCTYPE html>',
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="pt-BR" xml:lang="pt-BR">',
        '<head><meta charset="utf-8"/><title>Sumário</title>',
        '  <link href="Styles/brand_papers.css" type="text/css" rel="stylesheet"/></head>',
        '<body class="nav">',
        '  <nav epub:type="toc" id="toc">',
        '    <h1>Sumário</h1>',
    ]
    lines.extend(_nav_ol(tree))
    lines.append("  </nav>")
    if has_cover:
        lines.append('  <nav epub:type="landmarks" hidden="hidden"><ol>'
                     '<li><a epub:type="cover" href="Text/cover.xhtml">Capa</a></li></ol></nav>')
    lines.append("</body></html>")
    return "\n".join(lines)


def _make_ncx(book_uid: str, title: str, tree: list[dict]) -> str:
    counter = [0]

    def points(nodes: list[dict], indent: str) -> list[str]:
        out = []
        for n in nodes:
            counter[0] += 1
            i = counter[0]
            out.append(f'{indent}<navPoint id="np{i}" playOrder="{i}"><navLabel><text>{_esc(n["text"])}</text></navLabel>'
                       f'<content src="{_esc(n["href"])}"/>')
            out.extend(points(n["children"], indent + "  "))
            out.append(f"{indent}</navPoint>")
        return out

    body = "\n".join(points(tree, "    "))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head>
    <meta name="dtb:uid" content="{book_uid}"/>
    <meta name="dtb:depth" content="{_NAV_MAX_LEVEL}"/>
    <meta name="dtb:totalPageCount" content="0"/>
    <meta name="dtb:maxPageNumber" content="0"/>
  </head>
  <docTitle><text>{_esc(title)}</text></docTitle>
  <navMap>
{body}
  </navMap>
</ncx>"""


def _media_type(fname: str) -> str:
    ext = fname.rsplit(".", 1)[-1].lower()
    return {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
            "svg": "image/svg+xml", "webp": "image/webp"}.get(ext, "application/octet-stream")


def _make_opf(book_uid: str, title: str, chapters: list[dict], images: list[str], cover: str | None) -> str:
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css-brand" href="Styles/brand_papers.css" media-type="text/css"/>',
        '<item id="css-pdf" href="Styles/papers_pdf.css" media-type="text/css"/>',
    ]
    spine = []
    if cover:
        items.append('<item id="cover-page" href="Text/cover.xhtml" media-type="application/xhtml+xml"/>')
        items.append(f'<item id="cover-image" href="Images/{cover}" media-type="{_media_type(cover)}" properties="cover-image"/>')
        spine.append('<itemref idref="cover-page" linear="yes"/>')
    for ch in chapters:
        cid = ch["filename"].rsplit(".", 1)[0]
        items.append(f'<item id="{cid}" href="Text/{ch["filename"]}" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="{cid}"/>')
    for f in _FONT_FILES:
        items.append(f'<item id="font-{f.rsplit(".", 1)[0]}" href="Fonts/{f}" media-type="font/ttf"/>')
    for f in images:
        if f == cover:
            continue
        items.append(f'<item id="img-{f.rsplit(".", 1)[0]}" href="Images/{f}" media-type="{_media_type(f)}"/>')
    manifest = "\n    ".join(items)
    spine_s = "\n    ".join(spine)
    cover_meta = '\n    <meta name="cover" content="cover-image"/>' if cover else ""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<package version="3.0" unique-identifier="BookId" xmlns="http://www.idpf.org/2007/opf" xml:lang="pt-BR">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="BookId">{book_uid}</dc:identifier>
    <dc:title>{_esc(title)}</dc:title>
    <dc:language>pt-BR</dc:language>
    <dc:publisher>Afya</dc:publisher>
    <meta property="dcterms:modified">{modified}</meta>{cover_meta}
  </metadata>
  <manifest>
    {manifest}
  </manifest>
  <spine toc="ncx">
    {spine_s}
  </spine>
</package>"""


def _cover_xhtml(title: str, cover: str, template: str) -> str:
    return "\n".join(_xhtml_head(title, template)[:-3] + [
        '  <link href="../Styles/brand_papers.css" type="text/css" rel="stylesheet"/>',
        '</head>',
        '<body class="capa">',
        f'<div class="capa"><img src="../Images/{cover}" alt="{_esc(title)}"/></div>',
        '</body></html>',
    ])


# ─── Builder ──────────────────────────────────────────────────────────────────

class PapersEpubBuilder:
    """Recebe capítulos do processador e grava cada XHTML em disco na hora."""

    def __init__(self, work_dir: str, template: str):
        _FIG_IDS.clear()
        _FIG_CLASS_LOG.clear()
        self.work_dir = work_dir
        self.template = template  # mode do backend, ex. "papers_pediatria"
        self.text_dir = os.path.join(work_dir, "Text")
        os.makedirs(self.text_dir, exist_ok=True)

    def add_chapter(self, ch: PapersChapter) -> None:
        path = os.path.join(self.text_dir, ch.filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(_chapter_xhtml(ch, self.template))
        ch.blocks.clear()

    def finalize(self, structure: PapersStructure, output_path: str) -> str:
        book_uid = f"urn:uuid:{uuid.uuid4()}"
        title = structure.title
        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
        cover = structure.cover.filename if structure.cover else None
        images = [img.filename for img in structure.images]
        if cover:
            images.append(cover)
        spine_chapters = _with_sumario(structure.chapters)
        sumario_node = {"text": "Sumário", "href": f"Text/{_SUMARIO_FILE}#{_SUMARIO_ID}", "children": []}
        tree = [sumario_node] + _nav_tree(structure.chapters)  # "Sumário" é a 1ª entrada do nav/NCX

        with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
""")
            zf.writestr("OEBPS/content.opf", _make_opf(book_uid, title, spine_chapters, images, cover))
            zf.writestr("OEBPS/nav.xhtml", _make_nav(title, tree, bool(cover)))
            zf.writestr("OEBPS/toc.ncx", _make_ncx(book_uid, title, tree))
            zf.writestr("OEBPS/Styles/brand_papers.css", _CSS_PATH.read_text(encoding="utf-8"))
            zf.writestr("OEBPS/Styles/papers_pdf.css", _pdf_css(structure.styles))
            if cover:
                zf.writestr("OEBPS/Text/cover.xhtml", _cover_xhtml(title, cover, self.template))
            zf.writestr(f"OEBPS/Text/{_SUMARIO_FILE}",
                        _sumario_xhtml(title, _sumario_entries(structure.chapters), self.template))
            for ch in structure.chapters:
                zf.write(os.path.join(self.text_dir, ch["filename"]), f"OEBPS/Text/{ch['filename']}")
            for f in _FONT_FILES:
                zf.write(_FONTS_DIR / f, f"OEBPS/Fonts/{f}")
            img_dir = os.path.join(self.work_dir, "Images")
            for f in images:
                # PNG/JPEG já comprimidos: STORED evita gastar CPU à toa.
                zf.write(os.path.join(img_dir, f), f"OEBPS/Images/{f}", compress_type=zipfile.ZIP_STORED)

        counts = {c: sum(1 for x in _FIG_CLASS_LOG if x[0] == c) for c in ("fig-normal", "fig-alta", "fig-pagina")}
        self.figure_classes = list(_FIG_CLASS_LOG)
        logger.info("papers_figure_classes", **counts,
                    fig_pagina=[f"p.{pg} {lbl} ({frac:.0%})" for c, pg, lbl, frac in _FIG_CLASS_LOG if c == "fig-pagina"])
        logger.info("epub_papers_built", path=output_path, chapters=len(structure.chapters),
                    images=len(images), size_mb=round(os.path.getsize(output_path) / 1e6, 2))
        return output_path
