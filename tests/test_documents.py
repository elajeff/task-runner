import json
import re
from pathlib import Path

import pytest

from runtime.extraction import extract_document


def test_oversized_document_is_rejected(tmp_path: Path, monkeypatch):
    import runtime.extraction as extraction
    source = tmp_path / "big.txt"
    source.write_text("x" * 30)
    monkeypatch.setattr(extraction, "MAX_DOCUMENT_BYTES", 10)
    with pytest.raises(ValueError, match="larger than"):
        extract_document(source)


@pytest.mark.parametrize("code_page", ["cp1252", "cp1253"])
def test_greek_windows_and_utf16_text_files_are_read(tmp_path: Path, monkeypatch, code_page: str):
    import locale

    monkeypatch.setattr(locale, "getencoding", lambda: code_page)
    (tmp_path / "old.csv").write_bytes("Όνομα;Πόλη\r\nΝίκος;Άμφισσα".encode("cp1253"))
    (tmp_path / "wide.txt").write_text("Καλημέρα\n\nκόσμε", encoding="utf-16")

    assert "| Νίκος | Άμφισσα |" in extract_document(tmp_path / "old.csv").text
    assert extract_document(tmp_path / "wide.txt").text == "Καλημέρα\n\nκόσμε"


def test_western_windows_text_is_not_read_as_greek(tmp_path: Path, monkeypatch):
    import locale

    monkeypatch.setattr(locale, "getencoding", lambda: "cp1252")
    source = tmp_path / "french.txt"
    source.write_bytes("Le café près de l'église à côté".encode("cp1252"))

    assert extract_document(source).text == "Le café près de l'église à côté"


def test_missing_ocr_dependency_has_install_instructions(tmp_path: Path, monkeypatch):
    import builtins

    import runtime.extraction as extraction
    source = tmp_path / "scan.png"
    source.write_bytes(b"not a real image")
    real_import = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name == "indra_ocr":
            raise ImportError("mock missing OCR")
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded)
    with pytest.raises(RuntimeError, match="pip install"):
        extraction.extract_document(source, use_ocr=True)


def test_long_text_is_split_into_bounded_ai_sections(tmp_path: Path):
    from runtime.generation import MAX_SECTION_CHARS, _split_sections
    source = tmp_path / "long.txt"
    source.write_text(("Paragraph content. " * 1200) + "\n\n" + ("Second paragraph. " * 1200), encoding="utf-8")
    document = extract_document(source)
    sections = _split_sections(document.pages, page_labels=False)
    assert len(sections) > 1
    assert all(len(section) <= MAX_SECTION_CHARS for section in sections)
    assert all("[Page 1]" not in section for section in sections)


def test_pdf_with_a_table_and_shifted_page_coordinates_is_read(tmp_path: Path):
    original = (Path(__file__).parent / "fixtures" / "structured_table.pdf").read_bytes()
    # Same length, so the file's byte offsets stay valid.
    shifted = original.replace(b"/MediaBox[0 0 595 842]", b"/MediaBox[9 9 595 842]")
    assert shifted != original
    source = tmp_path / "shifted.pdf"
    source.write_bytes(shifted)

    text = extract_document(source).text

    assert "Quarterly revenue report" in text
    assert "| Alpha | 1,200 | 2025 |" in text
    assert "End of report." in text


def test_password_protected_pdf_says_so():
    with pytest.raises(ValueError, match="password-protected"):
        extract_document(Path(__file__).parent / "fixtures" / "locked.pdf")


def test_scanned_pdf_does_not_invoke_indra_when_ocr_is_disabled(tmp_path: Path, monkeypatch):
    import runtime.extraction as extraction

    source = tmp_path / "scan.pdf"
    source.write_bytes(b"mock pdf bytes")

    monkeypatch.setattr(extraction, "_pdfplumber_extract_pdf", lambda _path: ([(1, "")], []))
    monkeypatch.setattr(extraction, "_indra_extract", lambda _path: (_ for _ in ()).throw(AssertionError("OCR should not run")))
    with pytest.raises(ValueError, match="Use OCR for scanned PDFs and images"):
        extraction.extract_document(source, use_ocr=False)


def test_document_job_saves_progress_and_skips_completed_sections_on_resume(tmp_path: Path):
    from runtime.documents import create_document_job, load_document_job, process_document_job

    source = tmp_path / "long-notes.txt"
    source.write_text("Useful lecture sentence. " * 2200, encoding="utf-8")
    job_dir = create_document_job(source, ["summary"], False, tmp_path / "document_outputs")
    prompts: list[str] = []

    def provider_fails_once(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 2:
            raise RuntimeError("temporary provider failure")
        return json.dumps({"summary": f"Summary from call {len(prompts)}"})

    with pytest.raises(RuntimeError, match="temporary provider failure"):
        process_document_job(job_dir, provider_fails_once)

    saved_after_failure = load_document_job(job_dir)
    assert saved_after_failure["status"] == "failed"
    assert len(saved_after_failure["completed_sections"]) == 1
    assert saved_after_failure["last_completed_step"].startswith("Generated selected AI outputs for section 1")

    resumed_prompts: list[str] = []

    def provider_after_resume(prompt: str) -> str:
        resumed_prompts.append(prompt)
        return json.dumps({"summary": f"Resumed summary {len(resumed_prompts)}"})

    result_dir = process_document_job(job_dir, provider_after_resume)
    assert result_dir == job_dir
    assert load_document_job(job_dir)["status"] == "completed"
    assert len([p for p in prompts if "Source section 1/" in p]) == 1
    assert all("Source section 1/" not in prompt for prompt in resumed_prompts)
    assert (job_dir / "02_AI_Results" / "summary.md").is_file()
    assert "Resumed summary" in (job_dir / "02_AI_Results" / "summary.md").read_text(encoding="utf-8")


def test_resume_sends_every_paragraph_once_after_the_section_size_changes(tmp_path: Path, monkeypatch):
    import runtime.documents as documents
    import runtime.generation as generation

    source = tmp_path / "notes.txt"
    source.write_text("\n\n".join(f"paragraph-{i}. " + "word " * 160 for i in range(40)), encoding="utf-8")
    job_dir = documents.create_document_job(source, ["summary"], False, tmp_path / "outputs")
    calls = 0

    def echo_paragraphs(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("temporary provider failure")
        return json.dumps({"summary": " ".join(re.findall(r"paragraph-\d+", prompt))})

    with pytest.raises(RuntimeError, match="temporary provider failure"):
        documents.process_document_job(job_dir, echo_paragraphs)
    monkeypatch.setattr(generation, "MAX_SECTION_CHARS", 9_000)
    documents.process_document_job(job_dir, echo_paragraphs)

    summary = (job_dir / "02_AI_Results" / "summary.md").read_text(encoding="utf-8")
    assert summary.split() == [f"paragraph-{i}" for i in range(40)]


def test_large_tables_are_split_between_rows(tmp_path: Path):
    from runtime.generation import MAX_SECTION_CHARS, _split_sections

    source = tmp_path / "large.csv"
    source.write_text("Name,Value\n" + "".join(f"row {i},{i}\n" for i in range(3000)), encoding="utf-8")
    document = extract_document(source)
    sections = _split_sections(document.pages, page_labels=False)
    assert len(sections) > 1
    assert all(len(section) <= MAX_SECTION_CHARS for section in sections)
    assert [line for section in sections for line in section.splitlines()] == document.text.splitlines()


def test_ocr_warning_is_separate_from_exact_verbatim_extraction(tmp_path: Path):
    from runtime.documents import (
        create_document_job,
        load_document_job,
        process_document_job,
    )
    from runtime.extraction import ExtractedDocument

    source = tmp_path / "scan.png"
    source.write_bytes(b"mock image")
    job_dir = create_document_job(source, ["verbatim"], True, tmp_path / "document_outputs")

    def fake_extract(path: Path, *, use_ocr: bool = False) -> ExtractedDocument:
        assert use_ocr is True
        return ExtractedDocument(path, [(1, "Exact line.\nSecond line.")], ocr_used=True)

    process_document_job(job_dir, None, extract_fn=fake_extract)
    state = load_document_job(job_dir)
    assert state["status"] == "completed"
    assert (job_dir / "01_Extracted_Text" / "extracted_text.md").read_text(encoding="utf-8") == "Exact line.\nSecond line."
    notes = (job_dir / "03_Processing_Notes" / "processing_notes.md").read_text(encoding="utf-8")
    assert "OCR was used" in notes
    assert "OCR was used" not in (job_dir / "01_Extracted_Text" / "extracted_text.md").read_text(encoding="utf-8")
    assert (job_dir / "01_Extracted_Text" / "extracted_text.md").is_file()
    assert (job_dir / "03_Processing_Notes" / "processing_notes.md").is_file()


def test_results_folder_keeps_a_non_latin_file_name(tmp_path: Path):
    from runtime.documents import create_document_job

    source = tmp_path / "Εργασία Ιστορίας.txt"
    source.write_text("x", encoding="utf-8")

    job_dir = create_document_job(source, ["verbatim"], False, tmp_path / "outputs")

    assert job_dir.name.startswith("Εργασία_Ιστορίας_")


def test_resumable_job_list_excludes_completed_jobs(tmp_path: Path):
    from runtime.documents import create_document_job, list_resumable_document_jobs, process_document_job

    source = tmp_path / "notes.txt"
    source.write_text("Some notes.", encoding="utf-8")
    root = tmp_path / "outputs"
    waiting = create_document_job(source, ["verbatim"], False, root)
    completed = create_document_job(source, ["verbatim"], False, root)
    process_document_job(completed, None)
    jobs = list_resumable_document_jobs(root)
    ids = {Path(job["job_dir"]) for job in jobs}
    assert waiting in ids
    assert completed not in ids


def test_mixed_pdf_without_ocr_keeps_text_and_warns_about_unreadable_pages(tmp_path: Path, monkeypatch):
    import runtime.extraction as extraction

    source = tmp_path / "mixed.pdf"
    source.write_bytes(b"mock mixed pdf")

    monkeypatch.setattr(
        extraction,
        "_pdfplumber_extract_pdf",
        lambda _path: ([(1, "Selectable lecture text"), (2, "")], []),
    )
    monkeypatch.setattr(extraction, "_indra_extract", lambda _path: (_ for _ in ()).throw(AssertionError("OCR should not run")))
    document = extraction.extract_document(source, use_ocr=False)
    assert "Selectable lecture text" in document.text
    assert document.ocr_used is False
    assert document.warnings and "pages 2" in document.warnings[0]



def test_ocr_pdf_keeps_scanned_text_without_a_second_extraction(tmp_path: Path, monkeypatch):
    import runtime.extraction as extraction

    source = tmp_path / "report.pdf"
    source.write_bytes(b"mock pdf")
    pages = [(1, "Scanned paragraph\n\n|Name|Count|\n|---|---|\n|Alpha|12|"), (2, "Scanned page text")]
    monkeypatch.setattr(extraction, "_indra_extract", lambda _path: (pages, True))

    def unexpected_layout_pass(_path):
        raise AssertionError("OCR should extract the document once")

    monkeypatch.setattr(extraction, "_pdfplumber_extract_pdf", unexpected_layout_pass)
    result = extraction.extract_document(source, use_ocr=True)
    assert result.pages == pages
    assert result.ocr_used is True


def test_indra_ocr_uses_documented_python_api_only_when_requested(tmp_path: Path, monkeypatch):
    import sys
    from types import SimpleNamespace

    import runtime.extraction as extraction

    source = tmp_path / "scan.pdf"
    source.write_bytes(b"mock pdf bytes")

    class FakePdfPage:
        def extract_text(self, **kwargs):
            return ""

    class FakeReader:
        pages = [FakePdfPage()]

    class OcrPage:
        text = "recognized text"
        markdown = "# recognized text\n\n中文文本"
        source = "ocr"

    calls = {}
    class Converter:
        def convert(self, path, max_pages):
            calls["convert"] = (path, max_pages)
            return [(1, OcrPage())]

    def load(**kwargs):
        calls["load"] = kwargs
        return Converter()

    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=lambda _path: FakeReader()))
    monkeypatch.setitem(sys.modules, "indra_ocr", SimpleNamespace(load=load))
    document = extraction.extract_document(source, use_ocr=True)
    assert document.pages == [(1, "# recognized text\n\n中文文本")]
    assert document.ocr_used is True
    assert calls["load"] == {"threads": 2, "mode": "auto"}
    assert calls["convert"] == (str(source.resolve()), extraction.MAX_DOCUMENT_PAGES)


def test_image_ocr_prefers_reading_order_text_over_unneeded_markdown_tables(tmp_path: Path, monkeypatch):
    import sys
    from types import SimpleNamespace

    import runtime.extraction as extraction

    source = tmp_path / "screenshot.png"
    source.write_bytes(b"mock image bytes")

    class OcrPage:
        text = "Account overview\nBalance: 250\nStatus: Active"
        markdown = "<table><tr><td>Account overview</td><td>Balance: 250</td></tr></table>"
        source = "ocr"

    class Converter:
        def convert(self, _path, max_pages):
            assert max_pages == extraction.MAX_DOCUMENT_PAGES
            return [(1, OcrPage())]

    monkeypatch.setitem(sys.modules, "indra_ocr", SimpleNamespace(load=lambda **_kwargs: Converter()))

    result = extraction.extract_document(source, use_ocr=True)

    assert result.pages == [(1, "Account overview\nBalance: 250\nStatus: Active")]
    assert "<table>" not in result.text
    assert result.ocr_used is True


def test_same_document_job_cannot_be_processed_concurrently(tmp_path: Path):
    import threading

    from runtime.documents import create_document_job, process_document_job

    source = tmp_path / "notes.txt"
    source.write_text("A useful concept.", encoding="utf-8")
    job_dir = create_document_job(source, ["summary"], False, tmp_path / "document_outputs")
    provider_started = threading.Event()
    release_provider = threading.Event()
    worker_errors: list[Exception] = []

    def slow_provider(_prompt: str) -> str:
        provider_started.set()
        if not release_provider.wait(timeout=3):
            raise TimeoutError("Test provider was not released.")
        return json.dumps({"summary": "Completed summary."})

    def run_job() -> None:
        try:
            process_document_job(job_dir, slow_provider)
        except Exception as exc:
            worker_errors.append(exc)

    worker = threading.Thread(target=run_job)
    worker.start()
    assert provider_started.wait(timeout=2)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            process_document_job(job_dir, lambda _prompt: json.dumps({"summary": "Second run."}))
    finally:
        release_provider.set()
        worker.join(timeout=3)
    assert not worker.is_alive()
    assert worker_errors == []


def test_malformed_ai_response_leaves_a_recoverable_document_job(tmp_path: Path):
    from runtime.documents import (
        create_document_job,
        list_resumable_document_jobs,
        load_document_job,
        process_document_job,
    )

    source = tmp_path / "notes.txt"
    source.write_text("Definitions need accurate sources.", encoding="utf-8")
    job_dir = create_document_job(source, ["definitions"], False, tmp_path / "document_outputs")
    with pytest.raises(RuntimeError, match="malformed output"):
        process_document_job(job_dir, lambda _prompt: "this is not JSON")
    saved = load_document_job(job_dir)
    assert saved["status"] == "failed"
    assert saved["pages"] == [[1, "Definitions need accurate sources."]]
    assert any(Path(job["job_dir"]) == job_dir for job in list_resumable_document_jobs(tmp_path / "document_outputs"))


def test_half_an_emoji_in_an_ai_reply_does_not_stop_the_job(tmp_path: Path):
    from runtime.documents import create_document_job, process_document_job

    source = tmp_path / "notes.txt"
    source.write_text("Some notes.", encoding="utf-8")
    job_dir = create_document_job(source, ["summary"], False, tmp_path / "outputs")

    process_document_job(job_dir, lambda _prompt: json.dumps({"summary": "Good \ud83d work"}))

    assert (job_dir / "02_AI_Results" / "summary.md").read_text(encoding="utf-8") == "Good ? work"


def test_pdf_extraction_detects_and_preserves_tables():
    source = Path(__file__).parent / "fixtures" / "structured_table.pdf"
    document = extract_document(source)
    text = document.text
    assert "Quarterly revenue report" in text
    assert "| Product | Revenue | Year |" in text
    assert "| Alpha | 1,200 | 2025 |" in text
    assert "End of report." in text
    assert any("tables were detected" in warning for warning in document.warnings)


def test_borderless_pdf_table_detection_keeps_rows_and_values():
    source = Path(__file__).parent / "fixtures" / "borderless_table.pdf"
    document = extract_document(source)
    text = document.text
    assert "Products by year" in text
    assert "| Product | Revenue | Year |" in text
    assert "| Alpha | 1,200 | 2025 |" in text
    assert "| Beta | 2,350 | 2026 |" in text
    assert "Figures are illustrative." in text
    assert any("tables were detected" in warning for warning in document.warnings)


def test_pdf_paragraphs_are_not_read_as_a_table():
    source = Path(__file__).parent / "fixtures" / "prose.pdf"
    document = extract_document(source)
    assert "|" not in document.text
    assert "The library opened in the spring of 1931 after a long argument" in document.text
    assert document.warnings == []


def test_local_ocr_output_uses_markdown_extension_for_table_layout(tmp_path: Path):
    from runtime.documents import create_document_job, process_document_job
    from runtime.extraction import ExtractedDocument

    source = tmp_path / "scan.png"
    source.write_bytes(b"mock image")
    job_dir = create_document_job(source, ["verbatim"], True, tmp_path / "outputs")

    def fake_extract(path: Path, *, use_ocr: bool = False) -> ExtractedDocument:
        assert use_ocr is True
        return ExtractedDocument(
            path,
            [(1, "<table><tr><td>项目</td><td>12</td></tr></table>")],
            ocr_used=True,
        )

    process_document_job(job_dir, None, extract_fn=fake_extract)
    assert (job_dir / "01_Extracted_Text" / "extracted_text.md").is_file()
    saved_text = (job_dir / "01_Extracted_Text" / "extracted_text.md").read_text(encoding="utf-8")
    assert "<td>12</td>" in saved_text
    assert "项目" in saved_text


def test_pdf_table_extraction_writes_markdown_and_keeps_surrounding_text(tmp_path: Path):
    from runtime.documents import create_document_job, process_document_job

    source = Path(__file__).parent / "fixtures" / "structured_table.pdf"
    job_dir = create_document_job(source, ["verbatim"], False, tmp_path / "document_outputs")
    process_document_job(job_dir, None)

    output = job_dir / "01_Extracted_Text" / "extracted_text.md"
    assert output.is_file()
    text = output.read_text(encoding="utf-8")
    assert "| Product | Revenue | Year |" in text
    assert "| Alpha | 1,200 | 2025 |" in text
    assert "End of report." in text




def test_docx_keeps_heading_emphasis_paragraph_order_and_table(tmp_path: Path):
    from docx import Document

    source = tmp_path / "report.docx"
    document = Document()
    document.add_heading("Quarterly report", level=1)
    paragraph = document.add_paragraph("Revenue increased; ")
    paragraph.add_run("important figure").bold = True
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Product"
    table.rows[0].cells[1].text = "Revenue"
    row = table.add_row().cells
    row[0].text, row[1].text = "Alpha", "1200"
    document.add_paragraph("End of report.")
    document.save(source)

    extracted = extract_document(source)
    text = extracted.text

    assert "# Quarterly report" in text
    assert "**important figure**" in text
    assert "| Product | Revenue |" in text
    assert "| Alpha | 1200 |" in text
    assert text.index("| Alpha | 1200 |") < text.index("End of report.")
    assert "[Page 1]" not in text


def test_docx_keeps_text_in_links_fields_insertions_and_text_boxes(tmp_path: Path):
    from docx import Document
    from docx.oxml import parse_xml

    def wrapped(xml: str):
        namespaces = (
            'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
        )
        return parse_xml(xml.replace(">", f" {namespaces}>", 1))

    def run(text: str) -> str:
        return f"<w:r><w:t>{text}</w:t></w:r>"

    source = tmp_path / "form.docx"
    document = Document()
    link = document.add_paragraph("Send the form to ")
    link._p.append(wrapped(f"<w:hyperlink>{run('grants@example.com')}</w:hyperlink>"))
    link.add_run(" before 5 May")
    edited = document.add_paragraph("Fee: ")
    edited._p.append(wrapped("<w:del><w:r><w:delText>20</w:delText></w:r></w:del>"))
    edited._p.append(wrapped(f"<w:ins>{run('30')}</w:ins>"))
    edited._p.append(wrapped(f"<w:moveFrom>{run(' moved away')}</w:moveFrom>"))
    field = document.add_paragraph("Name: ")
    field._p.append(wrapped(f"<w:sdt><w:sdtPr/><w:sdtContent>{run('Maria')}</w:sdtContent></w:sdt>"))
    box = f"<w:txbxContent><w:p>{run('Boxed note')}</w:p></w:txbxContent>"
    document.add_paragraph("Beside the box")._p.append(wrapped(
        f"<w:r><mc:AlternateContent><mc:Choice>{box}</mc:Choice>"
        f"<mc:Fallback>{box}</mc:Fallback></mc:AlternateContent></w:r>"
    ))
    document.save(source)

    assert extract_document(source).text.split("\n\n") == [
        "Send the form to grants@example.com before 5 May",
        "Fee: 30",
        "Name: Maria",
        "Beside the box",
        "Boxed note",
    ]


def test_docx_keeps_nested_tables_and_repeated_headers_once(tmp_path: Path):
    from docx import Document

    source = tmp_path / "report.docx"
    document = Document()
    document.sections[0].header.paragraphs[0].text = "Town library"
    document.sections[0].footer.paragraphs[0].text = "Internal"
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Costs"
    inner = table.cell(0, 1).add_table(rows=1, cols=2)
    inner.cell(0, 0).text, inner.cell(0, 1).text = "Heating", "400"
    second = document.add_section()
    second.header.is_linked_to_previous = False
    second.header.paragraphs[0].text = "Town library"
    document.save(source)

    text = extract_document(source).text

    assert "| Costs | Heating \\| 400 |" in text
    assert text.startswith("Town library") and text.count("Town library") == 1
    assert text.endswith("Internal")


def test_docx_keeps_toolbar_lists_and_joins_split_bold(tmp_path: Path):
    from docx import Document

    source = tmp_path / "lists.docx"
    document = Document()
    # The default template's numId 1 is a bullet list and numId 5 a numbered one.
    for text, num_id in (("Buy paper", 1), ("Open the file", 5)):
        paragraph = document.add_paragraph(text, style="List Paragraph")
        numbering = paragraph._p.get_or_add_pPr().get_or_add_numPr()
        numbering.get_or_add_ilvl().val = 0
        numbering.get_or_add_numId().val = num_id
    paragraph = document.add_paragraph()
    for part in ("Rev", "enue "):
        paragraph.add_run(part).bold = True
    paragraph.add_run("grew")
    document.save(source)

    assert extract_document(source).text.split("\n\n") == ["- Buy paper", "1. Open the file", "**Revenue** grew"]


def test_csv_keeps_zero_and_quoted_multiline_cells(tmp_path: Path):
    source = tmp_path / "values.csv"
    source.write_text('Name,Amount,Notes\r\nItem,0,"line one\nline two"\r\n', encoding="utf-8")

    text = extract_document(source).text

    assert "| Item | 0 | line one<br>line two |" in text


def test_xlsx_keeps_sheet_names_zero_values_and_cell_rows(tmp_path: Path):
    from openpyxl import Workbook

    source = tmp_path / "figures.xlsx"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Annual figures"
    worksheet.append(["Item", "Amount"])
    worksheet.append(["Unassigned", 0])
    workbook.save(source)
    workbook.close()

    extracted = extract_document(source)
    text = extracted.text

    assert "## Worksheet: Annual figures" in text
    assert "| Item | Amount |" in text
    assert "| Unassigned | 0 |" in text
    assert any("Excel cell values" in warning for warning in extracted.warnings)


def test_xlsx_counts_only_cells_with_values_and_warns_about_charts(tmp_path: Path):
    from zipfile import ZipFile

    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Font

    source = tmp_path / "figures.xlsx"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["Item", "Amount"])
    worksheet.append(["Paper", 4])
    worksheet.cell(row=9000, column=200).font = Font(bold=True)
    chart = BarChart()
    chart.add_data(Reference(worksheet, min_col=2, min_row=1, max_row=2))
    worksheet.add_chart(chart, "D4")
    workbook.save(source)
    # Some programs save a sheet without its size.
    unsized = tmp_path / "unsized.xlsx"
    with ZipFile(source) as original, ZipFile(unsized, "w") as copy:
        for name in original.namelist():
            data = original.read(name)
            if name == "xl/worksheets/sheet1.xml":
                data = re.sub(rb"<dimension[^>]*/>", b"", data)
            copy.writestr(name, data)

    for path in (source, unsized):
        document = extract_document(path)
        assert "| Item | Amount |\n| --- | --- |\n| Paper | 4 |" in document.text
        assert any("contains charts" in warning for warning in document.warnings)


def test_xlsx_with_values_past_the_row_limit_is_refused(tmp_path: Path):
    from openpyxl import Workbook

    source = tmp_path / "long.xlsx"
    workbook = Workbook()
    workbook.active.cell(row=5001, column=1, value="too far")
    workbook.save(source)

    with pytest.raises(ValueError, match="extraction limit"):
        extract_document(source)
