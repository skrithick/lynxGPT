"""Chunking and a vector store over an app's own tables."""

from lynxlib.retrieval.chunk import TextChunk, chunk_text
from lynxlib.retrieval.corpus import Corpus, EmbeddedChunk, Hit, Source
from lynxlib.retrieval.models import EMBED_DIM, Chunk, CorpusVersion
from lynxlib.retrieval.settings import RetrievalSettings

__all__ = [
    "EMBED_DIM",
    "Chunk",
    "Corpus",
    "CorpusVersion",
    "EmbeddedChunk",
    "Hit",
    "RetrievalSettings",
    "Source",
    "TextChunk",
    "chunk_text",
]
