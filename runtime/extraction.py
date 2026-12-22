"""Read the supported document formats into bounded, Markdown-friendly text."""
from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from itertools import groupby
from pathlib import Path
from zipfile import ZipFile

from runtime.text_files import decode_text

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
MAX_DOCUMENT_PAGES = 200
MAX_EXTRACTED_CHARS = 500_000
MAX_WORKSHEET_ROWS = 5_000
MAX_WORKSHEET_COLUMNS = 100
SUPPORTED_DOCUMENT_EXTENSIONS = (
    ".pdf", ".docx", ".xlsx", ".csv", ".tsv", ".txt", ".md", ".png", ".jpg", ".jpeg",
)
SUPPORTED_DOCUMENT_LABEL = "PDF, Word, Excel, CSV/TSV, text, Markdown, PNG and JPG/JPEG"
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg"})


@dataclass
class ExtractedDocument:
    source: Path
    pages: list[tuple[int, str]]
    ocr_used: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        if self.source.suffix.lower() == ".pdf":
            return "\n\n".join(f"[Page {number}]\n{text}" for number, text in self.pages)
        return "\n\n".join(text for _, text in self.pages)


def extract_document(path: Path, *, use_ocr: bool = False) -> ExtractedDocument:
    """Extract text once; preserve page labels where the format supports them."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ValueError("The selected document does not exist or is not a file.")
    if path.stat().st_size > MAX_DOCUMENT_BYTES:
        raise ValueError("The document is larger than the 20 MB processing limit.")
    suffix = path.suffix.lower()
    warnings: list[str] = []
    if suffix in {".txt", ".md"}:
        pages = [(1, _read_text_document(path))]
        ocr_used = False
    elif suffix == ".pdf":
        if use_ocr:
            pages, ocr_used = _indra_extract(path)
        else:
            pages, table_warnings = _pdfplumber_extract_pdf(path)
            warnings.extend(table_warnings)
            ocr_used = False
            pages_missing_text = [number for number, text in pages if not text.strip()]
            if pages_missing_text and not any(text.strip() for _, text in pages):
                raise ValueError(
                    "This PDF has no selectable text and may be scanned. Turn on 'Use OCR for scanned PDFs and images' "
                    "to read it, or use a PDF with selectable text."
                )
            elif pages_missing_text:
                missing = ", ".join(str(number) for number in pages_missing_text[:10])
                extra = "…" if len(pages_missing_text) > 10 else ""
                warnings.append(
                    f"PDF pages {missing}{extra} had no selectable text and were not OCRed. "
                    "Content on those pages may be missing. Turn on OCR and run again if needed."
                )
    elif suffix == ".docx":
        pages, document_warnings = _docx_extract(path)
        warnings.extend(document_warnings)
        ocr_used = False
    elif suffix in {".csv", ".tsv"}:
        pages = [(1, _delimited_text_to_markdown(path))]
        ocr_used = False
    elif suffix == ".xlsx":
        pages, document_warnings = _xlsx_extract(path)
        warnings.extend(document_warnings)
        ocr_used = False
    elif suffix in IMAGE_EXTENSIONS:
        if not use_ocr:
            raise ValueError("This is an image. Turn on 'Use OCR for scanned PDFs and images' to extract its text.")
        pages, ocr_used = _indra_extract(path)
    else:
        raise ValueError(f"Supported formats are {SUPPORTED_DOCUMENT_LABEL}.")

    total = sum(len(text) for _, text in pages)
    if total > MAX_EXTRACTED_CHARS:
        raise ValueError("Extracted text exceeds the 500,000-character processing limit.")
    if not any(text.strip() for _, text in pages):
        raise ValueError("No text was extracted. For a scan, turn on OCR and try again.")
    return ExtractedDocument(path, pages, ocr_used, warnings)


def _read_text_document(path: Path) -> str:
    try:
        text = decode_text(path.read_bytes())
    except UnicodeError as exc:
        raise ValueError("This file's text encoding isn't supported. Save it as UTF-8 and try again.") from exc
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _pdfplumber_extract_pdf(path: Path) -> tuple[list[tuple[int, str]], list[str]]:
    """Extract PDF text and place detected tables into Markdown at their page position."""
    try:
        import pdfplumber
        from pdfminer.pdfdocument import PDFPasswordIncorrect
    except ImportError as exc:
        raise RuntimeError(
            "PDF layout support is missing. Activate your task runner Python environment and run: "
            "python -m pip install -e '.[documents]'"
        ) from exc

    try:
        with pdfplumber.open(str(path)) as document:
            if len(document.pages) > MAX_DOCUMENT_PAGES:
                raise ValueError("The PDF exceeds the 200-page processing limit.")
            pages: list[tuple[int, str]] = []
            found_tables = False
            for page_number, page in enumerate(document.pages, start=1):
                tables = _find_pdfplumber_tables(page)
                found_tables = found_tables or bool(tables)
                text = _page_text_with_tables(page, tables)
                pages.append((page_number, text))
    except ValueError:
        raise
    except Exception as exc:
        # pdfplumber wraps the pdfminer error, and neither has a message.
        if any(isinstance(arg, PDFPasswordIncorrect) for arg in exc.args):
            raise ValueError(
                "This PDF is password-protected. Save a copy without the password and choose that file."
            ) from exc
        raise ValueError(f"Could not read this PDF: {exc}") from exc

    warnings = []
    if found_tables:
        warnings.append(
            "One or more tables were detected and converted to Markdown. Check their values against the original, "
            "especially merged cells, nested headers, and text wrapped across multiple lines."
        )
    return pages, warnings


def _find_pdfplumber_tables(page: object) -> list[object]:
    """Find ruled tables first, then try text alignment for borderless tables."""
    try:
        tables = [table for table in page.find_tables() if _looks_like_table(table)]
    except Exception:
        tables = []
    if tables:
        return sorted(tables, key=lambda table: (table.bbox[1], table.bbox[0]))

    try:
        tables = page.find_tables(
            table_settings={"vertical_strategy": "text", "horizontal_strategy": "text"}
        )
        words = page.extract_words()
        return sorted(
            (table for table in tables if _looks_like_table(table) and not _cuts_through_words(table, words)),
            key=lambda table: (table.bbox[1], table.bbox[0]),
        )
    except Exception:
        return []


def _cuts_through_words(table: object, words: list[dict]) -> bool:
    """True if a column edge guessed from text alignment runs through a word."""
    _, top, _, bottom = table.bbox
    edges = {x for cell in table.cells for x in (cell[0], cell[2])}
    return any(
        word["x0"] + 1 < x < word["x1"] - 1
        for word in words
        if top <= (word["top"] + word["bottom"]) / 2 <= bottom
        for x in edges
    )


def _looks_like_table(table: object) -> bool:
    """Ignore small or empty detections that are unlikely to be a useful table."""
    try:
        rows = table.extract()
        nonempty_rows = [row for row in rows if any(str(cell or "").strip() for cell in row)]
        return len(nonempty_rows) >= 2 and max((len(row) for row in nonempty_rows), default=0) >= 2 and any(
            sum(bool(str(cell or "").strip()) for cell in row) >= 2 for row in nonempty_rows
        )
    except Exception:
        return False


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    return str(value)


def _rows_to_markdown(rows: Iterable[Iterable[object]]) -> str:
    """Render rows as a Markdown table without losing empty columns or line breaks."""
    normalized = [
        [
            _cell_text(cell)
            .replace("\r\n", "\n")
            .replace("\n", "<br>")
            .replace("|", "\\|")
            .strip()
            for cell in row
        ]
        for row in rows
    ]
    normalized = [row for row in normalized if any(cell for cell in row)]
    if not normalized:
        return ""
    column_count = max((len(row) for row in normalized), default=0)
    if column_count < 1:
        return ""
    normalized = [row + [""] * (column_count - len(row)) for row in normalized]
    lines = [
        "| " + " | ".join(normalized[0]) + " |",
        "| " + " | ".join(["---"] * column_count) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in normalized[1:])
    return "\n".join(lines)


def _table_as_markdown(table: object) -> str:
    return _rows_to_markdown(table.extract())


def _word_list_marker(paragraph: object) -> str:
    """Return the Markdown marker for a paragraph listed with Word's toolbar buttons."""
    properties = paragraph._p.pPr
    numbering = None if properties is None else properties.numPr
    if numbering is None or numbering.numId is None or numbering.numId.val == 0:
        return ""
    level = 0 if numbering.ilvl is None else numbering.ilvl.val
    try:
        definitions = paragraph.part.package.main_document_part.numbering_part.element
        abstract_id = definitions.num_having_numId(numbering.numId.val).abstractNumId.val
    except (KeyError, NotImplementedError):
        return ""
    formats = definitions.xpath(
        f'./w:abstractNum[@w:abstractNumId="{abstract_id}"]/w:lvl[@w:ilvl="{level}"]/w:numFmt/@w:val'
    )
    if not formats or formats[0] == "none":
        return ""
    return "- " if formats[0] == "bullet" else "1. "


def _format_docx_paragraph(paragraph: object) -> str:
    """Retain common inline emphasis and paragraph/list styles from Word."""
    chunks = []
    # Word often splits one bold phrase into several runs, so join them first.
    runs = (run for run in paragraph.runs if run.text)
    for (bold, italic), group in groupby(runs, key=lambda run: (bool(run.bold), bool(run.italic))):
        text = "".join(run.text for run in group).replace("\n", "<br>")
        marked = text.strip()
        if not marked:
            chunks.append(text)
            continue
        if bold:
            marked = f"**{marked}**"
        if italic:
            marked = f"*{marked}*"
        # Markdown ignores markers that sit next to a space, so spaces stay outside.
        chunks.append(text[: len(text) - len(text.lstrip())] + marked + text[len(text.rstrip()):])
    text = "".join(chunks).strip() or paragraph.text.strip()
    if not text:
        return ""
    style = (getattr(getattr(paragraph, "style", None), "name", "") or "").lower()
    if style == "title":
        return f"# {text}"
    if style.startswith("heading "):
        level = style.removeprefix("heading ").strip()
        return f"{'#' * min(max(int(level) if level.isdigit() else 1, 1), 6)} {text}"
    if "list bullet" in style:
        return f"- {text}"
    if "list number" in style:
        return f"1. {text}"
    return _word_list_marker(paragraph) + text


# python-docx only reads runs, paragraphs and cells that are direct children, so
# anything inside one of these wrappers would be skipped.
_WORD_WRAPPERS = (
    "w:hyperlink", "w:ins", "w:moveTo", "w:sdt", "w:sdtContent", "w:customXml",
    "w:smartTag", "w:fldSimple", "w:dir", "w:bdo",
)


# Text Word doesn't show, and the fallback copy it saves of each text box.
_WORD_HIDDEN = ("w:del", "w:moveFrom", "w:sdtPr", "w:sdtEndPr", "mc:Fallback")
_WORD_NAMESPACES = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
}


def _word_tag(name: str) -> str:
    prefix, local_name = name.split(":")
    return f"{{{_WORD_NAMESPACES[prefix]}}}{local_name}"


def _flatten_word_xml(root: object) -> None:
    """Unwrap links, form fields and tracked insertions, and move text boxes after their paragraph."""
    for element in list(root.iter(*map(_word_tag, _WORD_HIDDEN))):
        element.getparent().remove(element)
    for element in list(root.iter(*map(_word_tag, _WORD_WRAPPERS))):
        for child in list(element):
            element.addprevious(child)
        element.getparent().remove(element)
    for box in list(root.iter(_word_tag("w:txbxContent"))):
        paragraph = next(box.iterancestors(_word_tag("w:p")))
        for child in reversed(list(box)):
            paragraph.addnext(child)


def _word_cell_text(cell: object) -> str:
    """Return a cell's text, with each row of a table inside it on its own line."""
    from docx.table import Table

    lines: list[str] = []
    for block in cell.iter_inner_content():
        if isinstance(block, Table):
            lines.extend(" | ".join(_word_cell_text(inner) for inner in row.cells) for row in block.rows)
        else:
            lines.append(block.text)
    return "\n".join(lines).strip()


def _word_blocks_to_markdown(container: object) -> tuple[list[str], bool]:
    """Convert the paragraphs and tables of a body, header or footer, and report merged cells."""
    from docx.table import Table

    parts: list[str] = []
    merged_cells_found = False
    for block in container.iter_inner_content():
        if isinstance(block, Table):
            text = _rows_to_markdown([_word_cell_text(cell) for cell in row.cells] for row in block.rows)
            if any(len({cell._tc for cell in row.cells}) < len(row.cells) for row in block.rows):
                merged_cells_found = True
        else:
            text = _format_docx_paragraph(block)
        if text:
            parts.append(text)
    return parts, merged_cells_found


def _word_headers_and_footers(document: object) -> tuple[list[str], list[str]]:
    """Return each different header and footer once, however many pages repeat it."""
    headers: list[str] = []
    footers: list[str] = []
    for section in document.sections:
        for found, kinds in (
            (headers, (section.first_page_header, section.header, section.even_page_header)),
            (footers, (section.first_page_footer, section.footer, section.even_page_footer)),
        ):
            for item in kinds:
                if item.is_linked_to_previous:
                    continue
                _flatten_word_xml(item._element)
                text = "\n\n".join(_word_blocks_to_markdown(item)[0])
                if text and text not in found:
                    found.append(text)
    return headers, footers


def _docx_extract(path: Path) -> tuple[list[tuple[int, str]], list[str]]:
    """Extract Word text and tables in document order, with headers first and footers last."""
    try:
        from docx import Document
    except ImportError as exc:
        raise RuntimeError(
            "Word document support is missing. Install task runner's document dependencies: "
            "python -m pip install -e '.[documents]'"
        ) from exc

    try:
        document = Document(str(path))
        warnings: list[str] = []
        _flatten_word_xml(document.element.body)
        body, merged_cells_found = _word_blocks_to_markdown(document)
        headers, footers = _word_headers_and_footers(document)
        parts = headers + body + footers
        if getattr(document, "inline_shapes", []):
            warnings.append(
                "This Word document contains embedded images or visual objects. Their text was not extracted; "
                "save important images separately and use OCR on them."
            )
        if merged_cells_found:
            warnings.append(
                "A Word table uses merged cells. Its contents were extracted, but merged-cell layout may not "
                "look exactly like the original."
            )
        if not parts:
            raise ValueError("No readable text or tables were found in this Word document.")
        return [(1, "\n\n".join(parts))], warnings
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Could not read this Word document: {exc}") from exc


def _delimited_text_to_markdown(path: Path) -> str:
    """Convert CSV/TSV rows into a Markdown table while retaining every cell."""
    text = _read_text_document(path)
    if not text.strip():
        raise ValueError("The selected CSV/TSV file is empty.")
    if path.suffix.lower() == ".tsv":
        delimiter = "\t"
    else:
        try:
            delimiter = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    result = _rows_to_markdown(rows)
    if not result:
        raise ValueError("No readable rows were found in this CSV/TSV file.")
    return result


def _xlsx_extract(path: Path) -> tuple[list[tuple[int, str]], list[str]]:
    """Extract worksheet cell values as separate Markdown tables."""
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError(
            "Excel workbook support is missing. Install task runner's document dependencies: "
            "python -m pip install -e '.[documents]'"
        ) from exc

    parts: list[str] = []
    warnings: list[str] = []
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            for worksheet in workbook.worksheets:
                # The size saved in the file can be missing or count cells that
                # only have formatting, so the limits apply to cells with values.
                worksheet.reset_dimensions()
                rows = []
                for number, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
                    values = [_cell_text(value) for value in row]
                    while values and not values[-1]:
                        values.pop()
                    if not values:
                        continue
                    if number > MAX_WORKSHEET_ROWS or len(values) > MAX_WORKSHEET_COLUMNS:
                        raise ValueError(
                            f"Worksheet '{worksheet.title}' exceeds the extraction limit of "
                            f"{MAX_WORKSHEET_ROWS} rows by {MAX_WORKSHEET_COLUMNS} columns."
                        )
                    rows.append(values)
                table = _rows_to_markdown(rows)
                if table:
                    parts.extend([f"## Worksheet: {worksheet.title}", table])
        finally:
            workbook.close()
        # openpyxl doesn't load charts in read-only mode, so look in the file itself.
        with ZipFile(path) as archive:
            if any(name.startswith("xl/charts/") for name in archive.namelist()):
                warnings.append(
                    "This workbook contains charts. Cell values were extracted, but chart graphics were not."
                )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Could not read this Excel workbook: {exc}") from exc
    if not parts:
        raise ValueError("No readable cell values were found in this Excel workbook.")
    warnings.append(
        "Excel cell values and table layout were extracted. Fonts, colors, formulas without saved results, "
        "and other visual formatting may not be preserved. Check important calculated values in Excel."
    )
    return [(1, "\n\n".join(parts))], warnings


def _page_text_with_tables(page: object, tables: list[object]) -> str:
    """Keep normal text readable while excluding table cells from the prose."""
    if not tables:
        return (page.extract_text() or "").strip()

    table_bounds = [tuple(float(value) for value in table.bbox) for table in tables]

    def outside_table(character: dict) -> bool:
        if character.get("object_type") != "char":
            return True
        center_x = (float(character.get("x0", 0)) + float(character.get("x1", 0))) / 2
        center_y = (float(character.get("top", 0)) + float(character.get("bottom", 0))) / 2
        return not any(
            left <= center_x <= right and top <= center_y <= bottom
            for left, top, right, bottom in table_bounds
        )

    # Tables on the same vertical band (such as two side-by-side tables) are
    # grouped so surrounding text is only extracted once.
    groups: list[list[object]] = []
    group_bottom = -1.0
    for table in tables:
        top, bottom = float(table.bbox[1]), float(table.bbox[3])
        if not groups or top > group_bottom + 1:
            groups.append([table])
            group_bottom = bottom
        else:
            groups[-1].append(table)
            group_bottom = max(group_bottom, bottom)

    # Some PDFs don't start their page coordinates at zero.
    left, page_top, right, page_bottom = page.bbox
    parts: list[str] = []
    cursor_y = page_top
    for group in groups:
        top = min(float(table.bbox[1]) for table in group)
        bottom = max(float(table.bbox[3]) for table in group)
        if top > cursor_y:
            before = page.crop((left, cursor_y, right, top)).filter(outside_table).extract_text()
            if before and before.strip():
                parts.append(before.strip())
        # Text beside a table is kept instead of being lost merely because it shares
        # the same horizontal band. Table cells themselves are filtered out.
        band = page.crop((left, top, right, bottom)).filter(outside_table).extract_text()
        if band and band.strip():
            parts.append(band.strip())
        for table in sorted(group, key=lambda item: float(item.bbox[0])):
            markdown = _table_as_markdown(table)
            if markdown:
                parts.append(markdown)
        cursor_y = max(cursor_y, bottom)

    if cursor_y < page_bottom:
        after = page.crop((left, cursor_y, right, page_bottom)).filter(outside_table).extract_text()
        if after and after.strip():
            parts.append(after.strip())
    return "\n\n".join(parts).strip()


def _indra_extract(path: Path) -> tuple[list[tuple[int, str]], bool]:
    try:
        import indra_ocr
    except ImportError as exc:
        raise RuntimeError(
            "Local OCR is not installed. Activate your task runner Python environment and run: "
            "python -m pip install -e '.[ocr]'. Then restart task runner. "
            "The first OCR run downloads about 18 MB of model files."
        ) from exc
    try:
        converter = indra_ocr.load(threads=2, mode="auto")
        pages: list[tuple[int, str]] = []
        ocr_used = False
        prefer_plain_text = path.suffix.lower() in IMAGE_EXTENSIONS
        for page_number, page in converter.convert(str(path), max_pages=MAX_DOCUMENT_PAGES):
            # Images often contain aligned labels or screenshots that OCR layout
            # detection can misclassify as tables. Prefer line-ordered text for images;
            # keep Markdown structure for PDFs where table preservation is useful.
            if prefer_plain_text:
                extracted = getattr(page, "text", "") or getattr(page, "markdown", "")
            else:
                extracted = getattr(page, "markdown", "") or getattr(page, "text", "")
            pages.append((int(page_number), str(extracted)))
            ocr_used = ocr_used or getattr(page, "source", "") in {"ocr", "hybrid"}
        if not pages:
            raise ValueError("OCR did not return any pages.")
        return pages, ocr_used or path.suffix.lower() != ".pdf"
    except Exception as exc:
        raise RuntimeError(f"Local OCR failed: {exc}") from exc
