"""Pydantic models for enterprise knowledge documents, chunks, and RAG retrieval results."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class KnowledgeDocumentRecord(BaseModel):
    """Metadata and extraction status for an uploaded real-estate knowledge document."""

    document_id: str
    filename: str
    file_ext: str
    file_size_bytes: int = 0
    sha256: str = ""
    stored_path: str = ""
    project_name: str = "Swargaseema General"
    category: str = "general"
    version: int = 1
    active: bool = True
    status: Literal["processing", "indexed", "failed"] = "processing"
    error: str | None = None
    ocr_used: bool = False
    page_count: int = 1
    chunk_count: int = 0
    extracted_text_preview: str = ""
    extracted_text_length: int = 0
    created_at: datetime = Field(default_factory=utc_now)
    processed_at: datetime | None = None


class KnowledgeChunkRecord(BaseModel):
    """Single indexed knowledge chunk retaining source attribution and vector embedding."""

    chunk_id: str
    document_id: str
    document_name: str
    document_version: int = 1
    page_number: int | None = None
    project_name: str = "Swargaseema General"
    category: str = "general"
    chunk_index: int = 0
    text: str
    embedding: list[float] = Field(default_factory=list)
    embedding_mode: Literal["gemini", "lexical"] = "lexical"


class KnowledgeSearchHit(BaseModel):
    """Ranked knowledge retrieval result with citation metadata."""

    chunk_id: str
    document_id: str
    document_name: str
    document_version: int
    page_number: int | None = None
    project_name: str
    category: str
    score: float
    text: str


class KnowledgeQueryResponse(BaseModel):
    """Structured answer-grounding response from the document knowledge base."""

    ok: bool = True
    query: str
    hits: list[KnowledgeSearchHit] = Field(default_factory=list)
    has_conflict: bool = False
    conflict_note: str | None = None
    priority_note: str = (
        "Static uploaded documents provide project/specification knowledge only. "
        "Live availability and current pricing must come from live CRM inventory tools."
    )
