"""
Document Processor
==================
Handles ingestion of regulation documents arriving in the inbox folder.

Supported formats:
  - PDF  → passed directly to Docling
  - DOCX → passed directly to Docling (it handles Word natively)
  - EML  → email body extracted into a text file, then Docling
  - TXT  → passed directly to Docling

After parsing, Docling's HybridChunker splits the document into
semantically coherent chunks ready for ChromaDB ingestion.
"""

import email
import hashlib
import logging
import os
import shutil
from pathlib import Path
from typing import Dict, List, Tuple

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────
# Supported file types
# ─────────────────────────────────────────────────────────────────

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".eml", ".msg", ".txt"}


# ─────────────────────────────────────────────────────────────────
# Deduplication helper
# ─────────────────────────────────────────────────────────────────

def get_file_hash(filepath: str) -> str:
    """Return SHA-256 hex digest of a file (used for deduplication)."""
    sha256 = hashlib.sha256()
    with open(filepath, "rb") as f:
        for block in iter(lambda: f.read(8192), b""):
            sha256.update(block)
    return sha256.hexdigest()


# ─────────────────────────────────────────────────────────────────
# Text conversion (TXT → PDF for Docling)
# ─────────────────────────────────────────────────────────────────

def _convert_txt_to_pdf(filepath: str, output_dir: str) -> str:
    """
    Convert a plain text file to PDF for Docling processing.
    Returns path to the output .pdf file.
    """
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.units import inch
    
    path = Path(filepath)
    output_path = Path(output_dir) / (path.stem + ".pdf")

    # Read text file
    with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
        text_content = f.read()

    # Build PDF
    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=letter,
        topMargin=0.5*inch,
        bottomMargin=0.5*inch,
        leftMargin=0.75*inch,
        rightMargin=0.75*inch,
    )

    styles = getSampleStyleSheet()
    story  = []

    # Split by paragraphs and add to PDF
    paragraphs = text_content.split("\n\n")
    for para in paragraphs:
        para = para.strip()
        if para:
            # Handle section headers (all caps lines)
            if para.isupper() and len(para) < 80:
                story.append(Paragraph(f"<b>{para}</b>", styles["Heading3"]))
            else:
                story.append(Paragraph(para, styles["Normal"]))
            story.append(Spacer(1, 0.1*inch))

    # Build PDF
    doc.build(story)
    logger.info(f"[DocumentProcessor] Converted TXT to PDF → {output_path.name}")
    return str(output_path)


# ─────────────────────────────────────────────────────────────────
# Email conversion (EML → PDF for Docling)
# ─────────────────────────────────────────────────────────────────

def _convert_eml_to_pdf(filepath: str, output_dir: str) -> str:
    """
    Parse an .eml file and convert it to a PDF for Docling processing.
    Preserves email metadata (From, Subject, Date) and body text.
    Returns path to the output .pdf file.
    """
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.units import inch
    
    path = Path(filepath)
    output_path = Path(output_dir) / (path.stem + "_email.pdf")

    with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
        msg = email.message_from_file(f)

    # Extract structured email data
    from_addr  = msg.get("From", "Unknown")
    subject    = msg.get("Subject", "No Subject")
    date_sent  = msg.get("Date", "Unknown Date")

    # Extract email body text
    body_text = ""
    for part in msg.walk():
        content_type = part.get_content_type()
        if content_type == "text/plain":
            payload = part.get_payload(decode=True)
            if payload:
                body_text += payload.decode("utf-8", errors="ignore")

    # Build PDF
    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=letter,
        topMargin=0.5*inch,
        bottomMargin=0.5*inch,
    )

    styles = getSampleStyleSheet()
    story  = []

    # Email header
    story.append(Paragraph(f"<b>From:</b> {from_addr}", styles["Normal"]))
    story.append(Paragraph(f"<b>Subject:</b> {subject}", styles["Normal"]))
    story.append(Paragraph(f"<b>Date:</b> {date_sent}", styles["Normal"]))
    story.append(Spacer(1, 0.2*inch))
    story.append(Paragraph("─" * 60, styles["Normal"]))
    story.append(Spacer(1, 0.2*inch))

    # Email body
    body_paragraphs = body_text.split("\n\n")
    for para in body_paragraphs:
        if para.strip():
            story.append(Paragraph(para.strip(), styles["Normal"]))
            story.append(Spacer(1, 0.1*inch))

    # Build PDF
    doc.build(story)
    logger.info(f"[DocumentProcessor] Converted email to PDF → {output_path.name}")
    return str(output_path)


# ─────────────────────────────────────────────────────────────────
# Prepare file for Docling
# ─────────────────────────────────────────────────────────────────

def prepare_file(filepath: str, scratch_dir: str) -> str:
    """
    Convert/prepare a file so Docling can parse it.
    - TXT → convert to PDF (Docling doesn't support raw TXT)
    - EML → convert to PDF
    - PDF / DOCX → use as-is (Docling handles these natively)
    Returns the path to the file that Docling should parse.
    """
    ext = Path(filepath).suffix.lower()

    if ext == ".txt":
        return _convert_txt_to_pdf(filepath, scratch_dir)
    
    if ext == ".eml":
        return _convert_eml_to_pdf(filepath, scratch_dir)

    # Docling handles PDF, DOCX directly
    return filepath


# ─────────────────────────────────────────────────────────────────
# Docling chunking
# ─────────────────────────────────────────────────────────────────

def chunk_document(filepath: str) -> Tuple[List[str], Dict]:
    """
    Parse and chunk a document using Docling's HybridChunker.

    Returns:
        chunk_texts  — list of text strings, one per chunk
        metadata     — dict with title, source_file, page_count
    """
    from docling.document_converter import DocumentConverter
    from docling.chunking import HybridChunker

    logger.info(f"[DocumentProcessor] Chunking: {Path(filepath).name}")

    converter = DocumentConverter()
    result    = converter.convert(filepath)
    doc       = result.document

    metadata = {
        "title":       getattr(doc, "name", None) or Path(filepath).stem,
        "source_file": filepath,
        "page_count":  len(doc.pages) if hasattr(doc, "pages") else 0,
    }

    # HybridChunker balances semantic coherence with token budget
    chunker     = HybridChunker(max_tokens=300, merge_peers=True)
    raw_chunks  = list(chunker.chunk(doc))
    chunk_texts = [c.text for c in raw_chunks if c.text and c.text.strip()]

    logger.info(
        f"[DocumentProcessor] {metadata['title']} → {len(chunk_texts)} chunks "
        f"({metadata['page_count']} pages)"
    )
    return chunk_texts, metadata
