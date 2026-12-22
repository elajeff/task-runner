"""Document jobs: checkpoints, output files and resume."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from filelock import FileLock, Timeout

from runtime.extraction import ExtractedDocument, extract_document
from runtime.generation import _generate_section, _split_sections


# Document jobs keep their checkpoint beside the outputs so they can be resumed after
# a normal error or application restart without a second database subsystem.
DOCUMENT_STATE_FILENAME = ".task-runner-document.json"
DOCUMENT_STATE_VERSION = 1
OUTPUT_FILENAMES = {
    "summary": "02_AI_Results/summary.md",
    "notes": "02_AI_Results/detailed_notes.md",
    "definitions": "02_AI_Results/key_definitions.md",
    "questions": "02_AI_Results/questions_and_answers.md",
    "verbatim": "01_Extracted_Text/extracted_text.md",
    "processing_notes": "03_Processing_Notes/processing_notes.md",
}
DOCUMENT_OUTPUT_LABELS = {
    "summary": "Summary",
    "notes": "Detailed notes",
    "definitions": "Key definitions",
    "questions": "Questions & answers",
    "verbatim": "Extract text",
}


def _write_json_atomically(path: Path, value: dict) -> None:
    """Replace a JSON checkpoint atomically so a crash cannot leave half a file."""
    temporary = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _save_document_state(job_dir: Path, state: dict) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    _write_json_atomically(job_dir / DOCUMENT_STATE_FILENAME, state)


def load_document_job(job_dir: Path) -> dict:
    """Read and minimally validate a saved document-job checkpoint."""
    job_dir = Path(job_dir).expanduser().resolve()
    try:
        state = json.loads((job_dir / DOCUMENT_STATE_FILENAME).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError("This folder does not contain a saved task runner document job.") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"The saved document checkpoint could not be read: {exc}") from exc
    if not isinstance(state, dict) or state.get("version") != DOCUMENT_STATE_VERSION:
        raise ValueError("The saved document checkpoint has an unsupported format.")
    if not isinstance(state.get("selected"), list) or not isinstance(state.get("source"), str):
        raise ValueError("The saved document checkpoint is missing its source or output selection.")
    return state


def create_document_job(source: Path, selected: list[str], use_ocr: bool, output_root: Path) -> Path:
    """Create a uniquely named document folder and save its initial checkpoint."""
    source = Path(source).expanduser().resolve()
    if not source.is_file():
        raise ValueError("The selected document does not exist or is not a file.")
    allowed = set(DOCUMENT_OUTPUT_LABELS)
    if not selected or len(set(selected)) != len(selected) or set(selected) - allowed:
        raise ValueError("Select at least one supported output.")
    stat = source.stat()
    safe_stem = re.sub(r"[^\w.-]+", "_", source.stem).strip("._-") or "document"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = Path(output_root).expanduser().resolve() / f"{safe_stem}_{stamp}"
    job_dir = base
    suffix = 2
    while job_dir.exists():
        job_dir = Path(f"{base}_{suffix}")
        suffix += 1
    job_dir.mkdir(parents=True, exist_ok=False)
    now = datetime.now(timezone.utc).isoformat()
    state = {
        "version": DOCUMENT_STATE_VERSION,
        "source": str(source),
        "source_size": stat.st_size,
        "source_mtime_ns": stat.st_mtime_ns,
        "selected": selected,
        "use_ocr": bool(use_ocr),
        "status": "pending",
        "stage": "created",
        "last_completed_step": "Document job created; no document processing has started.",
        "pages": None,
        "ocr_used": False,
        "extraction_warnings": [],
        "completed_sections": {},
        "written_outputs": [],
        "error": None,
        "created_at": now,
        "updated_at": now,
    }
    _save_document_state(job_dir, state)
    return job_dir


def list_resumable_document_jobs(output_root: Path) -> list[dict]:
    """List saved document jobs that did not reach the completed state."""
    output_root = Path(output_root).expanduser().resolve()
    if not output_root.is_dir():
        return []
    jobs: list[dict] = []
    for job_dir in output_root.iterdir():
        if not (job_dir / DOCUMENT_STATE_FILENAME).is_file():
            continue
        try:
            state = load_document_job(job_dir)
        except ValueError:
            continue
        if state.get("status") != "completed":
            state["job_dir"] = str(job_dir)
            jobs.append(state)
    return sorted(jobs, key=lambda item: item.get("updated_at", ""), reverse=True)


def _write_job_output(job_dir: Path, filename: str, content: str) -> None:
    """Write one result file atomically. Rewriting on resume is safe and deterministic."""
    target = job_dir / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)


def process_document_job(
    job_dir: Path,
    generate_json: Callable[[str], str] | None,
    progress: Callable[[str], None] | None = None,
    *,
    extract_fn: Callable[..., ExtractedDocument] = extract_document,
) -> Path:
    """Run or resume a document job, preventing two GUI instances from processing it at once."""
    job_dir = Path(job_dir).expanduser().resolve()
    lock = FileLock(str(job_dir / ".task-runner-document.lock"), timeout=0)
    try:
        with lock:
            return _process_document_job_locked(job_dir, generate_json, progress, extract_fn=extract_fn)
    except Timeout as exc:
        raise RuntimeError("This document job is already running in another task runner window or process.") from exc


def _process_document_job_locked(
    job_dir: Path,
    generate_json: Callable[[str], str] | None,
    progress: Callable[[str], None] | None = None,
    *,
    extract_fn: Callable[..., ExtractedDocument] = extract_document,
) -> Path:
    """Checkpoint extraction, each completed AI section, and each output file."""
    job_dir = Path(job_dir).expanduser().resolve()
    state = load_document_job(job_dir)
    if state.get("status") == "completed":
        return job_dir
    selected = state["selected"]
    ai_selected = [key for key in selected if key != "verbatim"]
    if ai_selected and generate_json is None:
        raise ValueError("An AI provider is required for the selected outputs.")

    state["status"] = "running"
    state["error"] = None
    state["stage"] = state.get("stage") or "created"
    _save_document_state(job_dir, state)

    try:
        if state.get("pages") is None:
            source = Path(state["source"])
            if not source.is_file():
                raise ValueError(
                    "The original document is no longer available. "
                    "Select it again and start a new document job."
                )
            source_stat = source.stat()
            source_changed = (
                source_stat.st_size != state.get("source_size")
                or source_stat.st_mtime_ns != state.get("source_mtime_ns")
            )
            if source_changed:
                raise ValueError(
                    "The source document changed after this job was created. "
                    "Start a new document job to process the updated file."
                )
            state["stage"] = "extracting"
            state["last_completed_step"] = "Document job saved; text extraction is pending or in progress."
            _save_document_state(job_dir, state)
            if progress:
                progress("Extracting document text…")
            document = extract_fn(source, use_ocr=bool(state.get("use_ocr")))
            state["pages"] = [[int(number), str(text)] for number, text in document.pages]
            state["ocr_used"] = bool(document.ocr_used)
            state["extraction_warnings"] = list(document.warnings or [])
            state["stage"] = "extracted"
            state["last_completed_step"] = f"Extracted text from {len(document.pages)} page(s)."
            _save_document_state(job_dir, state)
        else:
            document = ExtractedDocument(
                Path(state["source"]),
                [(int(number), str(text)) for number, text in state["pages"]],
                bool(state.get("ocr_used")),
                list(state.get("extraction_warnings", [])),
            )

        sections = _split_sections(
            document.pages, page_labels=Path(state["source"]).suffix.lower() == ".pdf"
        ) if ai_selected else []
        completed_sections = state.setdefault("completed_sections", {})
        collected: dict[str, list[str]] = {key: [] for key in ai_selected}
        for index, section in enumerate(sections, start=1):
            # Keyed by the text, so a result is never reused for a section that was
            # split differently when the job started.
            section_key = hashlib.sha256(section.encode("utf-8")).hexdigest()
            cached = completed_sections.get(section_key)
            if cached is not None:
                if any(not isinstance(cached.get(key), str) for key in ai_selected):
                    raise ValueError(
                        f"Saved checkpoint for section {index} is incomplete. "
                        "Start a new document job to avoid mixing results."
                    )
                result = {key: cached[key] for key in ai_selected}
            else:
                state["stage"] = "generating"
                state["current_section"] = index
                _save_document_state(job_dir, state)
                if progress:
                    progress(f"Generating AI output for section {index} of {len(sections)}…")
                result = _generate_section(
                    section, ai_selected, generate_json, index, len(sections)
                )  # type: ignore[arg-type]
                completed_sections[section_key] = result
                state["last_completed_step"] = f"Generated selected AI outputs for section {index} of {len(sections)}."
                state["current_section"] = None
                _save_document_state(job_dir, state)
            for key in ai_selected:
                collected[key].append(result[key])

        outputs: dict[str, str] = {}
        if "verbatim" in selected:
            outputs["verbatim"] = document.text
        for key, parts in collected.items():
            outputs[key] = "\n\n".join(parts)
        processing_notes: list[str] = []
        if document.ocr_used:
            processing_notes.append(
                "Local OCR was used to read this document. OCR can misread names, numbers, punctuation, "
                "tables and formatting. Check the extracted text and any generated outputs against the original."
            )
        processing_notes.extend(document.warnings or [])
        if processing_notes:
            outputs["processing_notes"] = "## Processing notes\n\n" + "\n\n".join(processing_notes) + "\n"

        state["stage"] = "writing outputs"
        _save_document_state(job_dir, state)
        if progress:
            progress("Saving selected outputs…")
        for key, content in outputs.items():
            filename = OUTPUT_FILENAMES[key]
            _write_job_output(job_dir, filename, content)
            written = set(state.get("written_outputs", []))
            written.add(filename)
            state["written_outputs"] = sorted(written)
            state["last_completed_step"] = f"Saved {filename}."
            _save_document_state(job_dir, state)

        state["status"] = "completed"
        state["stage"] = "completed"
        state["last_completed_step"] = f"Saved {len(outputs)} output file(s)."
        state["current_section"] = None
        state["completed_at"] = datetime.now(timezone.utc).isoformat()
        _save_document_state(job_dir, state)
        if progress:
            progress("Document outputs saved.")
        return job_dir
    except Exception as exc:
        state["status"] = "failed"
        state["error"] = f"{type(exc).__name__}: {exc}"[:2000]
        state["last_completed_step"] = state.get("last_completed_step") or (
            "The document job stopped before completing extraction or generation."
        )
        _save_document_state(job_dir, state)
        raise
