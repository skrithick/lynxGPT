"""Retrieval settings."""

from __future__ import annotations

from pydantic import Field

from lynxlib.core.config import BaseConfig


class RetrievalSettings(BaseConfig):
    chunk_max_tokens: int = Field(512, ge=1)
    rag_top_k: int = Field(8, ge=1)
    rag_max_distance: float = Field(0.75, ge=0, le=2)  # cosine distance: 0 same, 2 opposite
    rag_temperature: float = Field(0.2, ge=0)
    rag_max_output_tokens: int = Field(1024, ge=1)
    answer_cache_ttl_s: int = Field(86_400, ge=0)  # 0 keeps no answers
