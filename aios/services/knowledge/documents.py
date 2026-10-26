"""Versioned document collections, chunking, hybrid retrieval and exact source references."""
import base64
import io
import json
import math
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
from html.parser import HTMLParser

from ...infra.errors import AiosError, require, text, integer
from ...infra.vector import cosine, validate as validate_vector
from ...policy import digest, permit, readable, sharing, uid
from ...infra.database.store import encode


def terms(value):
    return re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]", value.casefold())


def parse_document(params):
    format_name = params.get("format", "text")
    require(format_name in ("text", "markdown", "html", "docx", "pdf"), "NOT_SUPPORTED", "unsupported document format")
    pages = []
    if format_name in ("text", "markdown", "html"):
        content = text(params.get("content"), "content", 262144)
        if format_name == "html":
            class Extract(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.parts, self.hidden = [], 0
                def handle_starttag(self, tag, attrs):
                    if tag in ("script", "style"):
                        self.hidden += 1
                def handle_endtag(self, tag):
                    if tag in ("script", "style"):
                        self.hidden = max(0, self.hidden - 1)
                    if tag in ("p", "div", "br", "li", "h1", "h2", "h3"):
                        self.parts.append("\n")
                def handle_data(self, data):
                    if not self.hidden:
                        self.parts.append(data)
            parser = Extract()
            parser.feed(content)
            content = " ".join(parser.parts)
        pages = [{"page": None, "text": content}]
    else:
        try:
            raw = base64.b64decode(text(params.get("content_base64"), "content_base64", 800000), validate=True)
        except ValueError as error:
            raise AiosError("INVALID_ARGUMENT", "invalid document encoding") from error
        require(len(raw) <= 524288, "QUOTA_EXCEEDED", "binary document exceeds 512 KiB")
        if format_name == "docx":
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    info = archive.getinfo("word/document.xml")
                    require(info.file_size <= 2097152, "QUOTA_EXCEEDED", "DOCX XML exceeds extraction budget")
                    xml = ET.fromstring(archive.read(info))
                content = "\n".join("".join(n.itertext()) for n in xml.iter() if n.tag.endswith("}p"))
                pages = [{"page": None, "text": content}]
            except (zipfile.BadZipFile, KeyError, ET.ParseError) as error:
                raise AiosError("INVALID_DOCUMENT", "invalid DOCX") from error
        else:
            from ..isolate.parser_worker import parse_pdf_isolated
            pages = parse_pdf_isolated(raw)
    total = sum(len(p["text"]) for p in pages)
    require(0 < total <= 262144, "INVALID_DOCUMENT", "document has no text or exceeds extraction budget; scanned pages require an OCR adapter")
    chunk_size = integer(params.get("chunk_size", 1024), "chunk_size", 128, 4096)
    overlap = integer(params.get("overlap", 64), "overlap", 0, min(256, chunk_size // 2))
    chunks = []
    for page in pages:
        content = page["text"]
        for offset in range(0, len(content), chunk_size - overlap):
            chunk = content[offset:offset + chunk_size]
            if chunk.strip():
                chunks.append({"text": chunk, "location": {"page": page["page"], "start": offset, "end": offset + len(chunk)}})
            if offset + chunk_size >= len(content):
                break
    require(len(chunks) <= 256, "QUOTA_EXCEEDED", "document exceeds chunk count budget")
    return chunks


class Documents:
    def __init__(self, platform):
        self.platform = platform
        self.store = platform.core.store

    @staticmethod
    def parse(params):
        """Turn an ingest request into chunks, with no platform state involved.

        The run executor calls this through the platform rather than importing the
        module, so the run domain does not have to reach into a service to parse the
        document it was asked to ingest.
        """
        return parse_document(params)

    def collection(self, app, collection_id, write=False):
        text(collection_id, "collection_id", 128)
        row = self.store.db.execute("SELECT * FROM collections WHERE id=?", (collection_id,)).fetchone()
        require(readable(row, app), "NOT_FOUND", "collection unavailable")
        if write:
            require(row["owner"] == app["id"], "PERMISSION_DENIED", "collection is read-only for this installation")
        return row

    def create(self, app, params):
        permit(app, "knowledge.write")
        name = text(params.get("name"), "name", 128)
        require(self.store.db.execute("SELECT 1 FROM collections WHERE owner=? AND name=?", (app["id"], name)).fetchone() is None, "CONFLICT", "collection already exists")
        count = self.store.db.execute("SELECT COUNT(*) FROM collections WHERE owner=?", (app["id"],)).fetchone()[0]
        require(count < 32, "QUOTA_EXCEEDED", "collection limit reached")
        collection_id = uid()
        self.store.db.execute("INSERT INTO collections VALUES(?,?,?,?,?,?)", (collection_id, app["id"], app["user_id"], name, "[]", time.time()))
        return dict(self.collection(app, collection_id))

    def list(self, app):
        permit(app, "knowledge.read")
        return [{**dict(r), "acl": json.loads(r["acl"])} for r in self.store.db.execute("SELECT * FROM collections ORDER BY name") if readable(r, app)]

    def share(self, app, params):
        permit(app, "knowledge.share")
        row = self.collection(app, params.get("collection_id"), True)
        self.store.db.execute("UPDATE collections SET acl=? WHERE id=?", (encode(sharing(self.store, app, params.get("readers", []))), row["id"]))
        return {"shared_with": params.get("readers", [])}

    def document(self, app, document_id, write=False):
        text(document_id, "document_id", 128)
        row = self.store.db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
        require(row is not None, "NOT_FOUND", "document not found")
        self.collection(app, row["collection_id"], write)
        return row

    def commit(self, app, params, chunks):
        permit(app, "knowledge.write")
        collection = self.collection(app, params.get("collection_id"), True)
        name = text(params.get("name"), "document name", 256)
        metadata = params.get("metadata", {})
        require(isinstance(metadata, dict) and len(encode(metadata)) <= 8192, "INVALID_ARGUMENT", "invalid document metadata")
        old = self.store.db.execute("SELECT * FROM documents WHERE collection_id=? AND name=?", (collection["id"], name)).fetchone()
        if old:
            require(params.get("expected_revision") == old["revision"], "CONFLICT", "document revision changed")
        document_id = old["id"] if old else uid()
        size = self.store.db.execute("SELECT COALESCE(SUM(LENGTH(c.content)),0) FROM chunks c JOIN documents d ON c.document_id=d.id WHERE d.owner=? AND d.id!=?", (app["id"], document_id)).fetchone()[0]
        require(size + sum(len(c["text"].encode()) for c in chunks) <= app["manifest"]["resources"]["storage_quota_bytes"], "QUOTA_EXCEEDED", "document storage budget exceeded")
        revision = old["revision"] + 1 if old else 1
        with self.store.transaction():
            self.store.db.execute("DELETE FROM chunks WHERE document_id=?", (document_id,))
            self.store.db.execute("INSERT OR REPLACE INTO documents VALUES(?,?,?,?,?,?,?,?,?)", (document_id, collection["id"], app["id"], app["user_id"], name, revision, digest(chunks), encode(metadata), time.time()))
            for index, chunk in enumerate(chunks):
                self.store.db.execute("INSERT INTO chunks VALUES(?,?,?,?,?,NULL,NULL)", (uid(), document_id, index, chunk["text"], encode(chunk["location"])))
        return {"document_id": document_id, "collection_id": collection["id"], "revision": revision, "chunks": len(chunks), "ref": {"kind": "document", "id": document_id, "revision": revision}}

    def get(self, app, params):
        permit(app, "knowledge.read")
        row = self.document(app, params.get("document_id"))
        chunks = self.store.db.execute("SELECT id,ordinal,content,location,embedding_space FROM chunks WHERE document_id=? ORDER BY ordinal", (row["id"],)).fetchall()
        return {**dict(row), "metadata": json.loads(row["metadata"]), "chunks": [{**dict(c), "location": json.loads(c["location"])} for c in chunks]}

    def delete(self, app, params):
        permit(app, "knowledge.write")
        row = self.document(app, params.get("document_id"), True)
        self.store.db.execute("DELETE FROM chunks WHERE document_id=?", (row["id"],))
        self.store.db.execute("DELETE FROM documents WHERE id=?", (row["id"],))
        return {"deleted": True}

    def retrieve(self, app, params, vector=None, space=None):
        permit(app, "knowledge.read", "rag.read")
        if vector is not None:
            # An empty vector means "lexical only", which is a documented mode; a
            # malformed vector is not, and comparing it would silently score nothing.
            validate_vector(vector, "query vector", minimum=0)
        query = text(params.get("query"), "query", 4096)
        collection_ids = params.get("collection_ids", [])
        require(isinstance(collection_ids, list) and 1 <= len(collection_ids) <= 16, "INVALID_ARGUMENT", "collection_ids required")
        for collection_id in collection_ids:
            self.collection(app, collection_id)
        top_k = integer(params.get("top_k", 5), "top_k", 1, 20)
        rows = []
        for collection_id in collection_ids:
            rows.extend(self.store.db.execute("SELECT c.*,d.revision,d.name,d.collection_id FROM chunks c JOIN documents d ON c.document_id=d.id WHERE d.collection_id=?", (collection_id,)).fetchall())
        query_terms = Counter(terms(query))
        documents = [Counter(terms(r["content"])) for r in rows]
        avg_length = sum(sum(c.values()) for c in documents) / max(1, len(documents))
        # How many documents contain each query term.
        #
        # It was computed as `sum(term in doc for doc in documents)` for every query
        # term - a full pass over the corpus per term, so the cost of a retrieval grew
        # with the size of the corpus *times* the size of the query. The corpus is
        # already tokenized into Counters, and a Counter's keys are the distinct terms
        # of its document, so one pass over the corpus answers the question for every
        # term at once.
        df = Counter()
        for counts in documents:
            for term in counts:
                df[term] += 1
        # The phrase check needs the folded text of every chunk, and `terms()` folds
        # the content again. One fold per chunk, kept.
        folded = [r["content"].casefold() for r in rows]
        query_folded = query.casefold()
        ranked = []
        for index, (row, counts) in enumerate(zip(rows, documents)):
            length = sum(counts.values())
            score = 0.0
            for term in query_terms:
                frequency = counts[term]
                idf = math.log(1 + (len(rows) - df[term] + 0.5) / (df[term] + 0.5))
                score += idf * frequency * 2.2 / (frequency + 1.2 * (0.25 + 0.75 * length / max(1, avg_length)))
            similarity = None
            if vector and row["embedding_space"] == space and row["vector"]:
                similarity = cosine(vector, json.loads(row["vector"]))
                if similarity is not None:
                    score += max(0, similarity) * 2
            # Lightweight exact-phrase reranking; explicitly reported, not a neural reranker.
            if query_folded in folded[index]:
                score += 2
            if score > 0:
                ranked.append((score, row, similarity))
        ranked.sort(key=lambda item: (-item[0], item[1]["id"]))
        sources = []
        for index, (score, row, similarity) in enumerate(ranked[:top_k]):
            sources.append({"citation": "C" + str(index + 1), "document_id": row["document_id"], "chunk_id": row["id"],
                            "name": row["name"], "revision": row["revision"], "content": row["content"],
                            "location": json.loads(row["location"]), "score": score, "cosine": similarity,
                            "ref": {"kind": "document", "id": row["document_id"], "revision": row["revision"]}})
        return {"sources": sources, "retrieval": "bm25+cosine" if vector else "bm25", "reranker": "exact-phrase", "embedding_space": space}
