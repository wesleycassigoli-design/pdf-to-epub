"""
epub_generator_medcel.py
Gera EPUB3 no padrão Medcel a partir de DocxStructure.

Isolamento: este módulo NÃO importa nada de epub_generator.py (Fiel/Texto). O CSS vem de
brand_medcel.css (próprio do Medcel) e as fontes AfyaSans são escritas aqui mesmo.

Estrutura gerada:
- mimetype
- META-INF/container.xml
- OEBPS/content.opf
- OEBPS/nav.xhtml            (h2/h3 aninhados)
- OEBPS/toc.ncx              (h2/h3 aninhados)
- OEBPS/styles/brand.css        (@font-face + CSS de marca — parte 1 de brand_medcel.css)
- OEBPS/styles/brand-extras.css (zoom/hr/botão/tabela/alerta/referência — parte 2 de brand_medcel.css)
- OEBPS/fonts/*.ttf             (fontes AfyaSans embutidas)
- OEBPS/Text/chapter.xhtml  (documento único)
- OEBPS/Images/img001.jpg   (imagens extraídas)
"""

import os
import re
import uuid
import base64
import zipfile
from datetime import datetime, timezone
from pathlib import Path
import structlog
from app.services.docx_processor import DocxStructure, DocxSection, DocxBlock, DocxImage

logger = structlog.get_logger()


# Destino do botão "VOLTAR AO INÍCIO" = link padrão EPUB para o id "topo" do próprio capítulo.
# Testado no epub.js 0.3.93 (o mesmo do /reader): "#topo" é válido (validate_epub OK) mas o epub.js
# NÃO navega com ele (trata "#x" como id de spine -> "No Section Found"); "chapter.xhtml#topo" e
# "../Text/…" também não navegam; "/OEBPS/Text/chapter.xhtml#topo" navega no epub.js, porém é
# reprovado pelo validate_epub ("link quebrado") e não é garantido em leitores externos.
VOLTAR_HREF = "#topo"


# ─── Marca Medcel/Afya: fontes e CSS próprios ────────────────────────────────

_FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "ttf"
_BRAND_CSS_FILE = Path(__file__).resolve().parent / "brand_medcel.css"
_EXTRAS_MARKER = "/* ==== EXTRAS ==== */"

# (arquivo, font-family, font-weight, font-style)
_FONT_FACES = [
    ("AfyaSans-Regular.ttf", "AfyaSans-Regular", "normal", "normal"),
    ("AfyaSans-Bold.ttf", "AfyaSans-Bold", "bold", "normal"),
    ("AfyaSans-ExtraBold.ttf", "AfyaSans-ExtraBold", "bold", "normal"),
    ("AfyaSans-Light.ttf", "AfyaSans-Light", "normal", "normal"),
    ("AfyaSans-Italic.ttf", "AfyaSans-Italic", "normal", "italic"),
    ("AfyaSans-BoldItalic.ttf", "AfyaSans-BoldItalic", "bold", "italic"),
    ("AfyaSans-ExtraBoldItalic.ttf", "AfyaSans-ExtraBoldItalic", "bold", "italic"),
    ("AfyaSans-LightItalic.ttf", "AfyaSans-LightItalic", "normal", "italic"),
]


def _font_face_css() -> str:
    rules = []
    for filename, family, weight, style in _FONT_FACES:
        rules.append(f"""@font-face {{
  font-family: "{family}";
  font-weight: {weight};
  font-style: {style};
  src: url("../fonts/{filename}");
}}""")
    return "\n".join(rules) + "\n"


def _brand_css_parts() -> tuple[str, str]:
    """(brand.css, brand-extras.css) a partir de brand_medcel.css."""
    raw = _BRAND_CSS_FILE.read_text(encoding="utf8")
    base, _, extras = raw.partition(_EXTRAS_MARKER)
    return _font_face_css() + "\n" + base.strip() + "\n", extras.strip() + "\n"


def _brand_manifest_items() -> str:
    items = [
        '<item id="brand-css" href="styles/brand.css" media-type="text/css"/>',
        '<item id="brand-extras-css" href="styles/brand-extras.css" media-type="text/css"/>',
    ]
    items += [
        f'<item id="font-{idx}" href="fonts/{filename}" media-type="application/vnd.ms-opentype"/>'
        for idx, (filename, _, _, _) in enumerate(_FONT_FACES)
    ]
    return "\n    ".join(items)


def _write_brand_assets(zf: zipfile.ZipFile) -> None:
    brand, extras = _brand_css_parts()
    zf.writestr("OEBPS/styles/brand.css", brand)
    zf.writestr("OEBPS/styles/brand-extras.css", extras)
    for filename, _, _, _ in _FONT_FACES:
        zf.write(_FONTS_DIR / filename, f"OEBPS/fonts/{filename}")


# ─── Helpers XML ─────────────────────────────────────────────────────────────

def _escape_xml(text: str) -> str:
    return (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))


def _make_container_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""


# ─── Âncoras (ids únicos e estáveis) ──────────────────────────────────────────

_H3_NUMBER = re.compile(r"^(\d+(?:\.\d+)+)")


def _section_id(section: DocxSection) -> str:
    return section.anchor or f"sec{section.number:02d}"


def _assign_anchors(structure: DocxStructure) -> None:
    """Dá a cada h3 um id único e estável: sec04-4-1-1 (id da seção + número da subseção).
    Número repetido no documento ganha sufixo -2, -3… (nunca há dois ids iguais)."""
    used: set[str] = {"topo", "referencias"}
    for section in structure.sections:
        # id da seção = número que está no título ("4 ETIOLOGIA" -> sec04); sem número, a ordem.
        m = re.match(r"\s*(\d+)", section.title or "")
        base_sec = f"sec{int(m.group(1)):02d}" if m else f"sec{section.number:02d}"
        sec_id, n = base_sec, 2
        while sec_id in used:
            sec_id = f"{base_sec}-{n}"
            n += 1
        section.anchor = sec_id
        used.add(sec_id)
        for block in section.blocks:
            if block.block_type != "h3":
                continue
            m = _H3_NUMBER.match(block.content.strip())
            base = f"{sec_id}-{m.group(1).replace('.', '-')}" if m else f"{sec_id}-sub"
            anchor, n = base, 2
            while anchor in used:
                anchor = f"{base}-{n}"
                n += 1
            used.add(anchor)
            block.anchor = anchor


# ─── HTML do capítulo ─────────────────────────────────────────────────────────

def _next_edit_id(edit_counter: list[int]) -> str:
    """Contador sequencial global de data-edit-id, usado pelo editor (/reader/[id])
    pra endereçar de forma estável cada elemento editável (p/h2/h3/li/img)."""
    edit_counter[0] += 1
    return f"p-{edit_counter[0]}"


def _block_to_html(block: DocxBlock, edit_counter: list[int]) -> str:
    if block.block_type == "paragraph":
        return f'<p data-edit-id="{_next_edit_id(edit_counter)}">{block.content}</p>\n'

    if block.block_type == "destaque":
        # Caixa de destaque ("#importante"). Tag sozinha no DOCX: a tag (se visível) vem antes do
        # parágrafo, ambos dentro da caixa. Tag no meio do texto: a caixa envolve o parágrafo todo.
        from app.services.docx_processor import IMPORTANTE_TAG_VISIBLE
        tag = "<b2>#importante</b2>\n" if (block.standalone_tag and IMPORTANTE_TAG_VISIBLE) else ""
        return (f'<div class="destaque">\n{tag}'
                f'<p data-edit-id="{_next_edit_id(edit_counter)}">{block.content}</p>\n</div>\n')

    if block.block_type == "h3":
        anchor = f' id="{block.anchor}"' if block.anchor else ""
        return f'<h3{anchor} data-edit-id="{_next_edit_id(edit_counter)}">{_escape_xml(block.content)}</h3>\n'

    if block.block_type == "list_item":
        level = block.level or 0
        if level >= 3:
            return f'<ol class="nivel4"><li data-edit-id="{_next_edit_id(edit_counter)}"><b2>○</b2> {block.content}</li></ol>\n'
        if level == 2:
            return f'<ol class="nivel3"><li data-edit-id="{_next_edit_id(edit_counter)}"><b2>○</b2> {block.content}</li></ol>\n'
        if level == 1:
            return f'<ol class="nivel2"><li data-edit-id="{_next_edit_id(edit_counter)}"><b2>○</b2> {block.content}</li></ol>\n'
        return f'<ol><li data-edit-id="{_next_edit_id(edit_counter)}"><b2>●</b2> {block.content}</li></ol>\n'

    if block.block_type == "alert":
        return f'<div class="alert-box">{block.content}</div>\n'

    if block.block_type == "table":
        return block.raw_html + "\n"

    if block.block_type == "image" and block.image:
        img = block.image
        caption_html = f'<h5>{_escape_xml(img.caption)}</h5>\n' if img.caption else ""
        source_html = f'<p class="fonte">{_escape_xml(img.source)}</p>\n' if img.source else ""
        return (
            f'<div class="zoom">\n'
            f'{caption_html}'
            f'  <img data-edit-id="{_next_edit_id(edit_counter)}" src="../Images/{img.filename}" alt="{_escape_xml(img.caption or img.filename)}"/>\n'
            f'{source_html}'
            f'</div>\n'
        )

    return ""


def _build_chapter_xhtml(structure: DocxStructure) -> str:
    """Monta o XHTML completo do capítulo no padrão Medcel."""
    _assign_anchors(structure)
    edit_counter = [0]
    lines = []
    lines.append('<?xml version="1.0" encoding="UTF-8"?>')
    lines.append('<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN"')
    lines.append('  "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">')
    lines.append('<html xmlns="http://www.w3.org/1999/xhtml">')
    lines.append('<head>')
    lines.append(f'  <title>{_escape_xml(structure.title)}</title>')
    lines.append('  <link href="../styles/brand.css" type="text/css" rel="stylesheet"/>')
    lines.append('  <link href="../styles/brand-extras.css" type="text/css" rel="stylesheet"/>')
    lines.append('</head>')
    lines.append('<body>')

    # Cabeçalho — texto em CAIXA ALTA real (não confiamos só no CSS text-transform,
    # pois alguns leitores de EPUB — ex: Google Play Books — ignoram essa propriedade
    # e aplicam o tema próprio do app por cima da formatação original). O id "topo" é o
    # destino do botão "VOLTAR AO INÍCIO".
    lines.append(f'<div class="capitulo" id="topo">{_escape_xml(structure.title).upper()}</div>')
    if structure.authors:
        lines.append(f'<div class="nome_autor">{_escape_xml(structure.authors)}</div>')
    lines.append('<hr/>')

    # Seções
    for section in structure.sections:
        if section.title:
            lines.append(f'<h2 id="{_section_id(section)}" data-edit-id="{_next_edit_id(edit_counter)}">{_escape_xml(section.title).upper()}</h2>')

        for block in section.blocks:
            lines.append(_block_to_html(block, edit_counter))

    # Referências
    if structure.references:
        lines.append('<hr/>')
        lines.append('<h3 class="referencias" id="referencias">REFERÊNCIAS</h3>')
        for ref in structure.references:
            lines.append(f'<p class="referencia" data-edit-id="{_next_edit_id(edit_counter)}">{ref}</p>')

    # Botão voltar
    lines.append('<hr/>')
    lines.append('<div class="sumario">')
    # Link estilizado como botão (um <button> dentro do <a> não navega no epub.js).
    lines.append('  <p style="text-align: center;">')
    lines.append(f'    <a class="button1" href="{VOLTAR_HREF}">VOLTAR AO INÍCIO</a>')
    lines.append('  </p>')
    lines.append('</div>')

    lines.append('</body>')
    lines.append('</html>')

    return "\n".join(lines)


# ─── Sumário (h2 → h3 → h3 aninhados) ─────────────────────────────────────────

def _toc_tree(structure: DocxStructure) -> list[dict]:
    """Árvore do sumário: h2 (seções) > h3 (4.1) > h3 (4.1.1)…, na ordem do documento.
    Cada nó: {label, href, children}. REFERÊNCIAS entra no fim, no nível raiz."""
    root: list[dict] = []
    for section in structure.sections:
        if not (section.title and section.number > 0):
            continue
        sec_node = {"label": section.title.upper(), "href": f"Text/chapter.xhtml#{_section_id(section)}", "children": []}
        root.append(sec_node)
        stack: list[tuple[int, dict]] = []   # (profundidade do h3, nó)
        for block in section.blocks:
            if block.block_type != "h3" or not block.anchor:
                continue
            m = _H3_NUMBER.match(block.content.strip())
            depth = (m.group(1).count(".") + 1) if m else 2
            node = {"label": block.content.strip(), "href": f"Text/chapter.xhtml#{block.anchor}", "children": []}
            while stack and stack[-1][0] >= depth:
                stack.pop()
            (stack[-1][1]["children"] if stack else sec_node["children"]).append(node)
            stack.append((depth, node))
    if structure.references:
        root.append({"label": "REFERÊNCIAS", "href": "Text/chapter.xhtml#referencias", "children": []})
    return root


def _nav_li(node: dict, indent: str) -> str:
    inner = f'<a href="{node["href"]}">{_escape_xml(node["label"])}</a>'
    if node["children"]:
        kids = "\n".join(_nav_li(c, indent + "    ") for c in node["children"])
        return f'{indent}<li>{inner}\n{indent}  <ol>\n{kids}\n{indent}  </ol>\n{indent}</li>'
    return f'{indent}<li>{inner}</li>'


def _make_nav_xhtml(title: str, tree: list[dict]) -> str:
    if tree:
        nav_items = "\n".join(_nav_li(n, "      ") for n in tree)
    else:
        nav_items = '      <li><a href="Text/chapter.xhtml">Início</a></li>'

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><meta charset="UTF-8"/><title>{_escape_xml(title)}</title></head>
<body>
  <nav epub:type="toc"><h1>Conteúdo</h1>
    <ol>
{nav_items}
    </ol>
  </nav>
</body>
</html>"""


def _make_toc_ncx(book_id: str, title: str, tree: list[dict]) -> str:
    order = [0]

    def point(node: dict, indent: str) -> str:
        order[0] += 1
        n = order[0]
        kids = "".join("\n" + point(c, indent + "  ") for c in node["children"])
        return (f'{indent}<navPoint id="nav{n}" playOrder="{n}">\n'
                f'{indent}  <navLabel><text>{_escape_xml(node["label"])}</text></navLabel>\n'
                f'{indent}  <content src="{node["href"]}"/>{kids}\n'
                f'{indent}</navPoint>')

    if tree:
        nav_map = "\n".join(point(n, "  ") for n in tree)
    else:
        nav_map = f"""  <navPoint id="nav1" playOrder="1">
    <navLabel><text>{_escape_xml(title)}</text></navLabel>
    <content src="Text/chapter.xhtml"/>
  </navPoint>"""

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="urn:uuid:{book_id}"/></head>
  <docTitle><text>{_escape_xml(title)}</text></docTitle>
  <navMap>
{nav_map}
  </navMap>
</ncx>"""


# ─── OPF ─────────────────────────────────────────────────────────────────────

def _make_content_opf(book_id: str, title: str, images: list[DocxImage]) -> str:
    uid = f"urn:uuid:{book_id}"
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    img_manifest = "\n    ".join([
        f'<item id="img{i+1:03d}" href="Images/{img.filename}" media-type="{img.media_type}"/>'
        for i, img in enumerate(images)
    ])

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">{uid}</dc:identifier>
    <dc:title>{_escape_xml(title)}</dc:title>
    <dc:language>pt</dc:language>
    <meta property="dcterms:modified">{modified}</meta>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="chapter" href="Text/chapter.xhtml" media-type="application/xhtml+xml"/>
    {img_manifest}
    {_brand_manifest_items()}
  </manifest>
  <spine toc="ncx">
    <itemref idref="chapter"/>
  </spine>
</package>"""


# ─── Build principal ──────────────────────────────────────────────────────────

def build_epub_medcel(structure: DocxStructure, output_path: str) -> str:
    """
    Gera EPUB3 no padrão Medcel a partir de DocxStructure.
    Retorna o caminho do arquivo gerado.
    """
    book_id = str(uuid.uuid4())
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    chapter_xhtml = _build_chapter_xhtml(structure)   # também atribui os ids (anchor) dos h3
    tree = _toc_tree(structure)
    nav_xhtml = _make_nav_xhtml(structure.title, tree)
    toc_ncx = _make_toc_ncx(book_id, structure.title, tree)
    content_opf = _make_content_opf(book_id, structure.title, structure.images)

    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # mimetype deve ser o primeiro e sem compressão
        zf.writestr(
            zipfile.ZipInfo("mimetype"),
            "application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )
        zf.writestr("META-INF/container.xml", _make_container_xml())
        zf.writestr("OEBPS/content.opf", content_opf)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml)
        zf.writestr("OEBPS/toc.ncx", toc_ncx)
        zf.writestr("OEBPS/Text/chapter.xhtml", chapter_xhtml)
        _write_brand_assets(zf)

        # Imagens
        for img in structure.images:
            img_bytes = base64.b64decode(img.data_b64)
            zf.writestr(f"OEBPS/Images/{img.filename}", img_bytes)

    logger.info(
        "epub_medcel_built",
        path=output_path,
        title=structure.title,
        sections=len(structure.sections),
        images=len(structure.images),
    )
    return output_path
