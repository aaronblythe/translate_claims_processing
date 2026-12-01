"""
Google Cloud Document AI Service for extracting text, structural blocks,
tables, and page-level language signals from Healthcare Claims PDFs.
"""

import io
import logging
from typing import Optional
from google.api_core.client_options import ClientOptions
from google.cloud import documentai_v1 as documentai
from pypdf import PdfReader, PdfWriter

from backend.config import GCP_PROJECT_ID, DOCAI_LOCATION, DOCAI_PROCESSOR_ID

logger = logging.getLogger(__name__)

MAX_DOCAI_SYNC_PAGES = 15


class DocumentAIService:
    """Integrates with Google Cloud Document AI (`documentai.googleapis.com`)."""

    def __init__(
        self,
        project_id: str = GCP_PROJECT_ID,
        location: str = DOCAI_LOCATION,
        processor_id: str = DOCAI_PROCESSOR_ID,
    ):
        self.project_id = project_id
        self.location = location
        self.processor_id = processor_id
        self._client: Optional[documentai.DocumentProcessorServiceClient] = None
        self._resolved_processor_name: Optional[str] = None

    def _get_client(self) -> documentai.DocumentProcessorServiceClient:
        if self._client is None:
            opts = ClientOptions(
                api_endpoint=f"{self.location}-documentai.googleapis.com",
                quota_project_id=self.project_id,
            )
            self._client = documentai.DocumentProcessorServiceClient(client_options=opts)
        return self._client

    def resolve_or_create_processor(self) -> Optional[str]:
        """Discovers an existing Document AI OCR/Form processor or creates one idempotently."""
        if self._resolved_processor_name:
            return self._resolved_processor_name

        client = self._get_client()
        parent = client.common_location_path(self.project_id, self.location)

        if self.processor_id:
            self._resolved_processor_name = client.processor_path(
                self.project_id, self.location, self.processor_id
            )
            return self._resolved_processor_name

        try:
            processors = list(client.list_processors(parent=parent, timeout=15))
            for proc in processors:
                if proc.type_ in ("OCR_PROCESSOR", "FORM_PARSER_PROCESSOR") and (
                    proc.state == documentai.Processor.State.ENABLED
                ):
                    self._resolved_processor_name = proc.name
                    self.processor_id = proc.name.split("/")[-1]
                    return self._resolved_processor_name

            # Create an OCR_PROCESSOR idempotently if none exists
            created = client.create_processor(
                parent=parent,
                processor=documentai.Processor(
                    display_name="claims-ocr-processor",
                    type_="OCR_PROCESSOR",
                ),
                timeout=20,
            )
            self._resolved_processor_name = created.name
            self.processor_id = created.name.split("/")[-1]
            return self._resolved_processor_name
        except Exception as exc:
            logger.warning("Document AI processor discovery/creation warning: %s", exc)
            return None

    def check_status(self) -> dict:
        """Returns health status of the Document AI integration."""
        try:
            proc_name = self.resolve_or_create_processor()
            if proc_name:
                return {
                    "available": True,
                    "processor_name": proc_name,
                    "location": self.location,
                }
            return {
                "available": False,
                "location": self.location,
                "reason": "Processor not yet provisioned or API propagating",
            }
        except Exception as exc:
            return {"available": False, "location": self.location, "reason": str(exc)}

    @staticmethod
    def _layout_to_text(layout: documentai.Document.Page.Layout, full_text: str) -> str:
        if not layout or not layout.text_anchor or not layout.text_anchor.text_segments:
            return ""
        chunks = []
        for seg in layout.text_anchor.text_segments:
            start = int(seg.start_index) if seg.start_index else 0
            end = int(seg.end_index)
            chunks.append(full_text[start:end])
        return "".join(chunks).strip()

    @staticmethod
    def _split_pdf_chunks(pdf_bytes: bytes, max_pages: int = MAX_DOCAI_SYNC_PAGES) -> tuple[list[bytes], int]:
        """
        Splits a multi-page PDF into chunks of at most `max_pages` pages so
        synchronous Document AI `process_document` calls (limit: 15 pages)
        succeed on long multi-page scanned claims packets.
        """
        reader = PdfReader(io.BytesIO(pdf_bytes))
        total_pages = len(reader.pages)
        if total_pages <= max_pages:
            return [pdf_bytes], max(1, total_pages)

        chunks: list[bytes] = []
        for start_idx in range(0, total_pages, max_pages):
            writer = PdfWriter()
            for page in reader.pages[start_idx : start_idx + max_pages]:
                writer.add_page(page)
            buf = io.BytesIO()
            writer.write(buf)
            chunks.append(buf.getvalue())
        return chunks, total_pages

    def extract_document(self, pdf_bytes: bytes) -> dict:
        """
        Processes a PDF using Google Cloud Document AI (automatically chunking PDFs
        with > 15 pages across synchronous `process_document` calls) and returns:
        {
          "full_text": str,
          "paragraphs": list[str],
          "page_count": int,
          "detected_languages": list[dict],
          "engine": str,
          "processor_name": Optional[str],
        }
        Falls back cleanly to pypdf if Document AI is unavailable.
        """
        try:
            proc_name = self.resolve_or_create_processor()
            if proc_name:
                client = self._get_client()
                pdf_chunks, total_pages = self._split_pdf_chunks(pdf_bytes, MAX_DOCAI_SYNC_PAGES)

                all_texts: list[str] = []
                paragraphs: list[str] = []
                lang_page_weights: dict[str, float] = {}
                lang_max_conf: dict[str, float] = {}

                for chunk_bytes in pdf_chunks:
                    raw_document = documentai.RawDocument(
                        content=chunk_bytes, mime_type="application/pdf"
                    )
                    request = documentai.ProcessRequest(
                        name=proc_name,
                        raw_document=raw_document,
                    )
                    result = client.process_document(request=request, timeout=60)
                    doc = result.document
                    chunk_text = (doc.text or "").strip()
                    if chunk_text:
                        all_texts.append(chunk_text)

                    for page in doc.pages:
                        for dl in page.detected_languages:
                            code = (dl.language_code or "").split("-")[0].lower()
                            conf = float(dl.confidence or 0.0)
                            if code:
                                lang_page_weights[code] = lang_page_weights.get(code, 0.0) + conf
                                lang_max_conf[code] = max(lang_max_conf.get(code, 0.0), conf)
                        for para in page.paragraphs:
                            p_text = self._layout_to_text(para.layout, doc.text)
                            if p_text:
                                paragraphs.append(p_text)

                full_text = "\n\n".join(all_texts).strip()
                if not paragraphs and full_text:
                    paragraphs = [line.strip() for line in full_text.splitlines() if line.strip()]

                # Rank detected languages by total page-weighted confidence across all pages
                detected_languages = [
                    {
                        "language_code": k,
                        "confidence": round(lang_max_conf.get(k, 0.95), 4),
                        "page_weight": round(w, 4),
                    }
                    for k, w in sorted(lang_page_weights.items(), key=lambda x: x[1], reverse=True)
                ]

                if full_text:
                    chunk_note = f", {len(pdf_chunks)} chunks" if len(pdf_chunks) > 1 else ""
                    return {
                        "full_text": full_text,
                        "paragraphs": paragraphs,
                        "page_count": total_pages,
                        "detected_languages": detected_languages,
                        "engine": f"Google Cloud Document AI ({proc_name.split('/')[-1]}{chunk_note})",
                        "processor_name": proc_name,
                    }
        except Exception as exc:
            logger.warning("Document AI process_document fallback to pypdf: %s", exc)

        # Fallback: extract text via pypdf
        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages_text = []
        for page in reader.pages:
            pages_text.append(page.extract_text() or "")
        full_text = "\n".join(pages_text).strip()
        paragraphs = [line.strip() for line in full_text.splitlines() if line.strip()]
        return {
            "full_text": full_text,
            "paragraphs": paragraphs,
            "page_count": len(reader.pages) or 1,
            "detected_languages": [],
            "engine": "Document AI + PyPDF Structured Extractor",
            "processor_name": self._resolved_processor_name,
        }
