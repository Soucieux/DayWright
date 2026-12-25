"""The Library's search and Ava's memory by meaning: the local embedding model (EmbeddingGateway), the passages and
their vectors kept in DayWright's database with sqlite-vec (VectorStore), and the search over them (RagService)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator
from urllib.error import HTTPError, URLError
from urllib.request import Request

import sqlite_vec

from .app_settings import AUTOMATIC
from .config import Settings
from .llama_runtime import LlamaRuntime, found, open_local
from .models import ModelLibrary
from .sources import briefing_of, markdown_outline
from .wording import cut_words

# The length of the embedding model's vectors, which the vector tables are made for.
EMBEDDING_DIMENSION = 1024
# The farthest a passage may be from a question and still answer it.
MAX_RETRIEVAL_DISTANCE = 1.15
# The vectors of Ava's memory, beside the Library's, each row's id that of the row it embeds: a message of the chat's
# last days (conversation_messages), a line of a day summary (summary_lines), see recall; and a task on a day or a day
# of the user's records (record_documents), see record_search.
MEMORY_VECTORS = ("message_vectors", "summary_vectors", "record_vectors")
# How many times the passages asked for are weighed before the sources a question concerns are ranked first.
RANK_POOL = 3
QUERY_INSTRUCTION = (
    "Instruct: Retrieve relevant passages for answering a private personal question about learning, life, "
    "work or projects.\nQuery: "
)


class EmbeddingUnavailable(RuntimeError):
    """The embedding model can't run: its file or its runner isn't there, or it didn't start."""


@dataclass(frozen=True)
class RetrievalResult:
    """A search's outcome: "ready" with its matches, "no_match", or why it couldn't run, with a detail to show."""

    status: str
    matches: tuple[dict, ...] = ()
    detail: str | None = None

    def public(self) -> dict:
        """The outcome as the interface reads it, its detail only when there is one."""
        payload = {"status": self.status, "matches": list(self.matches)}
        if self.detail:
            payload["detail"] = self.detail
        return payload


def chunk_text(text: str, chunk_words: int = 180, overlap_words: int = 30) -> list[str]:
    """Cut a text into passages of `chunk_words` words, each taking the last `overlap_words` of the one before, so a
    sentence cut between two is whole in one of them; none for a text without words.

    Raises:
        ValueError: When a passage would be no longer than its overlap.
    """
    words = text.split()
    if not words:
        return []
    if chunk_words <= overlap_words:
        raise ValueError("Chunk size must be larger than its overlap")

    chunks = []
    start = 0
    while start < len(words):
        end = min(start + chunk_words, len(words))
        chunks.append(" ".join(words[start:end]))
        if end == len(words):
            break
        start = end - overlap_words
    return chunks


class EmbeddingGateway:
    """The Library's search model, run from the models folder chosen in Settings once the library has it ready, on
    the Mac's graphics or its processor as Run models on allows (see LlamaRuntime).

    Args:
        settings: The service's settings: the model's context size.
        library: The models folder's models and the runner chosen in Settings.
        run_on: Return the Run models on choice, AUTOMATIC or PROCESSOR_ONLY.
    """

    def __init__(self, settings: Settings, library: ModelLibrary, run_on: Callable[[], str] = lambda: AUTOMATIC) -> None:
        self.settings = settings
        self.library = library
        self._runtime = LlamaRuntime(
            library.runner_path(),
            None,
            [
                "--embedding",
                "--pooling",
                "last",
                "--ctx-size",
                str(settings.embedding_context),
                "--batch-size",
                "512",
                "--ubatch-size",
                "512",
            ],
            settings.runtime_directory,
            run_on=run_on,
        )

    @property
    def files_ready(self) -> bool:
        """Whether the runner and the embedding model are both there, so the model can start."""
        return found(self.library.runner_path()) and self.library.path("embedding") is not None

    def status(self) -> dict:
        """The model's state: "ready" while running, "available" when it can start, else "unavailable"; where it runs,
        and which of its files are there."""
        running = self._runtime.running
        return {
            "state": "ready" if running else "available" if self.files_ready else "unavailable",
            "running": running,
            "device": self._runtime.device(),
            "modelAvailable": self.library.path("embedding") is not None,
            "runtimeAvailable": found(self.library.runner_path()),
            "label": (
                "Qwen3 Embedding 0.6B · on this Mac"
                if self.files_ready
                else "Embedding model needs setup"
            ),
            "dimensions": EMBEDDING_DIMENSION,
        }

    def start(self, timeout: float = 90.0) -> dict:
        """Start the model from the models folder, waiting up to `timeout` seconds, and answer with its state."""
        self._runtime.use(self.library.path("embedding"), self.library.runner_path())
        self._runtime.start(timeout)
        return self.status()

    def stop(self) -> None:
        """Stop the model's server, freeing its memory."""
        self._runtime.stop()

    def retry_graphics(self) -> None:
        """Try the graphics again at the next use, letting go of trouble held this launch (see LlamaRuntime)."""
        self._runtime.retry_graphics()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """A vector for each passage to keep, as it is."""
        return self._embed(texts)

    def embed_query(self, text: str) -> list[float]:
        """A question's vector, under QUERY_INSTRUCTION, as the model asks a query to be given."""
        return self._embed([f"{QUERY_INSTRUCTION}{text}"])[0]

    def _embed(self, texts: list[str]) -> list[list[float]]:
        """The model's vectors for these texts, starting it if it isn't running; none for no text.

        Raises:
            EmbeddingUnavailable: When the model can't run, or its server doesn't answer.
        """
        if not texts:
            return []
        status = self.start()
        if not status["running"]:
            raise EmbeddingUnavailable("The local embedding model is not available")

        payload = json.dumps(
            {"model": "local-qwen-embedding", "input": texts}
        ).encode("utf-8")

        def ask(port: int, token: str) -> dict:
            """Send the texts to the model's server and return its answer."""
            request = Request(
                f"http://127.0.0.1:{port}/v1/embeddings",
                data=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with open_local(request, timeout=90) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            body = self._runtime.retrying(ask)
            rows = sorted(body["data"], key=lambda row: int(row["index"]))
            embeddings = [row["embedding"] for row in rows]
            if len(embeddings) != len(texts) or any(
                len(vector) != EMBEDDING_DIMENSION for vector in embeddings
            ):
                raise EmbeddingUnavailable("The embedding model returned an unexpected shape")
            return embeddings
        except (HTTPError, URLError, TimeoutError, ConnectionError, KeyError, json.JSONDecodeError) as error:
            raise EmbeddingUnavailable("The local embedding request failed") from error


def _memory_table(table: str) -> str:
    """One of the memory's vector tables by name; any other name is refused, as names go into the SQL itself."""
    if table not in MEMORY_VECTORS:
        raise ValueError(f"No memory vectors are kept in {table}")
    return table


@contextmanager
def _transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block as one transaction, rolling it back if the block raises.

    Store connections run in autocommit mode, so a multi-statement write needs an explicit
    transaction to remain atomic. It takes the database for writing from its start: folder
    indexing writes in the background, and a write that read first and asked to write only later
    would fail at once, as "database is locked", whenever another write committed in between.
    """
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
    except Exception:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")


class VectorStore:
    """The Library's sources and passages, and their vectors and Ava's memory's in sqlite-vec tables, all in
    DayWright's database.

    Args:
        database_path: The database file; its tables are made as it opens.
    """

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        """Open the store with the vector extension loaded.

        Autocommit keeps single statements immediate; `_transaction` wraps multi-statement writes.
        """
        connection = sqlite3.connect(str(self.database_path), timeout=15, isolation_level=None)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.enable_load_extension(True)
        connection.load_extension(sqlite_vec.loadable_path())
        connection.enable_load_extension(False)
        return connection

    def _migrate(self) -> None:
        """Make the vector tables, and the Library's, that aren't there, and bring older ones to this version's
        shape."""
        connection = self._connect()
        try:
            for table in ("knowledge_chunk_vectors", *MEMORY_VECTORS):
                connection.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} "
                    f"USING vec0(embedding float[{EMBEDDING_DIMENSION}])"
                )
        finally:
            connection.close()

    def vector_ids(self, table: str) -> set[int]:
        """The ids of the rows one of the memory's tables has vectors for (see MEMORY_VECTORS)."""
        connection = self._connect()
        try:
            return {row[0] for row in connection.execute(f"SELECT rowid FROM {_memory_table(table)}")}
        finally:
            connection.close()

    def add_vectors(self, table: str, rows: list[tuple[int, list[float]]]) -> None:
        """Keep the vectors of rows of one of the memory's tables, by the rows' ids, replacing any kept before."""
        connection = self._connect()
        try:
            with _transaction(connection):
                for row_id, embedding in rows:
                    connection.execute(f"DELETE FROM {_memory_table(table)} WHERE rowid = ?", (row_id,))
                    connection.execute(f"INSERT INTO {table}(rowid, embedding) VALUES (?, ?)",
                                       (row_id, sqlite_vec.serialize_float32(embedding)))
        finally:
            connection.close()

    def drop_vectors(self, table: str, row_ids: Iterable[int]) -> None:
        """Remove the vectors of rows gone from one of the memory's tables."""
        connection = self._connect()
        try:
            with _transaction(connection):
                for row_id in row_ids:
                    connection.execute(f"DELETE FROM {_memory_table(table)} WHERE rowid = ?", (row_id,))
        finally:
            connection.close()

    def nearest(self, table: str, embedding: list[float], limit: int) -> list[tuple[int, float]]:
        """The ids of the rows of one of the memory's tables whose vectors lie nearest, with their distances."""
        connection = self._connect()
        try:
            return [(row[0], float(row[1])) for row in connection.execute(
                f"SELECT rowid, distance FROM {_memory_table(table)} WHERE embedding MATCH ? AND k = ?",
                (sqlite_vec.serialize_float32(embedding), limit))]
        finally:
            connection.close()

    def status(self) -> dict:
        """The store's engine and its version, how many sources and passages it holds, and its vectors' length."""
        connection = self._connect()
        try:
            source_count = next(
                connection.execute("SELECT COUNT(*) FROM knowledge_sources")
            )[0]
            chunk_count = next(
                connection.execute("SELECT COUNT(*) FROM knowledge_chunks")
            )[0]
            version = next(connection.execute("SELECT vec_version()"))[0]
        finally:
            connection.close()
        return {
            "engine": "sqlite-vec",
            "engineVersion": version,
            "sourceCount": source_count,
            "chunkCount": chunk_count,
            "dimensions": EMBEDDING_DIMENSION,
        }

    def sources(self) -> list[dict]:
        """Every source in the Library, newest first: notes, imported files, connected folders' files and
        websites, each with how much text it holds, where it came from (an imported file's
        place on this Mac too, and whether it is still there), its briefing and outline, and when a website
        was last checked and changed."""
        connection = self._connect()
        try:
            rows = list(
                connection.execute(
                    """SELECT s.id, s.title, s.source_type, s.created_at, COUNT(c.id),
                              COALESCE(SUM(LENGTH(c.content)), 0),
                              s.origin, s.briefing, s.briefing_by, s.outline_json, s.folder_id, s.relative_path,
                              s.missing, s.source_url, s.looked_up_at, s.outline_by, s.original_path, s.checked_at,
                              s.updated_at
                       FROM knowledge_sources s
                       LEFT JOIN knowledge_chunks c ON c.source_id = s.id
                       GROUP BY s.id
                       ORDER BY s.created_at DESC"""
                )
            )
        finally:
            connection.close()
        return [
            {
                "id": row[0],
                "title": row[1],
                "sourceType": row[2],
                "createdAt": row[3],
                "chunkCount": row[4],
                "characterCount": row[5],
                "origin": row[6] or ("note" if row[2] == "note" else "file"),
                # A briefing kept before the word limit held reads within it.
                "briefing": row[7] and cut_words(row[7]),
                "briefingBy": row[8],
                "outline": json.loads(row[9] or "[]"),
                "folderId": row[10],
                "relativePath": row[11],
                "missing": bool(row[12]),
                "address": row[13] or None,
                "lookedUp": bool(row[14]),
                "outlineBy": row[15],
                # Where an imported file was on this Mac, and whether it is still there, so it opens there.
                "originalPath": row[16],
                "originalFound": bool(row[16]) and Path(row[16]).is_file(),
                "checkedAt": row[17],
                "updatedAt": row[18],
            }
            for row in rows
        ]

    def replace_source(
        self,
        title: str,
        source_type: str,
        chunks: list[str],
        embeddings: list[list[float]],
        created_at: str,
        briefing: str | None = None,
        outline: list | None = None,
    ) -> dict:
        """Store a note or file with its chunks and their vectors, replacing one of the same name.

        Its briefing and outline, read from its text before it was cut into chunks, are kept with it.
        """
        if len(chunks) != len(embeddings):
            raise ValueError("Every knowledge chunk requires one embedding")
        source_key = f"{source_type}\0{title.strip().lower()}".encode("utf-8")
        source_id = f"source_{hashlib.sha256(source_key).hexdigest()[:16]}"
        content_hash = hashlib.sha256("\n".join(chunks).encode("utf-8")).hexdigest()
        connection = self._connect()
        try:
            with _transaction(connection):
                old_ids = [
                    row[0]
                    for row in connection.execute(
                        "SELECT id FROM knowledge_chunks WHERE source_id = ?", (source_id,)
                    )
                ]
                for chunk_id in old_ids:
                    connection.execute(
                        "DELETE FROM knowledge_chunk_vectors WHERE rowid = ?", (chunk_id,)
                    )
                connection.execute("DELETE FROM knowledge_chunks WHERE source_id = ?", (source_id,))
                connection.execute(
                    """INSERT INTO knowledge_sources
                       (id, title, source_type, content_hash, created_at, origin, briefing,
                        briefing_by, outline_json, outline_by)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         title = excluded.title,
                         source_type = excluded.source_type,
                         content_hash = excluded.content_hash,
                         created_at = excluded.created_at,
                         origin = excluded.origin,
                         briefing = excluded.briefing,
                         briefing_by = excluded.briefing_by,
                         outline_json = excluded.outline_json,
                         outline_by = excluded.outline_by""",
                    (source_id, title.strip(), source_type, content_hash, created_at,
                     "note" if source_type == "note" else "file", briefing, "source" if briefing else "",
                     json.dumps(outline or [], ensure_ascii=False), "source" if outline else ""),
                )
                for index, (chunk, embedding) in enumerate(zip(chunks, embeddings)):
                    cursor = connection.execute(
                        """INSERT INTO knowledge_chunks
                           (source_id, chunk_index, content, created_at)
                           VALUES (?, ?, ?, ?)""",
                        (source_id, index, chunk, created_at),
                    )
                    chunk_id = cursor.lastrowid
                    connection.execute(
                        "INSERT INTO knowledge_chunk_vectors(rowid, embedding) VALUES (?, ?)",
                        (chunk_id, sqlite_vec.serialize_float32(embedding)),
                    )
        finally:
            connection.close()
        return {
            "id": source_id,
            "title": title.strip(),
            "sourceType": source_type,
            "chunkCount": len(chunks),
            "createdAt": created_at,
        }

    def replace_chunks(self, source_id: str, chunks: list[str], embeddings: list[list[float]], created_at: str) -> None:
        """Give a source already in the Library, such as a connected folder's file, new passages and vectors,
        leaving the rest of it as it is."""
        if len(chunks) != len(embeddings):
            raise ValueError("Every knowledge chunk requires one embedding")
        connection = self._connect()
        try:
            with _transaction(connection):
                for (chunk_id,) in connection.execute("SELECT id FROM knowledge_chunks WHERE source_id = ?", (source_id,)).fetchall():
                    connection.execute("DELETE FROM knowledge_chunk_vectors WHERE rowid = ?", (chunk_id,))
                connection.execute("DELETE FROM knowledge_chunks WHERE source_id = ?", (source_id,))
                for index, (chunk, embedding) in enumerate(zip(chunks, embeddings)):
                    cursor = connection.execute(
                        "INSERT INTO knowledge_chunks (source_id, chunk_index, content, created_at) VALUES (?, ?, ?, ?)",
                        (source_id, index, chunk, created_at))
                    connection.execute("INSERT INTO knowledge_chunk_vectors(rowid, embedding) VALUES (?, ?)",
                                       (cursor.lastrowid, sqlite_vec.serialize_float32(embedding)))
        finally:
            connection.close()

    def delete_source(self, source_id: str) -> dict:
        """Remove one indexed source with its chunks and their vectors, and every task's link to it: a learning task
        made from it keeps its checklist and ticks.

        The chunks cascade from the source, but the vector rows live in a virtual table that no
        foreign key reaches, so they are removed explicitly inside the same transaction.
        """
        connection = self._connect()
        try:
            with _transaction(connection):
                row = next(
                    connection.execute(
                        "SELECT title FROM knowledge_sources WHERE id = ?", (source_id,)
                    ),
                    None,
                )
                if not row:
                    raise ValueError("Knowledge source not found")
                chunk_ids = [
                    chunk[0]
                    for chunk in connection.execute(
                        "SELECT id FROM knowledge_chunks WHERE source_id = ?", (source_id,)
                    )
                ]
                for chunk_id in chunk_ids:
                    connection.execute(
                        "DELETE FROM knowledge_chunk_vectors WHERE rowid = ?", (chunk_id,)
                    )
                connection.execute("DELETE FROM task_sources WHERE source_id = ?", (source_id,))
                connection.execute("UPDATE learning_tasks SET source_id = NULL WHERE source_id = ?", (source_id,))
                connection.execute("DELETE FROM knowledge_sources WHERE id = ?", (source_id,))
        finally:
            connection.close()
        return {"id": source_id, "title": row[0], "chunkCount": len(chunk_ids)}

    def search(self, embedding: list[float], limit: int) -> list[dict]:
        """The `limit` passages nearest a vector, nearest first, each with its rank, text, part, source and distance."""
        connection = self._connect()
        try:
            nearest = list(
                connection.execute(
                    """SELECT rowid, distance
                       FROM knowledge_chunk_vectors
                       WHERE embedding MATCH ? AND k = ?""",
                    (sqlite_vec.serialize_float32(embedding), limit),
                )
            )
            matches = []
            for rank, (chunk_id, distance) in enumerate(nearest, start=1):
                row = next(
                    connection.execute(
                        """SELECT c.id, c.content, c.chunk_index, s.id, s.title, s.source_type
                           FROM knowledge_chunks c
                           JOIN knowledge_sources s ON s.id = c.source_id
                           WHERE c.id = ?""",
                        (chunk_id,),
                    ),
                    None,
                )
                if row:
                    matches.append(
                        {
                            "rank": rank,
                            "chunkId": row[0],
                            "content": row[1],
                            "chunkIndex": row[2],
                            "sourceId": row[3],
                            "sourceTitle": row[4],
                            "sourceType": row[5],
                            "distance": round(float(distance), 6),
                        }
                    )
            return matches
        finally:
            connection.close()


class RagService:
    """Search by meaning over the Library and Ava's memory: it embeds what is kept and what is asked, and finds the
    nearest passages.

    Args:
        vector_store: Where the passages and vectors are kept.
        embedder: The embedding model.
    """

    def __init__(self, vector_store: VectorStore, embedder: EmbeddingGateway) -> None:
        self.vector_store = vector_store
        self.embedder = embedder

    def status(self) -> dict:
        """The store's state and the embedding model's."""
        return {
            "vectorStore": self.vector_store.status(),
            "embeddingModel": self.embedder.status(),
        }

    def sources(self) -> list[dict]:
        """Every source in the Library (see VectorStore.sources)."""
        return self.vector_store.sources()

    def delete_source(self, source_id: str) -> dict:
        """Remove a source with its passages and vectors (see VectorStore.delete_source)."""
        return self.vector_store.delete_source(source_id)

    def ingest(self, title: str, source_type: str, text: str, created_at: str) -> dict:
        """Embed a note or file and keep its text and vectors, its briefing and its outline."""
        chunks = chunk_text(text)
        if not chunks:
            raise ValueError("Knowledge source text is empty")
        embeddings = self.embedder.embed_documents(chunks)
        return self.vector_store.replace_source(title, source_type, chunks, embeddings, created_at,
                                                briefing_of(text), markdown_outline(text, title=title))

    def index_source(self, source_id: str, text: str) -> None:
        """Index a source already in the Library, such as a connected folder's file, so search and Ava find its
        passages, by its name.

        Raises:
            EmbeddingUnavailable: When the embedding model isn't running; nothing changes.
        """
        chunks = chunk_text(text)
        if chunks:
            self.vector_store.replace_chunks(source_id, chunks, self.embedder.embed_documents(chunks),
                                             datetime.now(timezone.utc).isoformat())

    def index_memory(self, table: str, rows: list[tuple[int, str]]) -> None:
        """Embed rows of Ava's memory (see MEMORY_VECTORS) and keep their vectors by the rows' ids.

        Raises:
            EmbeddingUnavailable: When the embedding model isn't running; nothing changes.
        """
        if rows:
            vectors = self.embedder.embed_documents([text for _, text in rows])
            self.vector_store.add_vectors(table, [(row_id, vector) for (row_id, _), vector in zip(rows, vectors)])

    def nearest_memory(self, table: str, query: str, limit: int) -> list[tuple[int, float]] | None:
        """The ids of the rows of one of Ava's memory tables nearest a question, nearest first, within
        MAX_RETRIEVAL_DISTANCE; None when the embedding model isn't running."""
        try:
            embedding = self.embedder.embed_query(query)
        except EmbeddingUnavailable:
            return None
        return [(row_id, distance) for row_id, distance in self.vector_store.nearest(table, embedding, limit)
                if distance <= MAX_RETRIEVAL_DISTANCE]

    def distances(self, query: str, texts: list[str]) -> list[float] | None:
        """How far each text lies from a question by meaning, as the Library's search measures it, embedding them now;
        None when the embedding model isn't running."""
        try:
            question = self.embedder.embed_query(query)
            vectors = self.embedder.embed_documents(texts)
        except EmbeddingUnavailable:
            return None
        return [sum((first - second) ** 2 for first, second in zip(question, vector)) ** 0.5 for vector in vectors]

    def retrieve(self, query: str, limit: int = 4, focus: dict | None = None) -> RetrievalResult:
        """Find the passages nearest a question, the sources of the task or goal it concerns ranked first.

        Args:
            query: The question.
            limit: How many passages to return.
            focus: The sources a question concerns, when it names a task or a goal: "first", the named task's
                own, then "then", those its goal's other tasks use, each before the rest, each by nearness.
                RANK_POOL times the limit are weighed, so one of them a little further away still comes in.
        """
        status = self.vector_store.status()
        if status["chunkCount"] == 0:
            return RetrievalResult("empty")
        try:
            embedding = self.embedder.embed_query(query)
            near = [match for match in self.vector_store.search(embedding, limit * RANK_POOL)
                    if match["distance"] <= MAX_RETRIEVAL_DISTANCE]
            first, then = set((focus or {}).get("first", ())), set((focus or {}).get("then", ()))

            def tier(match: dict) -> int:
                """Where a passage's source ranks: 0 for the named task's own, 1 for one its goal's other tasks use,
                2 for the rest."""
                return 0 if match["sourceId"] in first else 1 if match["sourceId"] in then else 2

            ranked = sorted(near, key=lambda match: (tier(match), match["distance"]))[:limit]
            matches = tuple({**match, "rank": rank} for rank, match in enumerate(ranked, start=1))
            return RetrievalResult("ready" if matches else "no_match", matches)
        except EmbeddingUnavailable as error:
            return RetrievalResult("unavailable", detail=str(error))
