"""Retrieval settings."""

from __future__ import annotations

from lynxlib.core.config import BaseConfig


class RetrievalSettings(BaseConfig):
    chunk_max_tokens: int = 512
    rag_top_k: int = 8
    rag_max_distance: float = 0.7
    rag_temperature: float = 0.2
    rag_max_output_tokens: int = 1024
    answer_cache_ttl_s: int = 86_400
