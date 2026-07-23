"""PDF extraction, rendering, OCR fallback, and immutable locator replay."""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from .contracts import BlockType, PDFLocator, ParsedBlock
from .html_blocks import ReplayResult, normalize_text, sha256_text


PARSER_NAME = "eag-pdfplumber"
PARSER_VERSION = "0.1.0"
DEFAULT_OCR_LANGUAGE = "eng+chi_sim"


class PDFExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class PDFPageSummary:
    page_number: int
    native_character_count: int
    native_line_count: int
    table_row_count: int
    ocr_character_count: int
    ocr_line_count: int
    extraction_method: Literal["native", "ocr", "unusable"]
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class PDFExtractionResult:
    blocks: tuple[ParsedBlock, ...]
    pages: tuple[PDFPageSummary, ...]
    page_count: int
    native_page_count: int
    ocr_page_count: int
    unusable_page_count: int
    table_row_count: int
    normalized_character_count: int
    warnings: tuple[str, ...]

    @property
    def evidence_usable(self) -> bool:
        return bool(self.blocks) and self.unusable_page_count == 0


@dataclass(frozen=True, slots=True)
class _ExtractedItem:
    text: str
    bbox: tuple[float, float, float, float]
    method: Literal["native_text", "native_table", "ocr"]
    item_index: int
    table_index: int | None = None
    row_index: int | None = None
    coordinate_space: Literal["pdf_points", "render_pixels"] = "pdf_points"
    engine: str = "pdfplumber"
    engine_version: str = "unknown"
    ocr_language: str | None = None


def _load_pdf_dependencies() -> tuple[Any, Any]:
    try:
        import pdfplumber
        import pypdf
    except ImportError as error:
        raise PDFExtractionError(
            "pdf_dependency_unavailable",
            "install the 'pdf' optional dependency to parse PDF files",
        ) from error
    return pdfplumber, pypdf


def _artifact_sha256(raw_pdf: bytes) -> str:
    return hashlib.sha256(raw_pdf).hexdigest()


def _context(text: str, limit: int = 48) -> tuple[str, str]:
    if len(text) <= limit * 2:
        return "", ""
    return text[:limit], text[-limit:]


def _bbox(values: Iterable[float]) -> tuple[float, float, float, float]:
    result = tuple(round(float(value), 3) for value in values)
    if len(result) != 4:
        raise ValueError("a PDF bounding box must contain four coordinates")
    return result  # type: ignore[return-value]


def _native_text_items(page: Any, pdfplumber_version: str) -> list[_ExtractedItem]:
    try:
        lines = page.extract_text_lines(strip=True, return_chars=False) or []
    except (AttributeError, TypeError):
        lines = []
    items: list[_ExtractedItem] = []
    for line in lines:
        text = normalize_text(str(line.get("text", "")))
        if len(text) < 2:
            continue
        items.append(
            _ExtractedItem(
                text=text,
                bbox=_bbox((line["x0"], line["top"], line["x1"], line["bottom"])),
                method="native_text",
                item_index=len(items),
                engine_version=pdfplumber_version,
            )
        )
    if items:
        return items

    # Compatibility path for pdfplumber versions without extract_text_lines.
    words = page.extract_words(use_text_flow=True, keep_blank_chars=False) or []
    for word in words:
        text = normalize_text(str(word.get("text", "")))
        if len(text) < 2:
            continue
        items.append(
            _ExtractedItem(
                text=text,
                bbox=_bbox((word["x0"], word["top"], word["x1"], word["bottom"])),
                method="native_text",
                item_index=len(items),
                engine_version=pdfplumber_version,
            )
        )
    return items


def _native_table_items(page: Any, pdfplumber_version: str) -> list[_ExtractedItem]:
    items: list[_ExtractedItem] = []
    try:
        tables = page.find_tables() or []
    except (AttributeError, TypeError, ValueError):
        return items
    for table_index, table in enumerate(tables):
        try:
            rows = table.extract() or []
        except (TypeError, ValueError):
            continue
        for row_index, row in enumerate(rows):
            cells = [normalize_text(str(cell or "")) for cell in row]
            text = " | ".join(cells).strip(" |")
            if len(text) < 2:
                continue
            items.append(
                _ExtractedItem(
                    text=text,
                    bbox=_bbox(table.bbox),
                    method="native_table",
                    item_index=len(items),
                    table_index=table_index,
                    row_index=row_index,
                    engine_version=pdfplumber_version,
                )
            )
    return items


def _command_path(env_name: str, default: str) -> str | None:
    configured = os.environ.get(env_name)
    if configured:
        return configured
    discovered = shutil.which(default)
    # The Codex desktop runtime exposes Poppler through nested .cmd wrappers.
    # Calling the underlying executable avoids cmd.exe argument-loss around
    # temporary paths while keeping normal Linux/Docker discovery unchanged.
    if discovered and default == "pdftoppm" and Path(discovered).suffix.lower() == ".cmd":
        wrapper = Path(discovered).resolve()
        for parent in wrapper.parents:
            candidate = parent / "native" / "poppler" / "Library" / "bin" / "pdftoppm.exe"
            if candidate.is_file():
                return str(candidate)
    return discovered


def _run_command(executable: str, arguments: list[str], *, timeout: int) -> subprocess.CompletedProcess[bytes]:
    command = [executable, *arguments]
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", executable, *arguments]
    try:
        return subprocess.run(command, capture_output=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PDFExtractionError("document_tool_failed", f"failed to execute {executable}: {error}") from error


def render_pdf_page(raw_pdf: bytes, page_number: int, *, dpi: int = 160) -> bytes:
    """Render one 1-based PDF page to PNG using Poppler."""

    executable = _command_path("TR_PDFTOPPM_EXECUTABLE", "pdftoppm")
    if executable is None:
        raise PDFExtractionError("pdf_renderer_unavailable", "pdftoppm is not installed")
    with tempfile.TemporaryDirectory(prefix="eag-pdf-render-") as directory:
        root = Path(directory)
        source = root / "source.pdf"
        output = root / "page"
        source.write_bytes(raw_pdf)
        process = _run_command(
            executable,
            [
                "-f",
                str(page_number),
                "-l",
                str(page_number),
                "-singlefile",
                "-png",
                "-r",
                str(dpi),
                str(source),
                str(output),
            ],
            timeout=90,
        )
        target = output.with_suffix(".png")
        if process.returncode or not target.is_file():
            message = process.stderr.decode("utf-8", errors="replace").strip()
            raise PDFExtractionError("pdf_render_failed", message or f"pdftoppm exited {process.returncode}")
        return target.read_bytes()


def parse_tesseract_tsv(tsv: bytes | str, *, engine_version: str, language: str) -> list[_ExtractedItem]:
    text = tsv.decode("utf-8", errors="replace") if isinstance(tsv, bytes) else tsv
    groups: dict[tuple[int, int, int, int], list[dict[str, str]]] = {}
    for row in csv.DictReader(io.StringIO(text), delimiter="\t"):
        value = normalize_text(row.get("text", ""))
        try:
            confidence = float(row.get("conf", "-1"))
        except ValueError:
            confidence = -1
        if not value or confidence < 0:
            continue
        key = tuple(int(row.get(name, "0")) for name in ("page_num", "block_num", "par_num", "line_num"))
        groups.setdefault(key, []).append(row)
    items: list[_ExtractedItem] = []
    for key in sorted(groups):
        words = sorted(groups[key], key=lambda row: int(row.get("word_num", "0")))
        value = normalize_text(" ".join(row.get("text", "") for row in words))
        if len(value) < 2:
            continue
        left = min(int(row["left"]) for row in words)
        top = min(int(row["top"]) for row in words)
        right = max(int(row["left"]) + int(row["width"]) for row in words)
        bottom = max(int(row["top"]) + int(row["height"]) for row in words)
        items.append(
            _ExtractedItem(
                text=value,
                bbox=_bbox((left, top, right, bottom)),
                method="ocr",
                item_index=len(items),
                coordinate_space="render_pixels",
                engine="tesseract",
                engine_version=engine_version,
                ocr_language=language,
            )
        )
    return items


def _tesseract_version(executable: str) -> str:
    process = _run_command(executable, ["--version"], timeout=15)
    first_line = process.stdout.decode("utf-8", errors="replace").splitlines()
    return first_line[0].strip() if first_line else "unknown"


def _ocr_items(raw_pdf: bytes, page_number: int, *, language: str) -> list[_ExtractedItem]:
    executable = _command_path("TR_TESSERACT_EXECUTABLE", "tesseract")
    if executable is None:
        raise PDFExtractionError("ocr_unavailable", "tesseract is not installed")
    png = render_pdf_page(raw_pdf, page_number, dpi=220)
    with tempfile.TemporaryDirectory(prefix="eag-pdf-ocr-") as directory:
        image = Path(directory) / "page.png"
        image.write_bytes(png)
        process = _run_command(executable, [str(image), "stdout", "-l", language, "tsv"], timeout=120)
    if process.returncode:
        message = process.stderr.decode("utf-8", errors="replace").strip()
        if "Failed loading language" in message or "Error opening data file" in message:
            raise PDFExtractionError("ocr_language_unavailable", message)
        raise PDFExtractionError("ocr_failed", message or f"tesseract exited {process.returncode}")
    return parse_tesseract_tsv(
        process.stdout,
        engine_version=_tesseract_version(executable),
        language=language,
    )


class _MessageCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


def _validate_pdf(raw_pdf: bytes, *, max_pages: int) -> tuple[int, tuple[str, ...]]:
    if not raw_pdf.startswith(b"%PDF-"):
        raise PDFExtractionError("not_pdf", "document does not start with a PDF signature")
    _, pypdf = _load_pdf_dependencies()
    collector = _MessageCollector()
    logger = logging.getLogger("pypdf")
    logger.addHandler(collector)
    try:
        reader = pypdf.PdfReader(io.BytesIO(raw_pdf), strict=False)
        if reader.is_encrypted:
            try:
                unlocked = reader.decrypt("")
            except Exception as error:  # pypdf exposes several backend exceptions
                raise PDFExtractionError("pdf_encrypted", "PDF requires a password") from error
            if not unlocked:
                raise PDFExtractionError("pdf_encrypted", "PDF requires a password")
        page_count = len(reader.pages)
    except PDFExtractionError:
        raise
    except Exception as error:
        raise PDFExtractionError("pdf_invalid", str(error)) from error
    finally:
        logger.removeHandler(collector)
    if page_count < 1:
        raise PDFExtractionError("pdf_empty", "PDF contains no pages")
    if page_count > max_pages:
        raise PDFExtractionError("pdf_page_limit", f"PDF has {page_count} pages; limit is {max_pages}")
    return page_count, tuple(collector.messages)


def _make_block(
    *,
    item: _ExtractedItem,
    page_number: int,
    source_id: str,
    artifact_id: UUID,
    artifact_sha256: str,
    sequence: int,
) -> ParsedBlock:
    prefix, suffix = _context(item.text)
    text_hash = sha256_text(item.text)
    identity = (
        f"{source_id}|{artifact_sha256}|{page_number}|{item.method}|"
        f"{item.table_index}|{item.row_index}|{item.item_index}|{text_hash}"
    )
    return ParsedBlock(
        id=uuid5(NAMESPACE_URL, identity),
        source_id=source_id,
        artifact_id=artifact_id,
        parser=PARSER_NAME,
        parser_version=PARSER_VERSION,
        block_type=BlockType.TABLE_ROW if item.method == "native_table" else BlockType.PARAGRAPH,
        text=item.text,
        normalized_text=item.text,
        text_sha256=text_hash,
        sequence=sequence,
        locator=PDFLocator(
            artifact_sha256=artifact_sha256,
            page_number=page_number,
            bbox=item.bbox,
            coordinate_space=item.coordinate_space,
            extraction_method=item.method,
            item_index=item.item_index,
            table_index=item.table_index,
            row_index=item.row_index,
            exact_quote=item.text,
            prefix=prefix,
            suffix=suffix,
            engine=item.engine,
            engine_version=item.engine_version,
            ocr_language=item.ocr_language,
        ),
    )


def extract_pdf_blocks(
    raw_pdf: bytes,
    *,
    source_id: str,
    artifact_id: UUID,
    enable_ocr: bool = True,
    ocr_language: str = DEFAULT_OCR_LANGUAGE,
    minimum_native_characters: int = 40,
    max_pages: int = 500,
    progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> PDFExtractionResult:
    """Extract page lines and table rows, falling back to OCR per sparse page."""

    page_count, parser_warnings = _validate_pdf(raw_pdf, max_pages=max_pages)
    if progress_callback is not None:
        progress_callback("pdf_validation_completed", {"page_count": page_count})
    pdfplumber, _ = _load_pdf_dependencies()
    digest = _artifact_sha256(raw_pdf)
    blocks: list[ParsedBlock] = []
    summaries: list[PDFPageSummary] = []
    try:
        document = pdfplumber.open(io.BytesIO(raw_pdf))
    except Exception as error:
        raise PDFExtractionError("pdf_open_failed", str(error)) from error
    with document:
        for page_number, page in enumerate(document.pages, start=1):
            if should_cancel is not None and should_cancel():
                raise PDFExtractionError(
                    "extraction_cancelled",
                    f"PDF extraction cancelled before page {page_number}",
                )
            if progress_callback is not None:
                progress_callback(
                    "pdf_page_started",
                    {"page_number": page_number, "page_count": page_count},
                )
            native_lines = _native_text_items(page, pdfplumber.__version__)
            table_rows = _native_table_items(page, pdfplumber.__version__)
            native_characters = sum(len(item.text) for item in native_lines) + sum(
                len(item.text) for item in table_rows
            )
            chosen: list[_ExtractedItem]
            method: Literal["native", "ocr", "unusable"]
            error_code: str | None = None
            ocr_items: list[_ExtractedItem] = []
            if native_characters >= minimum_native_characters:
                chosen = [*native_lines, *table_rows]
                method = "native"
            elif enable_ocr:
                if should_cancel is not None and should_cancel():
                    raise PDFExtractionError(
                        "extraction_cancelled",
                        f"PDF extraction cancelled before OCR page {page_number}",
                    )
                try:
                    ocr_items = _ocr_items(raw_pdf, page_number, language=ocr_language)
                except PDFExtractionError as error:
                    chosen = []
                    method = "unusable"
                    error_code = error.code
                else:
                    chosen = ocr_items
                    method = "ocr" if ocr_items else "unusable"
                    error_code = None if ocr_items else "ocr_no_text"
            else:
                chosen = []
                method = "unusable"
                error_code = "ocr_disabled"
            for item in chosen:
                blocks.append(
                    _make_block(
                        item=item,
                        page_number=page_number,
                        source_id=source_id,
                        artifact_id=artifact_id,
                        artifact_sha256=digest,
                        sequence=len(blocks),
                    )
                )
            summaries.append(
                PDFPageSummary(
                    page_number=page_number,
                    native_character_count=native_characters,
                    native_line_count=len(native_lines),
                    table_row_count=len(table_rows),
                    ocr_character_count=sum(len(item.text) for item in ocr_items),
                    ocr_line_count=len(ocr_items),
                    extraction_method=method,
                    error_code=error_code,
                )
            )
            if progress_callback is not None:
                progress_callback(
                    "pdf_page_completed",
                    {
                        "page_number": page_number,
                        "page_count": page_count,
                        "extraction_method": method,
                        "block_count": len(blocks),
                    },
                )
    return PDFExtractionResult(
        blocks=tuple(blocks),
        pages=tuple(summaries),
        page_count=page_count,
        native_page_count=sum(page.extraction_method == "native" for page in summaries),
        ocr_page_count=sum(page.extraction_method == "ocr" for page in summaries),
        unusable_page_count=sum(page.extraction_method == "unusable" for page in summaries),
        table_row_count=sum(page.table_row_count for page in summaries),
        normalized_character_count=sum(len(block.normalized_text) for block in blocks),
        warnings=parser_warnings,
    )


def _reextract_locator_item(raw_pdf: bytes, locator: PDFLocator) -> _ExtractedItem | None:
    pdfplumber, _ = _load_pdf_dependencies()
    if locator.extraction_method == "ocr":
        items = _ocr_items(
            raw_pdf,
            locator.page_number,
            language=locator.ocr_language or DEFAULT_OCR_LANGUAGE,
        )
    else:
        with pdfplumber.open(io.BytesIO(raw_pdf)) as document:
            if locator.page_number > len(document.pages):
                return None
            page = document.pages[locator.page_number - 1]
            if locator.extraction_method == "native_table":
                items = _native_table_items(page, pdfplumber.__version__)
            else:
                items = _native_text_items(page, pdfplumber.__version__)
    for item in items:
        if locator.extraction_method == "native_table":
            if item.table_index == locator.table_index and item.row_index == locator.row_index:
                return item
        elif item.item_index == locator.item_index:
            return item
    return None


def _match_cached_item(items: list[_ExtractedItem], locator: PDFLocator) -> _ExtractedItem | None:
    for item in items:
        if locator.extraction_method == "native_table":
            if item.table_index == locator.table_index and item.row_index == locator.row_index:
                return item
        elif item.item_index == locator.item_index:
            return item
    return None


def replay_pdf_locators(
    raw_pdf: bytes,
    locators: Iterable[PDFLocator],
    *,
    progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> list[ReplayResult]:
    """Replay a complete PDF block set with one document open and one OCR pass per page."""

    ordered = list(locators)
    digest = _artifact_sha256(raw_pdf)
    if any(locator.artifact_sha256 != digest for locator in ordered):
        return [
            ReplayResult(False, "artifact_hash_mismatch")
            if locator.artifact_sha256 != digest
            else ReplayResult(False, "batch_contains_hash_mismatch")
            for locator in ordered
        ]
    cache: dict[tuple[int, str], list[_ExtractedItem]] = {}
    errors: dict[tuple[int, str], str] = {}
    native_keys = {
        (locator.page_number, locator.extraction_method)
        for locator in ordered
        if locator.extraction_method != "ocr"
    }
    if native_keys:
        try:
            pdfplumber, _ = _load_pdf_dependencies()
            with pdfplumber.open(io.BytesIO(raw_pdf)) as document:
                for page_number, method in sorted(native_keys):
                    if should_cancel is not None and should_cancel():
                        raise PDFExtractionError("extraction_cancelled", "PDF replay cancelled")
                    if page_number > len(document.pages):
                        errors[(page_number, method)] = "pdf_page_not_found"
                        continue
                    page = document.pages[page_number - 1]
                    if method == "native_table":
                        cache[(page_number, method)] = _native_table_items(page, pdfplumber.__version__)
                    else:
                        cache[(page_number, method)] = _native_text_items(page, pdfplumber.__version__)
                    if progress_callback is not None:
                        progress_callback(
                            "pdf_replay_page_completed",
                            {"page_number": page_number, "extraction_method": method},
                        )
        except PDFExtractionError as error:
            if error.code == "extraction_cancelled":
                raise
            for key in native_keys:
                errors[key] = error.code
        except Exception:
            for key in native_keys:
                errors[key] = "pdf_replay_failed"
    ocr_by_page: dict[int, str] = {}
    for locator in ordered:
        if locator.extraction_method == "ocr":
            ocr_by_page.setdefault(locator.page_number, locator.ocr_language or DEFAULT_OCR_LANGUAGE)
    for page_number, language in ocr_by_page.items():
        if should_cancel is not None and should_cancel():
            raise PDFExtractionError("extraction_cancelled", "PDF OCR replay cancelled")
        key = (page_number, "ocr")
        try:
            cache[key] = _ocr_items(raw_pdf, page_number, language=language)
        except PDFExtractionError as error:
            if error.code == "extraction_cancelled":
                raise
            errors[key] = error.code
        if progress_callback is not None:
            progress_callback(
                "pdf_replay_page_completed",
                {"page_number": page_number, "extraction_method": "ocr"},
            )

    results: list[ReplayResult] = []
    for index, locator in enumerate(ordered, start=1):
        if should_cancel is not None and should_cancel():
            raise PDFExtractionError("extraction_cancelled", "PDF locator matching cancelled")
        key = (locator.page_number, locator.extraction_method)
        if key in errors:
            results.append(ReplayResult(False, errors[key]))
            continue
        item = _match_cached_item(cache.get(key, []), locator)
        if item is None:
            results.append(ReplayResult(False, "pdf_item_not_found"))
        elif item.text != locator.exact_quote:
            results.append(ReplayResult(False, "quote_mismatch", item.text))
        else:
            results.append(ReplayResult(True, "matched", item.text))
        if progress_callback is not None and index % 500 == 0:
            progress_callback(
                "pdf_replay_locator_progress",
                {"matched_locator_count": index, "locator_count": len(ordered)},
            )
    return results


def select_pdf_locator_replay_sample(
    blocks: Iterable[ParsedBlock],
    *,
    maximum: int = 64,
) -> list[ParsedBlock]:
    """Choose a deterministic, document-wide locator audit sample.

    Full replay re-runs page and table extraction. Replaying every block in a
    long filing therefore duplicates the entire parse and can monopolize a
    research run. The report gate still replays every block it actually cites;
    this sample is the bounded ingestion audit used before that final gate.
    """

    ordered = list(blocks)
    if maximum < 1:
        raise ValueError("maximum must be at least one")
    if len(ordered) <= maximum:
        return ordered

    selected_indices: set[int] = {0, len(ordered) - 1}
    methods: dict[str, list[int]] = {}
    for index, block in enumerate(ordered):
        methods.setdefault(block.locator.extraction_method, []).append(index)
    for indices in methods.values():
        selected_indices.add(indices[0])
        selected_indices.add(indices[-1])

    remaining = maximum - len(selected_indices)
    if remaining > 0:
        for position in range(remaining):
            index = int(((position + 0.5) * len(ordered)) / remaining)
            selected_indices.add(min(len(ordered) - 1, index))

    if len(selected_indices) < maximum:
        for index in range(len(ordered)):
            selected_indices.add(index)
            if len(selected_indices) == maximum:
                break
    return [ordered[index] for index in sorted(selected_indices)[:maximum]]


def replay_pdf_locator(raw_pdf: bytes, locator: PDFLocator) -> ReplayResult:
    return replay_pdf_locators(raw_pdf, [locator])[0]
