"""Build Scrollia's own EPUBs from the content store (pipeline/content.py).

Each work in the store has its work record (original title, creators,
illustrations, frontispiece, one cover art) and one active edition per
language: edition.json plus one clean XHTML file per chapter in Standard
Ebooks markup. The builder adds the title page, frontispiece, colophon (with
the edition's revision), nav, NCX, CSS and a cover (the work's art with the
edition's title and author), and writes:

    books/scrollia/<work>.<lang>.epub
    covers/scrollia/<work>.<lang>.jpg   the edition's cover (art + title), in
                                        the EPUB; .thumb.jpg for app and web
    covers/scrollia/<work>.jpg          the work's art alone, no text
                                        (DESIGN.md §17.1)

Only editions that are free everywhere (pipeline/rights.py) are built.

Gutenberg EPUBs split text every ~200 KB and emit self-closing non-void tags
(<a id="x"/>) that HTML parsers leave open; Scrollia's EPUBs have one file per
chapter, an NCX entry for every spine item and no self-closing non-void tags,
so they read correctly in the app's parser and the web reader.

Usage (from repos/scrollia-api):
    python3 -m pipeline.build                      # every work and language
    python3 -m pipeline.build alices-adventures-in-wonderland
    python3 -m pipeline.build alices-adventures-in-wonderland --languages es,en
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import content, covers, rights
from .common import API_DIR, BOOKS_DIR, COVERS_DIR, split_title

OUT_BOOKS = BOOKS_DIR / "scrollia"
OUT_COVERS = COVERS_DIR / "scrollia"
BUILD_STATE = OUT_BOOKS / ".build-state.json"

XHTML_NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"
EPUB_PREFIX = "z3998: http://www.daisy.org/z3998/2012/vocab/structure/, se: https://standardebooks.org/vocab/1.0"
LINE_ART = "se:image.color-depth.black-on-transparent"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
SELF_CLOSING = re.compile(r"<([a-zA-Z][\w:-]*)\b[^<>]*/>")

STRINGS = {
    "en": {
        "toc": "Contents", "titlepage": "Title Page", "frontispiece": "Frontispiece",
        "colophon": "Colophon", "start": "Beginning",
        "translated_by": "Translated by {}", "illustrated_by": "Illustrated by {}",
        "original": "Original work", "translation": "Translation", "illustrations": "Illustrations",
        "text": "Text", "scans_by": "restored scans by {}",
        "edition": "Digital edition by Scrollia ({year}), a free library of public-domain classics. "
                   "Scrollia’s contributions to this ebook are dedicated to the public domain under the "
                   "CC0 1.0 Universal dedication.",
        "rights": "In the public domain as far as we know: {}.",
        "check": "Copyright terms differ from country to country; check the laws where you live before reusing this ebook.",
        "pd_work": "the work",
        "pd_original": "the original work",
        "pd_translation": "the translation",
        "pd_illustrations": "the illustrations",
        "pd_cover": "the cover painting",
        "comma": ", ",
        "and": " and ",
        "cover": "Cover",
        "cover_from": "as cropped by {}",
    },
    "es": {
        "toc": "Índice", "titlepage": "Portadilla", "frontispiece": "Frontispicio",
        "colophon": "Colofón", "start": "Comienzo",
        "translated_by": "Traducción de {}", "illustrated_by": "Ilustraciones de {}",
        "original": "Obra original", "translation": "Traducción", "illustrations": "Ilustraciones",
        "text": "Texto", "scans_by": "escaneos restaurados por {}",
        "edition": "Edición digital de Scrollia ({year}), una biblioteca gratuita de clásicos de dominio "
                   "público. Las aportaciones de Scrollia a este libro electrónico se dedican al dominio "
                   "público con la dedicación CC0 1.0 Universal.",
        "rights": "En el dominio público, hasta donde sabemos: {}.",
        "check": "Los plazos de los derechos de autor varían de un país a otro; consulta las leyes de tu país antes de reutilizar este libro electrónico.",
        "pd_work": "la obra",
        "pd_original": "la obra original",
        "pd_translation": "la traducción",
        "pd_illustrations": "las ilustraciones",
        "pd_cover": "el cuadro de la cubierta",
        "comma": ", ",
        "and": " y ",
        "cover": "Cubierta",
        "cover_from": "según el encuadre de {}",
    },
    "de": {
        "toc": "Inhalt", "titlepage": "Titelseite", "frontispiece": "Frontispiz",
        "colophon": "Impressum", "start": "Anfang",
        "translated_by": "Übersetzt von {}", "illustrated_by": "Illustriert von {}",
        "original": "Originalwerk", "translation": "Übersetzung", "illustrations": "Illustrationen",
        "text": "Text", "scans_by": "restaurierte Scans von {}",
        "edition": "Digitale Ausgabe von Scrollia ({year}), einer kostenlosen Bibliothek gemeinfreier "
                   "Klassiker. Die Beiträge von Scrollia zu diesem E-Book werden mit der Widmung "
                   "CC0 1.0 Universal in die Gemeinfreiheit entlassen.",
        "rights": "Nach unserem Kenntnisstand gemeinfrei: {}.",
        "check": "Die Schutzfristen sind von Land zu Land verschieden; vor einer Weiterverwendung dieses E-Books sind die Gesetze des jeweiligen Landes zu prüfen.",
        "pd_work": "das Werk",
        "pd_original": "das Originalwerk",
        "pd_translation": "die Übersetzung",
        "pd_illustrations": "die Illustrationen",
        "pd_cover": "das Umschlaggemälde",
        "comma": ", ",
        "and": " und ",
        "cover": "Umschlag",
        "cover_from": "im Ausschnitt von {}",
    },
    "fr": {
        "toc": "Table des matières", "titlepage": "Page de titre", "frontispiece": "Frontispice",
        "colophon": "Colophon", "start": "Début",
        "translated_by": "Traduit par {}", "illustrated_by": "Illustré par {}",
        "original": "Œuvre originale", "translation": "Traduction", "illustrations": "Illustrations",
        "text": "Texte", "scans_by": "numérisations restaurées par {}",
        "edition": "Édition numérique de Scrollia ({year}), bibliothèque gratuite de classiques du domaine "
                   "public. Les contributions de Scrollia à ce livre numérique sont versées au domaine "
                   "public sous la dédicace CC0 1.0 Universel.",
        "rights": "Dans le domaine public, à notre connaissance\u00a0: {}.",
        "check": "La durée des droits d’auteur varie d’un pays à l’autre\u00a0; vérifiez la législation de votre pays avant de réutiliser ce livre numérique.",
        "pd_work": "l’œuvre",
        "pd_original": "l’œuvre originale",
        "pd_translation": "la traduction",
        "pd_illustrations": "les illustrations",
        "pd_cover": "le tableau de couverture",
        "comma": ", ",
        "and": " et ",
        "cover": "Couverture",
        "cover_from": "selon le cadrage de {}",
    },
    "it": {
        "toc": "Indice", "titlepage": "Frontespizio", "frontispiece": "Antiporta",
        "colophon": "Colophon", "start": "Inizio",
        "translated_by": "Traduzione di {}", "illustrated_by": "Illustrazioni di {}",
        "original": "Opera originale", "translation": "Traduzione", "illustrations": "Illustrazioni",
        "text": "Testo", "scans_by": "scansioni restaurate da {}",
        "edition": "Edizione digitale di Scrollia ({year}), biblioteca gratuita di classici di pubblico "
                   "dominio. I contributi di Scrollia a questo ebook sono dedicati al pubblico dominio con "
                   "la dedica CC0 1.0 Universale.",
        "rights": "Di pubblico dominio, per quanto ci risulta: {}.",
        "check": "La durata del diritto d’autore varia da paese a paese; prima di riutilizzare questo ebook verifica le leggi del tuo paese.",
        "pd_work": "l’opera",
        "pd_original": "l’opera originale",
        "pd_translation": "la traduzione",
        "pd_illustrations": "le illustrazioni",
        "pd_cover": "il dipinto di copertina",
        "comma": ", ",
        "and": " e ",
        "cover": "Copertina",
        "cover_from": "nel taglio di {}",
    },
    "fi": {
        "toc": "Sisällys", "titlepage": "Nimiösivu", "frontispiece": "Nimiökuva",
        "colophon": "Kolofoni", "start": "Alku",
        "translated_by": "Suomentanut {}", "illustrated_by": "Kuvittanut {}",
        "original": "Alkuteos", "translation": "Suomennos", "illustrations": "Kuvitus",
        "text": "Teksti", "scans_by": "restauroidut skannaukset: {}",
        "edition": "Scrollian digitaalinen laitos ({year}). Scrollia on maksuton kirjasto, jonka klassikot "
                   "ovat vapaasti käytettävissä. Scrollian osuus tähän e-kirjaan on luovutettu vapaaseen "
                   "käyttöön CC0 1.0 Universal -luovutuksella.",
        "rights": "Tietojemme mukaan vapaasti käytettävissä: {}.",
        "check": "Tekijänoikeuden suoja-ajat vaihtelevat maittain; tarkista oman maasi lait ennen kuin käytät tätä e-kirjaa uudelleen.",
        "pd_work": "teos",
        "pd_original": "alkuteos",
        "pd_translation": "suomennos",
        "pd_illustrations": "kuvitus",
        "pd_cover": "kannen maalaus",
        "comma": ", ",
        "and": " ja ",
        "cover": "Kansi",
        "cover_from": "rajaus: {}",
    },
    "eo": {
        "toc": "Enhavo", "titlepage": "Titolpaĝo", "frontispiece": "Frontispico",
        "colophon": "Kolofono", "start": "Komenco",
        "translated_by": "Tradukis {}", "illustrated_by": "Ilustris {}",
        "original": "Originala verko", "translation": "Traduko", "illustrations": "Ilustraĵoj",
        "text": "Teksto", "scans_by": "restaŭritaj skanaĵoj de {}",
        "edition": "Cifereca eldono de Scrollia ({year}), senpaga biblioteko de klasikaĵoj en la publika "
                   "havaĵo. La kontribuoj de Scrollia al ĉi tiu e-libro estas dediĉitaj al la publika "
                   "havaĵo per la dediĉo CC0 1.0 Universala.",
        "rights": "Laŭ nia scio en la publika havaĵo: {}.",
        "check": "La daŭro de kopirajto varias laŭ lando; kontrolu la leĝojn de via lando antaŭ ol reuzi ĉi tiun e-libron.",
        "pd_work": "la verko",
        "pd_original": "la originala verko",
        "pd_translation": "la traduko",
        "pd_illustrations": "la ilustraĵoj",
        "pd_cover": "la kovrila pentraĵo",
        "comma": ", ",
        "and": " kaj ",
        "cover": "Kovrilo",
        "cover_from": "laŭ la eltondo de {}",
    },
    "nl": {
        "toc": "Inhoud", "titlepage": "Titelpagina", "frontispiece": "Frontispice",
        "colophon": "Colofon", "start": "Begin",
        "translated_by": "Vertaald door {}", "illustrated_by": "Geïllustreerd door {}",
        "original": "Oorspronkelijk werk", "translation": "Vertaling", "illustrations": "Illustraties",
        "text": "Tekst", "scans_by": "gerestaureerde scans door {}",
        "edition": "Digitale uitgave van Scrollia ({year}), een gratis bibliotheek van klassieken uit het "
                   "publieke domein. De bijdragen van Scrollia aan dit e-boek zijn met de verklaring "
                   "CC0 1.0 Universal in het publieke domein geplaatst.",
        "rights": "Voor zover wij weten in het publieke domein: {}.",
        "check": "Auteursrechttermijnen verschillen van land tot land; raadpleeg de wetten van je eigen land voordat je dit e-boek hergebruikt.",
        "pd_work": "het werk",
        "pd_original": "het oorspronkelijke werk",
        "pd_translation": "de vertaling",
        "pd_illustrations": "de illustraties",
        "pd_cover": "het omslagschilderij",
        "comma": ", ",
        "and": " en ",
        "cover": "Omslag",
        "cover_from": "zoals bijgesneden door {}",
    },
    "pl": {
        "toc": "Spis treści", "titlepage": "Strona tytułowa", "frontispiece": "Frontyspis",
        "colophon": "Kolofon", "start": "Początek",
        "translated_by": "Przekład: {}", "illustrated_by": "Ilustracje: {}",
        "original": "Oryginał", "translation": "Przekład", "illustrations": "Ilustracje",
        "text": "Tekst", "scans_by": "odrestaurowane skany: {}",
        "edition": "Wydanie cyfrowe Scrollii ({year}), bezpłatnej biblioteki klasyki w domenie publicznej. "
                   "Wkład Scrollii w ten e-book został przekazany do domeny publicznej na podstawie "
                   "deklaracji CC0 1.0 Universal.",
        "rights": "Według naszej wiedzy w domenie publicznej: {}.",
        "check": "Okresy ochrony praw autorskich różnią się w poszczególnych krajach; przed ponownym wykorzystaniem tego e-booka sprawdź przepisy obowiązujące w twoim kraju.",
        "pd_work": "utwór",
        "pd_original": "utwór oryginalny",
        "pd_translation": "przekład",
        "pd_illustrations": "ilustracje",
        "pd_cover": "obraz na okładce",
        "comma": ", ",
        "and": " i ",
        "cover": "Okładka",
        "cover_from": "w kadrowaniu {}",
    },
    "pt": {
        "toc": "Sumário", "titlepage": "Folha de rosto", "frontispiece": "Frontispício",
        "colophon": "Colofão", "start": "Início",
        "translated_by": "Tradução de {}", "illustrated_by": "Ilustrações de {}",
        "original": "Obra original", "translation": "Tradução", "illustrations": "Ilustrações",
        "text": "Texto", "scans_by": "digitalizações restauradas por {}",
        "edition": "Edição digital da Scrollia ({year}), uma biblioteca gratuita de clássicos em domínio "
                   "público. As contribuições da Scrollia para este livro digital são dedicadas ao domínio "
                   "público pela dedicação CC0 1.0 Universal.",
        "rights": "Em domínio público, até onde sabemos: {}.",
        "check": "Os prazos de direitos autorais variam de país para país; consulte as leis do seu país antes de reutilizar este livro digital.",
        "pd_work": "a obra",
        "pd_original": "a obra original",
        "pd_translation": "a tradução",
        "pd_illustrations": "as ilustrações",
        "pd_cover": "a pintura da capa",
        "comma": ", ",
        "and": " e ",
        "cover": "Capa",
        "cover_from": "no recorte de {}",
    },
    "zh": {
        "toc": "目录", "titlepage": "扉页", "frontispiece": "卷首插图",
        "colophon": "版本说明", "start": "开始",
        "translated_by": "{} 译", "illustrated_by": "{} 插图",
        "original": "原著", "translation": "译者", "illustrations": "插图",
        "text": "文本", "scans_by": "{} 修复的扫描图像",
        "edition": "Scrollia 数字版（{year}），Scrollia 是一个免费的公有领域经典图书馆。Scrollia "
                   "对本电子书的贡献依据 CC0 1.0 通用公共领域贡献声明献给公有领域。",
        "rights": "据我们所知，以下内容属于公有领域：{}。",
        "check": "各国的版权保护期不同，重新使用本电子书前请查阅你所在国家的法律。",
        "pd_work": "原著",
        "pd_original": "原著",
        "pd_translation": "译文",
        "pd_illustrations": "插图",
        "pd_cover": "封面画作",
        "comma": "、",
        "and": "和",
        "cover": "封面",
        "cover_from": "采用 {} 的裁切",
    },
}

REVISION = {
    "en": "Revision {n}, {date}.", "es": "Revisión {n}, {date}.", "de": "Revision {n}, {date}.",
    "fr": "Révision {n}, {date}.", "it": "Revisione {n}, {date}.", "fi": "Versio {n}, {date}.",
    "eo": "Revizio {n}, {date}.", "pt": "Revisão {n}, {date}.", "zh": "第 {n} 次修订，{date}。",
    "nl": "Revisie {n}, {date}.", "pl": "Wersja {n}, {date}.",
}
LICENSES = {"CC0-1.0": "CC0 1.0"}

CSS = """@charset "utf-8";
@namespace epub "http://www.idpf.org/2007/ops";

/* Scrollia book typography (docs/DESIGN.md §24). No colors: the reader's
   theme decides paper and ink. */

body{
	font-family: "Literata", Georgia, serif;
	line-height: 1.5;
	hyphens: auto;
	-webkit-hyphens: auto;
	-epub-hyphens: auto;
}

p{
	margin: 0;
	text-indent: 1em;
	text-align: justify;
}

hgroup + p,
figure + p,
blockquote + p,
h1 + p,
h2 + p,
p.first{
	text-indent: 0;
}

section > hgroup,
section > h2{
	margin: 3em 0 2em;
	text-align: center;
	hyphens: none;
	-webkit-hyphens: none;
	-epub-hyphens: none;
}

h1,
h2{
	font-family: "Fraunces", Georgia, serif;
	font-weight: 600;
	margin: 0;
}

hgroup h2{
	font-size: 1em;
	letter-spacing: 0.1em;
}

hgroup p{
	font-family: "Fraunces", Georgia, serif;
	font-size: 1.5em;
	line-height: 1.2;
	margin-top: 0.5em;
	text-align: center;
	text-indent: 0;
}

blockquote{
	margin: 1em 0 1em 2em;
}

blockquote[epub|type~="z3998:poem"] p{
	text-align: left;
	text-indent: 0;
}

blockquote[epub|type~="z3998:poem"] p + p{
	margin-top: 1em;
}

blockquote[epub|type~="z3998:poem"] p > span{
	display: block;
	padding-left: 1em;
	text-indent: -1em;
}

blockquote[epub|type~="z3998:poem"] p > span + br{
	display: none;
}

p span.i1{ padding-left: 2em; }
p span.i2{ padding-left: 3em; }
p span.i3{ padding-left: 4em; }
p span.i4{ padding-left: 5em; }
p span.i5{ padding-left: 6em; }
p span.i6{ padding-left: 7em; }
p span.i7{ padding-left: 8em; }
p span.i8{ padding-left: 9em; }
p span.i9{ padding-left: 10em; }

b{
	font-variant: small-caps;
	font-weight: normal;
}

figure{
	margin: 1.5em 0;
	text-align: center;
	break-inside: avoid;
	page-break-inside: avoid;
}

figure img{
	max-width: 100%;
	max-height: 90vh;
}

figure.full-page{
	break-before: page;
	page-break-before: always;
	break-after: page;
	page-break-after: always;
}

section[epub|type~="titlepage"]{
	margin-top: 20vh;
	text-align: center;
	hyphens: none;
	-webkit-hyphens: none;
	-epub-hyphens: none;
}

section[epub|type~="titlepage"] h1{
	font-size: 2em;
	line-height: 1.2;
}

section[epub|type~="titlepage"] p{
	margin-top: 1em;
	text-align: center;
	text-indent: 0;
}

section[epub|type~="titlepage"] p.author{
	font-variant: small-caps;
	font-size: 1.25em;
	letter-spacing: 0.05em;
	margin-top: 2em;
}

section[epub|type~="epigraph"]{
	font-style: italic;
}

section[epub|type~="epigraph"] em{
	font-style: normal;
}

section[epub|type~="colophon"] p{
	margin-top: 1em;
	text-align: left;
	text-indent: 0;
}
"""


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def fail(msg: str) -> None:
    sys.exit(f"build: {msg}")


def page(lang: str, title: str, body_type: str, body: str) -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="{XHTML_NS}" xmlns:epub="{EPUB_NS}" epub:prefix="{EPUB_PREFIX}" lang="{lang}" xml:lang="{lang}">
	<head>
		<title>{esc(title)}</title>
		<link href="../css/scrollia.css" rel="stylesheet" type="text/css"/>
	</head>
	<body epub:type="{body_type}">
{body}
	</body>
</html>
"""


def xhtml_problems(name: str, text: str, lang: str) -> list[str]:
    """Why a content document would break the app's HTML parser or lose its language."""
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as e:
        return [f"{name}: not well-formed XML: {e}"]
    problems = [f"{name}: self-closing non-void <{m.group(1)}/> (HTML parsers leave it open)"
                for m in SELF_CLOSING.finditer(text) if m.group(1).lower() not in VOID]
    if root.get("lang") != lang or root.get("{http://www.w3.org/XML/1998/namespace}lang") != lang:
        problems.append(f"{name}: lang/xml:lang must be {lang}")
    return problems


def check_xhtml(name: str, text: str, lang: str) -> ET.Element:
    problems = xhtml_problems(name, text, lang)
    if problems:
        fail("; ".join(problems))
    return ET.fromstring(text.encode("utf-8"))


def itertext(el: ET.Element) -> str:
    """Visible text for a ToC label: note markers (<sup>) are left out."""
    def walk(e: ET.Element):
        if e.tag != f"{{{XHTML_NS}}}sup":
            yield e.text or ""
            for child in e:
                yield from walk(child)
        yield e.tail or "" if e is not el else ""
    return re.sub(r"\s+", " ", "".join(walk(el))).strip()


def find_by_type(root: ET.Element, tag: str, epub_type: str) -> ET.Element | None:
    for el in root.iter(f"{{{XHTML_NS}}}{tag}"):
        if epub_type in el.get(f"{{{EPUB_NS}}}type", "").split():
            return el
    return None


def chapter_heading(root: ET.Element) -> tuple[ET.Element | None, ET.Element | None, ET.Element | None]:
    """(ordinal, title, first heading) of the chapter itself, not of its subsections:
    Frankenstein's last chapter holds a <section> titled 'Walton, in Continuation'.
    A chapter inside a part or book (Middlemarch) has its heading in h3."""
    body = root.find(f"{{{XHTML_NS}}}body")
    top = next(body.iter(f"{{{XHTML_NS}}}section"), body)

    def own(e: ET.Element):
        yield e
        for child in e:
            if child.tag != f"{{{XHTML_NS}}}section":
                yield from own(child)

    els = list(own(top))

    def typed(tag: str, epub_type: str) -> ET.Element | None:
        return next((e for e in els if e.tag == f"{{{XHTML_NS}}}{tag}"
                     and epub_type in e.get(f"{{{EPUB_NS}}}type", "").split()), None)

    title = next((t for tag in ("p", "h2", "h3") if (t := typed(tag, "title")) is not None), None)
    ordinal = next((o for tag in ("h2", "h3") if (o := typed(tag, "z3998:ordinal")) is not None), None)
    heading = next((e for tag in ("h2", "h3") for e in els if e.tag == f"{{{XHTML_NS}}}{tag}"), None)
    return ordinal, title, heading


def prepare_source(text: str) -> str:
    """Point a source file at Scrollia's stylesheet and declare the z3998 prefix."""
    text = re.sub(r"\s*<link\b[^>]*/>", "", text)
    text = text.replace("</head>", '\t<link href="../css/scrollia.css" rel="stylesheet" type="text/css"/>\n\t</head>', 1)
    if "epub:prefix=" not in text:
        text = re.sub(r"<html\b", f'<html epub:prefix="{EPUB_PREFIX}"', text, count=1)
    return text


ANONYMOUS = {"en": "Anonymous", "es": "Anónimo", "fr": "Anonyme", "de": "Anonym", "it": "Anonimo",
             "pt": "Anónimo", "fi": "Tuntematon", "eo": "Anonimulo", "nl": "Anoniem", "pl": "Anonim", "zh": "佚名"}


def credits(view: dict, ed: dict) -> dict:
    """Display names resolved from the persons the work and edition reference."""
    persons, work = view["persons"], view["work"]["data"]
    authors = [persons[c["person"]] for c in work["creators"] if c["role"] == "author"]
    authors = [{**a, "display": ANONYMOUS.get(ed["language"], a["display"]), "name": a["name"]}
               if a.get("kind") == "anonymous" else a for a in authors]
    translators = [persons[c["person"]] for c in ed.get("contributors", []) if c["role"] == "translator"]
    ill = work.get("illustrations")
    art = work.get("cover_art") or {}
    painter = art.get("creator") if art.get("creator") != (ill or {}).get("creator") else None
    return {
        "author": " & ".join(a["display"] for a in authors),
        "author_file_as": " & ".join(a["name"] for a in authors),
        "illustrator": persons[ill["creator"]]["display"] if ill and ill.get("creator") else None,
        "cover_painter": persons[painter]["display"] if painter else None,
        "translators": ", ".join(t["display"] for t in translators),
        "year": work["first_published"]["year"],
    }


def listing(s: dict, items: list[str]) -> str:
    return items[0] if len(items) == 1 else s["comma"].join(items[:-1]) + s["and"] + items[-1]


def rights_line(lang: str, work: dict, s: dict, c: dict) -> str:
    """Every layer of the book the 'free everywhere' test covered (rights.py)."""
    original = lang == work["original_language"]
    layers = [s["pd_work"] if original else s["pd_original"]]
    if not original:
        layers.append(s["pd_translation"])
    if c["illustrator"]:
        layers.append(s["pd_illustrations"])
    if c["cover_painter"]:
        layers.append(s["pd_cover"])
    return f'{s["rights"].format(listing(s, layers))} {s["check"]}'


def titlepage(lang: str, ed: dict, s: dict, c: dict) -> str:
    lines = [f'\t\t\t<h1 epub:type="title">{esc(ed["title"])}</h1>',
             f'\t\t\t<p class="author" epub:type="z3998:author">{esc(c["author"])}</p>']
    if c["translators"]:
        lines.append(f"\t\t\t<p>{esc(s['translated_by'].format(c['translators']))}</p>")
    if c["illustrator"]:
        lines.append(f'\t\t\t<p>{esc(s["illustrated_by"].format(c["illustrator"]))}</p>')
    body = '\t\t<section id="titlepage" epub:type="titlepage">\n' + "\n".join(lines) + "\n\t\t</section>"
    return page(lang, s["titlepage"], "frontmatter", body)


def frontispiece(lang: str, work: dict, s: dict) -> str:
    f = work["frontispiece"]
    alt = f["alt"].get(lang) or fail(f"work.json: frontispiece alt missing for {lang}")
    body = (f'\t\t<section id="frontispiece" epub:type="z3998:frontispiece">\n'
            f'\t\t\t<figure class="full-page" id="{f["image"]}">\n'
            f'\t\t\t\t<img alt="{esc(alt)}" src="../images/{f["image"]}.png" epub:type="z3998:illustration"/>\n'
            f"\t\t\t</figure>\n\t\t</section>")
    return page(lang, s["frontispiece"], "frontmatter", body)


def colophon(lang: str, work: dict, ed: dict, s: dict, c: dict, number: int, date: str) -> str:
    src = ed["source"]
    paras = [f"<b>{esc(ed['title'])}</b>"]
    if lang != work["original_language"]:
        paras.append(f'{esc(s["original"])}: <i lang="{work["original_language"]}">{esc(work["original_title"])}</i>, '
                     f'{esc(c["author"])} ({c["year"]}).')
    else:
        paras.append(f'{esc(c["author"])} ({c["year"]}).')
    if c["translators"]:
        details = [str(ed["published"]["year"])] if ed.get("published", {}).get("year") else []
        if ed.get("origin") == "scrollia":
            details.append(LICENSES.get(ed["license"], ed["license"]))
        year_part = f" ({', '.join(details)})" if details else ""
        paras.append(f'{esc(s["translation"])}: {esc(c["translators"])}{year_part}.')
        if ed.get("translation_process"):
            paras.append(esc(ed["translation_process"]))
    if c["illustrator"]:
        credit = work["illustrations"]["credit"]
        paras.append(f'{esc(s["illustrations"])}: {esc(c["illustrator"])} ({c["year"]}), '
                     f'{esc(s["scans_by"].format(credit["name"]))} (<a href="{esc(credit["url"])}">{esc(credit["url"])}</a>).')
    if c["cover_painter"]:
        art = work["cover_art"]
        title = f'<i lang="{art.get("title_lang", "en")}">{esc(art["title"])}</i>' if art.get("title") else ""
        year = f' ({art["year"]})' if art.get("year") else ""
        line = f'{esc(s["cover"])}: {title}{year}, {esc(c["cover_painter"])}'
        if art.get("credit"):
            url = esc(art["credit"]["url"])
            line += f', {esc(s["cover_from"].format(art["credit"]["name"]))} (<a href="{url}">{url}</a>)'
        paras.append(line + ".")
    paras.append(f'{esc(s["text"])}: {esc(src["name"])} (<a href="{esc(src["url"])}">{esc(src["url"])}</a>).')
    paras.append(esc(s["edition"].format(year=date[:4])))
    paras.append(esc(REVISION[lang].format(n=number, date=date)))
    paras.append(esc(rights_line(lang, work, s, c)))
    body = ('\t\t<section id="colophon" epub:type="colophon">\n'
            f'\t\t\t<h2>{esc(s["colophon"])}</h2>\n'
            + "\n".join(f"\t\t\t<p>{p}</p>" for p in paras)
            + "\n\t\t</section>")
    return page(lang, s["colophon"], "backmatter", body)


def nav(lang: str, s: dict, toc: list[tuple[str, str]], start: str) -> str:
    items = "\n".join(f'\t\t\t\t<li>\n\t\t\t\t\t<a href="text/{href}">{esc(label)}</a>\n\t\t\t\t</li>' for href, label in toc)
    return f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="{XHTML_NS}" xmlns:epub="{EPUB_NS}" lang="{lang}" xml:lang="{lang}">
	<head>
		<title>{esc(s["toc"])}</title>
		<link href="css/scrollia.css" rel="stylesheet" type="text/css"/>
	</head>
	<body epub:type="frontmatter">
		<nav id="toc" role="doc-toc" epub:type="toc">
			<h2>{esc(s["toc"])}</h2>
			<ol>
{items}
			</ol>
		</nav>
		<nav id="landmarks" epub:type="landmarks" hidden="hidden">
			<ol>
				<li>
					<a href="text/{start}" epub:type="bodymatter">{esc(s["start"])}</a>
				</li>
				<li>
					<a href="nav.xhtml" epub:type="toc">{esc(s["toc"])}</a>
				</li>
			</ol>
		</nav>
	</body>
</html>
"""


def ncx(uid: str, title: str, spine: list[tuple[str, str]]) -> str:
    points = "\n".join(
        f'\t\t<navPoint id="navpoint-{i}" playOrder="{i}">\n'
        f"\t\t\t<navLabel>\n\t\t\t\t<text>{esc(label)}</text>\n\t\t\t</navLabel>\n"
        f'\t\t\t<content src="text/{href}"/>\n\t\t</navPoint>'
        for i, (href, label) in enumerate(spine, 1))
    return f"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
	<head>
		<meta content="{uid}" name="dtb:uid"/>
		<meta content="1" name="dtb:depth"/>
		<meta content="0" name="dtb:totalPageCount"/>
		<meta content="0" name="dtb:maxPageNumber"/>
	</head>
	<docTitle>
		<text>{esc(title)}</text>
	</docTitle>
	<navMap>
{points}
	</navMap>
</ncx>
"""


def opf(lang: str, uid: str, c: dict, ed: dict, modified: str, manifest: list[tuple[str, str, str, str]],
        spine_ids: list[str], has_cover: bool, rights: str) -> str:
    items = "\n".join(
        f'\t\t<item href="{href}" id="{iid}" media-type="{mt}"' + (f' properties="{props}"' if props else "") + "/>"
        for iid, href, mt, props in manifest)
    refs = "\n".join(f'\t\t<itemref idref="{i}"/>' for i in spine_ids)
    translator = ""
    if c["translators"]:
        translator = (f'\t\t<dc:contributor id="translator">{esc(c["translators"])}</dc:contributor>\n'
                      f'\t\t<meta property="role" refines="#translator" scheme="marc:relators">trl</meta>\n')
    if c["illustrator"]:
        translator += (f'\t\t<dc:contributor id="illustrator">{esc(c["illustrator"])}</dc:contributor>\n'
                       f'\t\t<meta property="role" refines="#illustrator" scheme="marc:relators">ill</meta>\n')
    if c["cover_painter"]:
        translator += (f'\t\t<dc:contributor id="cover-artist">{esc(c["cover_painter"])}</dc:contributor>\n'
                       f'\t\t<meta property="role" refines="#cover-artist" scheme="marc:relators">cov</meta>\n')
    cover_meta = '\t\t<meta content="cover-image" name="cover"/>\n' if has_cover else ""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" dir="ltr" unique-identifier="uid" version="3.0" xml:lang="{lang}">
	<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
		<dc:identifier id="uid">{uid}</dc:identifier>
		<dc:title id="title">{esc(ed["title"])}</dc:title>
		<dc:language>{lang}</dc:language>
		<dc:creator id="author">{esc(c["author"])}</dc:creator>
		<meta property="file-as" refines="#author">{esc(c["author_file_as"])}</meta>
		<meta property="role" refines="#author" scheme="marc:relators">aut</meta>
{translator}		<dc:publisher>Scrollia</dc:publisher>
		<dc:source>{esc(ed["source"]["url"])}</dc:source>
		<dc:rights>{esc(rights)} Scrollia’s contributions are dedicated to the public domain (CC0 1.0).</dc:rights>
		<meta property="dcterms:modified">{modified}</meta>
{cover_meta}	</metadata>
	<manifest>
{items}
	</manifest>
	<spine toc="ncx">
{refs}
	</spine>
</package>
"""


CONTAINER = """<?xml version="1.0" encoding="utf-8"?>
<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
	<rootfiles>
		<rootfile full-path="epub/content.opf" media-type="application/oebps-package+xml"/>
	</rootfiles>
</container>
"""


def build(view: dict, edition: dict) -> Path:
    work = view["work"]["data"]
    ed = edition["data"]
    lang = ed["language"]
    s = STRINGS.get(lang) or fail(f"no interface strings for {lang}")
    c = credits(view, ed)

    texts: dict[str, str] = {}
    toc: list[tuple[str, str]] = []
    spine: list[tuple[str, str]] = [("titlepage.xhtml", s["titlepage"])]
    if work.get("frontispiece"):
        spine.append(("frontispiece.xhtml", s["frontispiece"]))
    chapters = {ch["file"] for ch in ed["chapters"]}
    names = (list(ed.get("frontmatter", [])) + [ch["file"] for ch in ed["chapters"]]
             + list(ed.get("backmatter", [])))
    for name in names:
        sha = edition["files"].get(f"text/{name}") or fail(f"{lang}: text/{name} is not in the store")
        raw = content.get_blob(sha).decode("utf-8")
        root = check_xhtml(f"{lang}/text/{name}", raw, lang)
        if name in chapters:
            ordinal, title, heading = chapter_heading(root)
            if ordinal is None and title is None:
                # a plain heading: 'Letter I' (SE's label and ordinal spans), 'Lettre I'
                ordinal = heading if heading is not None and itertext(heading) else None
            if ordinal is None and title is None:
                title = root.find(f"{{{XHTML_NS}}}head/{{{XHTML_NS}}}title")
            if ordinal is None and title is None:
                fail(f"{lang}/text/{name}: chapter needs an h2, an h3 or a title")
            label = ". ".join(itertext(e) for e in (ordinal, title) if e is not None)
        else:
            label = itertext(root.find(f"{{{XHTML_NS}}}head/{{{XHTML_NS}}}title"))
        texts[name] = prepare_source(raw)
        toc.append((name, label))
        spine.append((name, label))

    # Deterministic: the date is the latest store revision this book depends on.
    modified = max([edition["created_at"], view["work"]["created_at"]]
                   + [view["person_revisions"][p]["created_at"] for p in book_persons(work, ed)])

    texts["titlepage.xhtml"] = titlepage(lang, ed, s, c)
    if work.get("frontispiece"):
        texts["frontispiece.xhtml"] = frontispiece(lang, work, s)
    texts["colophon.xhtml"] = colophon(lang, work, ed, s, c, edition["number"], modified[:10])
    toc.append(("colophon.xhtml", s["colophon"]))
    spine.append(("colophon.xhtml", s["colophon"]))
    for name in ("titlepage.xhtml", "frontispiece.xhtml", "colophon.xhtml"):
        if name in texts:
            check_xhtml(name, texts[name], lang)
    if (work.get("illustrations") or {}).get("line_art"):
        # Readers invert black-on-transparent engravings in dark themes.
        texts = {k: v.replace('epub:type="z3998:illustration"', f'epub:type="z3998:illustration {LINE_ART}"')
                 for k, v in texts.items()}

    image_names = sorted({m for t in texts.values() for m in re.findall(r'src="\.\./images/([\w-]+)\.png"', t)},
                         key=lambda n: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)])
    assets = (work.get("illustrations") or {}).get("assets", {})
    images = {name: content.get_blob(assets.get(name) or fail(f"work.json: no asset for {name}"))
              for name in image_names}
    cover = book_cover(work, lang, ed["title"], c["author"])
    cover_bytes = cover.read_bytes() if cover else None
    if not cover_bytes:
        print(f"build: no cover art or ImageMagick missing; {lang} has no cover", file=sys.stderr)

    uid = "urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://scrollia.org/editions/{ed['id']}"))
    manifest = [("ncx", "toc.ncx", "application/x-dtbncx+xml", ""),
                ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                ("css", "css/scrollia.css", "text/css", "")]
    if cover_bytes:
        manifest.append(("cover-image", "images/cover.jpg", "image/jpeg", "cover-image"))
    manifest += [(f"img-{n}", f"images/{n}.png", "image/png", "") for n in image_names]
    spine_ids = []
    for href, _ in spine:
        iid = href.removesuffix(".xhtml")
        manifest.append((iid, f"text/{href}", "application/xhtml+xml", ""))
        spine_ids.append(iid)

    files: list[tuple[str, bytes]] = [
        ("META-INF/container.xml", CONTAINER.encode()),
        ("epub/content.opf", opf(lang, uid, c, ed, modified, manifest, spine_ids, bool(cover_bytes),
                                 rights_line(lang, work, STRINGS["en"], c)).encode()),
        ("epub/toc.ncx", ncx(uid, ed["title"], spine).encode()),
        ("epub/nav.xhtml", nav(lang, s, toc, ed["chapters"][0]["file"]).encode()),
        ("epub/css/scrollia.css", CSS.encode()),
    ]
    if cover_bytes:
        files.append(("epub/images/cover.jpg", cover_bytes))
    files += [(f"epub/images/{n}.png", images[n]) for n in image_names]
    files += [(f"epub/text/{href}", texts[href].encode()) for href, _ in spine]

    OUT_BOOKS.mkdir(parents=True, exist_ok=True)
    # Scrollia IA keeps a distinct filename when a historical edition shares the language.
    siblings = [e["data"] for e in view["editions"]
                if e["data"]["language"] == lang and e["data"]["status"] != "retired"]
    dual = len({s.get("origin") for s in siblings}) > 1
    suffix = ".scrollia" if dual and ed.get("origin") == "scrollia" else ""
    out = OUT_BOOKS / f"{work['slug']}.{lang}{suffix}.epub"
    tmp = out.with_suffix(".tmp")
    stamp = (1980, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype", stamp), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for name, data in files:
            info = zipfile.ZipInfo(name, stamp)
            info.compress_type = zipfile.ZIP_STORED if name.endswith((".png", ".jpg")) else zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    tmp.replace(out)
    return out


def book_persons(work: dict, ed: dict) -> list[str]:
    ids = [c["person"] for c in work["creators"]]
    ids += [x["creator"] for x in (work.get("illustrations"), work.get("cover_art")) if x and x.get("creator")]
    return list(dict.fromkeys(ids + [c["person"] for c in ed.get("contributors", [])]))


def servable(view: dict, edition: dict) -> tuple[bool, str]:
    """Whether Scrollia builds and serves this edition, and why not.

    Regional historical editions may be built when free in at least one
    modelled country (docs/DATA-MODEL.md §8); the API hides them where they
    are not free.
    """
    ed = edition["data"]
    if ed["status"] == "retired":
        return False, "retired"
    if ed["status"] != "published" and os.environ.get("SCROLLIA_SHOW_DRAFTS") != "1":
        return False, f"{ed['status']} (set SCROLLIA_SHOW_DRAFTS=1 to serve it locally)"
    if not rights.is_free_somewhere(view["work"]["data"], ed, view["persons"]):
        since, reasons = rights.universal_since(view["work"]["data"], ed, view["persons"])
        return False, f"not free in any modelled country ({since or '; '.join(reasons[-1:])})"
    return True, ""


def cover_paths(slug: str) -> tuple[Path, Path]:
    """(full size for the EPUB, thumbnail served by the API) of a work's single cover."""
    return OUT_COVERS / f"{slug}.jpg", OUT_COVERS / f"{slug}.thumb.jpg"


def work_cover(work: dict) -> Path | None:
    """The work's single textless cover for the app and the web, rendered from
    its cover art (DESIGN.md §17.1)."""
    art = work.get("cover_art")
    if not art or not covers.magick_available():
        return None
    out, thumb = cover_paths(work["slug"])
    stamp = out.with_name(out.name + ".src")
    key = covers.art_signature(art)
    if not (out.exists() and thumb.exists() and stamp.exists() and stamp.read_text() == key):
        covers.render_art(content.blob_path(art["asset"]), out, art)
        covers.thumbnail(out, thumb)
        stamp.write_text(key)
    return out


def edition_cover_paths(slug: str, lang: str) -> tuple[Path, Path]:
    """(full size for the EPUB, thumbnail served by the API) of an edition's cover."""
    return OUT_COVERS / f"{slug}.{lang}.jpg", OUT_COVERS / f"{slug}.{lang}.thumb.jpg"


def book_cover(work: dict, lang: str, title: str, author: str) -> Path | None:
    """An edition's cover: the work's art with this edition's title and author
    (DESIGN.md §17.1). Goes inside the EPUB; its thumbnail is what the app and
    the web show for that edition. Without the subtitle, as the API serves the title.

    `lang` may be `fr` or `fr.scrollia` (file key); the BCP 47 tag is the part
    before the first dot.
    """
    title = split_title(title)[0]
    art = work.get("cover_art")
    if not art or not covers.magick_available():
        return None
    tag = lang.split(".", 1)[0]
    out, thumb = edition_cover_paths(work["slug"], lang)
    stamp = out.with_name(out.name + ".src")
    key = covers.book_cover_signature(art, title, author, tag)
    if not (out.exists() and thumb.exists() and stamp.exists() and stamp.read_text() == key):
        covers.render_book_cover(content.blob_path(art["asset"]), out, art, title, author, tag)
        covers.thumbnail(out, thumb)
        stamp.write_text(key)
    return out


def state_key(view: dict, edition: dict) -> str:
    """Changes whenever anything the EPUB depends on changes, including this code."""
    work, ed = view["work"], edition["data"]
    parts = {
        "edition": [edition["id"], edition["number"]],
        "work": work["number"],
        "persons": {p: view["person_revisions"][p]["number"] for p in book_persons(work["data"], ed)},
        "code": [hashlib.sha256(Path(m.__file__).read_bytes()).hexdigest() for m in (sys.modules[__name__], covers)],
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def build_all(force: bool = False, only: str | None = None, languages: list[str] | None = None) -> None:
    """Pipeline stage: build every servable edition in the store whose inputs changed."""
    conn = content.connect()
    state = json.loads(BUILD_STATE.read_text()) if BUILD_STATE.exists() else {}
    expected_books, expected_covers = set(), set()
    for slug in content.work_slugs(conn):
        if only and slug != only:
            continue
        view = content.work_view(conn, slug)
        cover = work_cover(view["work"]["data"])
        if cover:
            expected_covers |= {p.name for p in cover_paths(slug)} | {cover.name + ".src"}
        for edition in view["editions"]:
            lang = edition["data"]["language"]
            if languages and lang not in languages:
                continue
            ok, why = servable(view, edition)
            if not ok:
                print(f"build: skip {slug}.{lang} (edition {edition['id']}): {why}")
                continue
            siblings = [e["data"] for e in view["editions"]
                        if e["data"]["language"] == lang and e["data"]["status"] != "retired"]
            dual = len({s.get("origin") for s in siblings}) > 1
            suffix = ".scrollia" if dual and edition["data"].get("origin") == "scrollia" else ""
            out = OUT_BOOKS / f"{slug}.{lang}{suffix}.epub"
            expected_books.add(out.name)
            cover_key = f"{lang}{suffix}"
            ed_cover = book_cover(view["work"]["data"], cover_key, edition["data"]["title"],
                                  credits(view, edition["data"])["author"])
            if ed_cover:
                expected_covers |= {p.name for p in edition_cover_paths(slug, cover_key)} | {ed_cover.name + ".src"}
            key = state_key(view, edition)
            if force or not out.exists() or state.get(out.name) != key:
                build(view, edition)
                state[out.name] = key
                print(f"build: {out.relative_to(API_DIR)} r{edition['number']} ({out.stat().st_size / 1e6:.1f} MB)")
    if not only and not languages:
        for d, keep in ((OUT_BOOKS, expected_books), (OUT_COVERS, expected_covers)):
            for p in d.glob("*") if d.exists() else []:
                if p.is_file() and not p.name.startswith(".") and p.name not in keep:
                    p.unlink()
                    print(f"build: removed stale {p.relative_to(API_DIR)}")
        state = {k: v for k, v in state.items() if k in expected_books}
    OUT_BOOKS.mkdir(parents=True, exist_ok=True)
    BUILD_STATE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("work", nargs="?", help="work slug in the content store; default: every work")
    ap.add_argument("--languages", help="comma-separated; default: every servable edition")
    args = ap.parse_args()
    build_all(force=True, only=args.work, languages=args.languages.split(",") if args.languages else None)


if __name__ == "__main__":
    main()
