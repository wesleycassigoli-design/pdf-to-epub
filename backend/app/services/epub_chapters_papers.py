"""
epub_chapters_papers.py
Divide o EPUB completo do template Papers (já gerado e validado) em um EPUB
por capítulo, para download individual — pós-processamento: não altera a
conversão nem o EPUB completo. Isolado: nada é importado de outros templates.

O Papers já tem 1 XHTML por capítulo (epub_generator_papers.py), então nada é
cortado dentro de arquivo; cada EPUB de capítulo é montado copiando arquivos
de zip para zip, um por vez (sem descompactar o livro inteiro):

- "00 - Abertura": capa + pré-textuais (Créditos, Sobre os autores,
  Apresentação) — tudo que vem antes do Sumário na spine. O Sumário fica de
  fora (os links dele virariam texto morto).
- "01".."21": um por capítulo, na ordem da spine.
- "22 - Referências".

Cada EPUB: mimetype primeiro e sem compressão, OPF (EPUB 3) com título
"Livro — Cap. N — Nome", identificador próprio (uuid5 do livro + número),
dc:source e belongs-to-collection ligando ao livro, nav.xhtml e toc.ncx com a
subárvore do capítulo, os CSS e as fontes que eles usam e só as imagens
referenciadas pelos XHTML do capítulo. Links para fora do capítulo viram
<span> (os XHTML sem links assim são copiados byte a byte).

validate_epub() é um validador estrutural em Python (o epubcheck exige Java,
que não está disponível): mimetype, container, manifest x arquivos, spine,
XML bem-formado, links e ids resolvidos, url() dos CSS.
"""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone

import structlog
from lxml import etree

logger = structlog.get_logger()

_OPF_NS = "http://www.idpf.org/2007/opf"
_XHTML_NS = "http://www.w3.org/1999/xhtml"
_OPS_NS = "http://www.idpf.org/2007/ops"
_NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_OPF = f"{{{_OPF_NS}}}"
_XH = f"{{{_XHTML_NS}}}"
_NCX = f"{{{_NCX_NS}}}"

_SUMARIO_FILE = "sumario.xhtml"
_COPY_CHUNK = 1024 * 256
_ALREADY_COMPRESSED = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_CHAPTER_RE = re.compile(r"^(\d+)\.\s*(.+)$")


@dataclass
class ChapterEpub:
    number: int                 # 0 = Abertura
    title: str                  # "05 - Neurologia" (nome de exibição e de download)
    path: str                   # arquivo gerado em disco
    files: list[str]            # XHTML do capítulo (hrefs relativos ao OPF)
    links_to_text: int = 0      # links para fora do capítulo convertidos em texto
    errors: list[str] = field(default_factory=list)  # validador estrutural
    size: int = 0
    start_page: int | None = None   # páginas do PDF (só para a lista na tela)
    end_page: int | None = None


# ─── Leitura do EPUB completo ─────────────────────────────────────────────────

def _opf_path(zin: zipfile.ZipFile) -> str:
    container = etree.fromstring(zin.read("META-INF/container.xml"))
    rootfile = container.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
    return rootfile.get("full-path")


def _nav_entries(nav_root) -> list[dict]:
    """Árvore do nav (epub:type="toc"): [{text, href, children}]."""
    def walk(ol) -> list[dict]:
        out = []
        for li in ol.findall(f"{_XH}li"):
            a = li.find(f"{_XH}a")
            sub = li.find(f"{_XH}ol")
            out.append({
                "text": "".join(a.itertext()).strip() if a is not None else "",
                "href": a.get("href") if a is not None else "",
                "children": walk(sub) if sub is not None else [],
            })
        return out

    for nav in nav_root.iter(f"{_XH}nav"):
        if "toc" in (nav.get(f"{{{_OPS_NS}}}type") or ""):
            ol = nav.find(f"{_XH}ol")
            return walk(ol) if ol is not None else []
    return []


def _display_name(text: str) -> str:
    """"1. EMERGÊNCIAS PEDIÁTRICAS" → "Emergências pediátricas"."""
    m = _CHAPTER_RE.match(text.strip())
    name = (m.group(2) if m else text).strip()
    letters = [c for c in name if c.isalpha()]
    if letters and all(c.isupper() for c in letters):
        words = name.lower().split()
        # Algarismos romanos continuam em maiúscula ("Neonatologia II").
        words = [w.upper() if re.fullmatch(r"[ivxlc]+", w) and len(words) > 1 else w for w in words]
        name = " ".join(words)
        name = name[:1].upper() + name[1:]
    return " ".join(name.split())


def safe_filename(name: str) -> str:
    """Nome de arquivo de download: mantém acentos, remove só o que quebra
    sistemas de arquivos (/ \\ : * ? " < > | e controles)."""
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "", name)
    return " ".join(name.split()).strip(" .")[:120] or "capitulo"


# ─── Montagem de um EPUB de capítulo ──────────────────────────────────────────

def _resolve(base_file: str, href: str) -> str:
    return posixpath.normpath(posixpath.join(posixpath.dirname(base_file), href))


def _rewrite_external_links(raw: bytes, own_file: str, chapter_files: set[str]) -> tuple[bytes, int]:
    """<a href> para arquivo fora do capítulo → <span> (mesmo conteúdo).
    Sem links assim, devolve os bytes originais intactos."""
    if b"<a " not in raw:
        return raw, 0
    root = etree.fromstring(raw)
    changed = 0
    for a in list(root.iter(f"{_XH}a")):
        href = a.get("href") or ""
        if not href or re.match(r"^[a-z]+:", href) or href.startswith("#"):
            continue
        target = _resolve(own_file, href.split("#", 1)[0])
        if target in chapter_files:
            continue
        a.tag = f"{_XH}span"
        for attr in ("href", "target", "rel"):
            a.attrib.pop(attr, None)
        cls = a.get("class")
        a.set("class", f"{cls} link-externo".strip() if cls else "link-externo")
        changed += 1
    if not changed:
        return raw, 0
    return etree.tostring(root, xml_declaration=True, encoding="utf-8"), changed


def _referenced_resources(raw: bytes, own_file: str) -> set[str]:
    """img/src, image/xlink:href e link/href (CSS) de um XHTML."""
    out: set[str] = set()
    for m in re.finditer(rb'<(?:img|image)\b[^>]*?(?:src|xlink:href|href)="([^"]+)"', raw):
        out.add(_resolve(own_file, m.group(1).decode()))
    for m in re.finditer(rb'<link\b[^>]*?href="([^"]+)"', raw):
        out.add(_resolve(own_file, m.group(1).decode()))
    return out


def _css_urls(css: bytes, css_file: str) -> set[str]:
    out = set()
    for m in re.finditer(rb'url\(\s*["\']?([^"\')]+)["\']?\s*\)', css):
        ref = m.group(1).decode().strip()
        if not re.match(r"^(data|https?):", ref):
            out.add(_resolve(css_file, ref))
    return out


def _esc(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _nav_xhtml(title: str, nodes: list[dict], opf_dir: str) -> str:
    def ol(items, indent):
        out = [f"{indent}<ol>"]
        for n in items:
            out.append(f'{indent}  <li><a href="{_esc(n["href"])}">{_esc(n["text"])}</a>')
            if n["children"]:
                out.extend(ol(n["children"], indent + "    "))
            out.append(f"{indent}  </li>")
        out.append(f"{indent}</ol>")
        return out

    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<!DOCTYPE html>",
        f'<html xmlns="{_XHTML_NS}" xmlns:epub="{_OPS_NS}" lang="pt-BR" xml:lang="pt-BR">',
        f"<head><meta charset=\"utf-8\"/><title>{_esc(title)}</title></head>",
        "<body>",
        '  <nav epub:type="toc" id="toc">',
        f"    <h1>{_esc(title)}</h1>",
    ]
    lines.extend(ol(nodes, "    "))
    lines += ["  </nav>", "</body></html>"]
    return "\n".join(lines)


def _ncx(uid: str, title: str, nodes: list[dict]) -> str:
    counter = [0]

    def points(items, indent):
        out = []
        for n in items:
            counter[0] += 1
            i = counter[0]
            out.append(f'{indent}<navPoint id="np{i}" playOrder="{i}"><navLabel><text>{_esc(n["text"])}</text>'
                       f'</navLabel><content src="{_esc(n["href"])}"/>')
            out.extend(points(n["children"], indent + "  "))
            out.append(f"{indent}</navPoint>")
        return out

    body = "\n".join(points(nodes, "    "))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="{_NCX_NS}" version="2005-1">
  <head>
    <meta name="dtb:uid" content="{_esc(uid)}"/>
    <meta name="dtb:depth" content="3"/>
    <meta name="dtb:totalPageCount" content="0"/>
    <meta name="dtb:maxPageNumber" content="0"/>
  </head>
  <docTitle><text>{_esc(title)}</text></docTitle>
  <navMap>
{body}
  </navMap>
</ncx>"""


def _media_type(href: str, manifest_types: dict[str, str]) -> str:
    return manifest_types.get(href) or {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".css": "text/css",
        ".ttf": "font/ttf", ".otf": "font/otf", ".xhtml": "application/xhtml+xml",
    }.get(os.path.splitext(href)[1].lower(), "application/octet-stream")


def _opf(uid: str, title: str, book_title: str, book_uid: str, position: int,
         items: list[tuple[str, str, str, str]], spine: list[str], cover_id: str | None) -> str:
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = "\n    ".join(
        f'<item id="{iid}" href="{_esc(href)}" media-type="{mt}"{f" properties={chr(34)}{props}{chr(34)}" if props else ""}/>'
        for iid, href, mt, props in items)
    spine_xml = "\n    ".join(f'<itemref idref="{i}"/>' for i in spine)
    cover_meta = f'\n    <meta name="cover" content="{cover_id}"/>' if cover_id else ""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<package version="3.0" unique-identifier="BookId" xmlns="{_OPF_NS}" xml:lang="pt-BR">
  <metadata xmlns:dc="{_DC_NS}">
    <dc:identifier id="BookId">{_esc(uid)}</dc:identifier>
    <dc:title>{_esc(title)}</dc:title>
    <dc:language>pt-BR</dc:language>
    <dc:source>{_esc(book_uid)}</dc:source>
    <meta property="dcterms:modified">{modified}</meta>
    <meta property="belongs-to-collection" id="colecao">{_esc(book_title)}</meta>
    <meta refines="#colecao" property="collection-type">series</meta>
    <meta refines="#colecao" property="group-position">{position}</meta>{cover_meta}
  </metadata>
  <manifest>
    {manifest}
  </manifest>
  <spine toc="ncx">
    {spine_xml}
  </spine>
</package>"""


def _write_chapter_epub(zin: zipfile.ZipFile, opf_dir: str, out_path: str, *, files: list[str],
                        nav_nodes: list[dict], title: str, book_title: str, book_uid: str,
                        number: int, manifest_types: dict[str, str], cover_image: str | None) -> int:
    """Monta um EPUB de capítulo. Retorna quantos links viraram texto."""
    full = lambda href: f"{opf_dir}{href}" if opf_dir else href  # noqa: E731
    chapter_files = set(files)

    # Recursos: CSS/imagens dos XHTML + url() dos CSS (fontes)
    resources: set[str] = set()
    for f in files:
        with zin.open(full(f)) as fh:
            resources |= _referenced_resources(fh.read(), f)
    for css in [r for r in resources if r.endswith(".css")]:
        resources |= _css_urls(zin.read(full(css)), css)
    if cover_image:
        resources.add(cover_image)
    names = set(zin.namelist())
    missing = sorted(r for r in resources if full(r) not in names)
    if missing:
        raise FileNotFoundError(f"Recursos referenciados ausentes no EPUB completo: {missing[:5]}")

    uid = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'{book_uid}#capitulo-{number:02d}')}"
    items: list[tuple[str, str, str, str]] = [
        ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
        ("ncx", "toc.ncx", "application/x-dtbncx+xml", ""),
    ]
    spine: list[str] = []
    for k, f in enumerate(files, start=1):
        iid = f"x{k:03d}"
        items.append((iid, f, "application/xhtml+xml", ""))
        spine.append(iid)
    cover_id = None
    for k, r in enumerate(sorted(resources), start=1):
        iid = f"r{k:04d}"
        props = "cover-image" if r == cover_image else ""
        if props:
            cover_id = iid
        items.append((iid, r, _media_type(r, manifest_types), props))

    links_to_text = 0
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zout:
        zout.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zout.writestr("META-INF/container.xml", f"""<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="{opf_dir}content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
""")
        zout.writestr(full("content.opf"), _opf(uid, title, book_title, book_uid, number, items, spine, cover_id))
        zout.writestr(full("nav.xhtml"), _nav_xhtml(title, nav_nodes, opf_dir))
        zout.writestr(full("toc.ncx"), _ncx(uid, title, nav_nodes))
        for f in files:
            raw = zin.read(full(f))
            new_raw, n = _rewrite_external_links(raw, f, chapter_files)
            links_to_text += n
            zout.writestr(full(f), new_raw)
        # Recursos: cópia em streaming (imagens/fontes podem ser grandes)
        for r in sorted(resources):
            info = zipfile.ZipInfo(full(r), date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED if r.lower().endswith(_ALREADY_COMPRESSED) else zipfile.ZIP_DEFLATED
            with zin.open(full(r)) as src, zout.open(info, "w") as dst:
                shutil.copyfileobj(src, dst, _COPY_CHUNK)
    return links_to_text


# ─── Entrada principal ────────────────────────────────────────────────────────

def build_chapter_epubs(full_epub_path: str, out_dir: str,
                        page_map: dict[str, tuple[int, int]] | None = None) -> list[ChapterEpub]:
    """Gera "00 - Abertura" + um EPUB por capítulo a partir do EPUB completo
    do Papers. `page_map`: {arquivo XHTML: (primeira, última página do PDF)},
    só para a lista de capítulos na tela. Retorna os capítulos já validados
    (ChapterEpub.errors vazio = válido)."""
    page_map = page_map or {}
    results: list[ChapterEpub] = []
    with zipfile.ZipFile(full_epub_path) as zin:
        opf_name = _opf_path(zin)
        opf_dir = opf_name.rsplit("/", 1)[0] + "/" if "/" in opf_name else ""
        opf = etree.fromstring(zin.read(opf_name))
        book_title = (opf.findtext(f".//{{{_DC_NS}}}title") or "Livro").strip()
        book_uid = (opf.findtext(f".//{{{_DC_NS}}}identifier") or "").strip()
        manifest = {i.get("id"): i for i in opf.iter(f"{_OPF}item")}
        manifest_types = {i.get("href"): i.get("media-type") for i in manifest.values()}
        spine = [manifest[r.get("idref")].get("href") for r in opf.iter(f"{_OPF}itemref")]
        cover_image = next((i.get("href") for i in manifest.values()
                            if "cover-image" in (i.get("properties") or "")), None)
        nav_href = next(i.get("href") for i in manifest.values() if "nav" in (i.get("properties") or "").split())
        nav_tree = _nav_entries(etree.fromstring(zin.read(f"{opf_dir}{nav_href}")))
        nav_by_file: dict[str, dict] = {}
        for node in nav_tree:
            nav_by_file.setdefault(node["href"].split("#", 1)[0], node)

        # Grupos pela spine: antes do Sumário = Abertura; depois = 1 por arquivo
        cut = next((k for k, h in enumerate(spine) if posixpath.basename(h) == _SUMARIO_FILE), None)
        abertura_files = spine[:cut] if cut is not None else []
        miolo_files = spine[cut + 1:] if cut is not None else spine
        groups: list[tuple[int, str, list[str], list[dict]]] = []
        abertura_nav = [nav_by_file[f] for f in abertura_files if f in nav_by_file]
        if not abertura_nav and abertura_files:
            abertura_nav = [{"text": "Capa", "href": abertura_files[0], "children": []}]
        if abertura_files:
            groups.append((0, "Abertura", abertura_files, abertura_nav))

        number = 0
        for f in miolo_files:
            node = nav_by_file.get(f)
            if node is None:
                # Arquivo sem entrada no sumário: junta ao capítulo anterior.
                if groups and groups[-1][0] > 0:
                    groups[-1][2].append(f)
                continue
            m = _CHAPTER_RE.match(node["text"])
            number = int(m.group(1)) if m else number + 1
            groups.append((number, _display_name(node["text"]), [f], [node]))

        for number, name, files, nav_nodes in groups:
            display = f"{number:02d} - {name}"
            title = f"{book_title} — Abertura" if number == 0 else f"{book_title} — Cap. {number} — {name}"
            out_path = os.path.join(out_dir, f"ch{number:03d}.epub")
            links = _write_chapter_epub(
                zin, opf_dir, out_path, files=files, nav_nodes=nav_nodes, title=title,
                book_title=book_title, book_uid=book_uid, number=number,
                manifest_types=manifest_types, cover_image=cover_image if number == 0 else None)
            ch = ChapterEpub(number=number, title=display, path=out_path, files=files,
                             links_to_text=links, size=os.path.getsize(out_path))
            ch.errors = validate_epub(out_path)
            results.append(ch)
            logger.info("papers_chapter_epub", number=number, title=display, files=len(files),
                        size_kb=ch.size // 1024, links_to_text=links, valid=not ch.errors,
                        errors=ch.errors[:3] or None)
    for ch in results:
        pages = [page_map[posixpath.basename(f)] for f in ch.files if posixpath.basename(f) in page_map]
        ch.start_page = min(p[0] for p in pages) if pages else None
        ch.end_page = max(p[1] for p in pages) if pages else None
    return results


# ─── Validador estrutural ─────────────────────────────────────────────────────

def validate_epub(path: str) -> list[str]:
    """Validação estrutural (substitui o epubcheck, que exige Java). Retorna
    a lista de erros (vazia = válido)."""
    errors: list[str] = []
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        return [f"zip inválido: {e}"]
    with z:
        infos = z.infolist()
        if not infos or infos[0].filename != "mimetype":
            errors.append("mimetype não é o primeiro arquivo")
        elif infos[0].compress_type != zipfile.ZIP_STORED:
            errors.append("mimetype está comprimido")
        elif z.read("mimetype") != b"application/epub+zip":
            errors.append("conteúdo do mimetype inválido")
        if z.testzip() is not None:
            errors.append("CRC inválido no zip")
        names = set(z.namelist())
        try:
            opf_name = _opf_path(z)
        except Exception as e:
            return errors + [f"container.xml inválido: {e}"]
        if opf_name not in names:
            return errors + [f"OPF ausente: {opf_name}"]
        opf_dir = opf_name.rsplit("/", 1)[0] + "/" if "/" in opf_name else ""

        parsed: dict[str, etree._Element] = {}
        for n in names:
            if n.endswith((".xhtml", ".opf", ".ncx", ".xml")):
                try:
                    parsed[n] = etree.fromstring(z.read(n))
                except Exception as e:
                    errors.append(f"XML mal-formado: {n}: {str(e)[:80]}")
        opf = parsed.get(opf_name)
        if opf is None:
            return errors
        manifest = {i.get("id"): i.get("href") for i in opf.iter(f"{_OPF}item")}
        manifest_paths = {f"{opf_dir}{h}" for h in manifest.values()}
        for h in manifest.values():
            if f"{opf_dir}{h}" not in names:
                errors.append(f"item do manifest sem arquivo: {h}")
        extra = sorted(n for n in names if n not in manifest_paths and n not in ("mimetype", opf_name)
                       and not n.startswith("META-INF/") and not n.endswith("/"))
        for n in extra:
            errors.append(f"arquivo fora do manifest: {n}")
        for r in opf.iter(f"{_OPF}itemref"):
            if r.get("idref") not in manifest:
                errors.append(f"spine aponta para id inexistente: {r.get('idref')}")
        if not any("nav" in (i.get("properties") or "").split() for i in opf.iter(f"{_OPF}item")):
            errors.append("sem item nav no manifest")

        ids = {n: {e.get("id") for e in root.iter() if e.get("id")} for n, root in parsed.items()}

        def check(src: str, ref: str, what: str) -> None:
            if not ref or re.match(r"^[a-z]+:", ref):
                return
            path_part, _, frag = ref.partition("#")
            target = _resolve(src, path_part) if path_part else src
            if target not in names:
                errors.append(f"{what} quebrado em {src}: {ref}")
            elif frag and frag not in ids.get(target, set()):
                errors.append(f"id inexistente em {src}: {ref}")

        for n, root in parsed.items():
            if n.endswith(".xhtml"):
                for el in root.iter():
                    tag = etree.QName(el).localname if isinstance(el.tag, str) else ""
                    if tag == "a" and el.get("href"):
                        check(n, el.get("href"), "link")
                    elif tag in ("img", "image"):
                        check(n, el.get("src") or el.get("{http://www.w3.org/1999/xlink}href") or "", "imagem")
                    elif tag == "link" and el.get("href"):
                        check(n, el.get("href"), "CSS")
            elif n.endswith(".ncx"):
                for c in root.iter(f"{_NCX}content"):
                    check(n, c.get("src"), "NCX")
        for n in names:
            if n.endswith(".css"):
                for ref in _css_urls(z.read(n), n):
                    if ref not in names:
                        errors.append(f"url() quebrada em {n}: {ref}")
    return errors
