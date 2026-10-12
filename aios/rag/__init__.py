"""Retrieval-augmented generation: collections, documents, the vector index and parsers.

* ``documents`` - collections, documents, chunking and hybrid retrieval (class ``Documents``)
* ``index``     - the vector index those documents are written into (class ``VectorIndex``)
"""
from .documents import Documents, parse_document
from .index import VectorIndex

__all__ = ["Documents", "parse_document", "VectorIndex"]
