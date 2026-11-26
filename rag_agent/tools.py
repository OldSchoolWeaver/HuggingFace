"""Tools for the Agentic RAG: LangChain tools over a Chroma vector store of the knowledge base.

- search_knowledge_base: find the chunks relevant to a question (the tool the agent uses to answer)
- initialize_vector_store: load knowledge-base/, split it into chunks, embed them and save them to vector_db/
- cleanup_vector_store: delete vector_db/

Settings (optional, from the environment; the repo-root .env supplies OPENAI_BASE_URL and OPENAI_API_KEY):
    EMBEDDING_MODEL   the embedding model, by the name your gateway knows it (default text-embedding-3-large)
"""

import os
import shutil
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from langchain_chroma import Chroma
from langchain_community.document_loaders import DirectoryLoader, TextLoader
from langchain_core.documents import Document
from langchain_core.tools import tool
from langchain_core.vectorstores import VectorStoreRetriever
from langchain_openai import OpenAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter

load_dotenv(override=True)

BASE_DIR = Path(__file__).resolve().parent
KNOWLEDGE_BASE_DIR = BASE_DIR / "knowledge-base"
DB_PATH = BASE_DIR / "vector_db"
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "text-embedding-3-large")
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200
DEFAULT_K = 5
MAX_K = 20

# The folders of knowledge-base/; each chunk carries its folder as metadata["doc_type"]
DocType = Literal["company", "contracts", "employees", "products"]

_embeddings: OpenAIEmbeddings | None = None
_vectorstore: Chroma | None = None


def _get_embeddings() -> OpenAIEmbeddings:
    """The embedding model. Searching must use the same model that built the store."""
    global _embeddings
    if _embeddings is None:
        _embeddings = OpenAIEmbeddings(model=EMBEDDING_MODEL)
    return _embeddings


def _get_vectorstore() -> Chroma | None:
    """The saved vector store, or None when it hasn't been built yet."""
    global _vectorstore
    if _vectorstore is None:
        if not (DB_PATH / "chroma.sqlite3").exists():
            return None
        _vectorstore = Chroma(persist_directory=str(DB_PATH), embedding_function=_get_embeddings())
    return _vectorstore


def _release_vectorstore() -> None:
    """Drop the open store so its files can be deleted and a new store can be opened at the same path."""
    global _vectorstore
    _vectorstore = None
    try:
        # Chroma caches one client per path; without this, a store rebuilt at the same path can fail to open.
        from chromadb.api.client import SharedSystemClient

        SharedSystemClient.clear_system_cache()
    except Exception:
        pass


def _count(store: Chroma) -> int:
    return store._collection.count()


def _get_retriever(store: Chroma, k: int, doc_type: str | None) -> VectorStoreRetriever:
    """A retriever over the store: embeds the query and returns the k most similar chunks."""
    search_kwargs: dict = {"k": k}
    if doc_type:
        search_kwargs["filter"] = {"doc_type": doc_type}
    return store.as_retriever(search_type="similarity", search_kwargs=search_kwargs)


@tool
def search_knowledge_base(
    query: str, k: int = DEFAULT_K, doc_type: DocType | None = None
) -> list[Document] | str:
    """Search the Insurellm knowledge base for passages relevant to a question.

    Use this before answering any question about Insurellm: its company, products, contracts with clients,
    or employees. Write the query as a short, specific search phrase. Call it again with a different query
    or doc_type if the first results don't answer the question. Answer only from the passages returned,
    cite their sources (metadata['source']), and say so if they don't contain the answer.

    Args:
        query: what to search for, e.g. "Claimllm pricing tiers".
        k: how many passages to return (1-20).
        doc_type: only search one part of the knowledge base: "company", "contracts", "employees" or "products".
    """
    store = _get_vectorstore()
    if store is None or _count(store) == 0:
        return "The knowledge base is empty. Run initialize_vector_store first."

    retriever = _get_retriever(store, k=max(1, min(k, MAX_K)), doc_type=doc_type)
    # The retriever's documents, as they are: each carries its page_content and metadata (source, doc_type)
    return retriever.invoke(query)


@tool
def initialize_vector_store(rebuild: bool = False) -> str:
    """Build the knowledge-base vector store: load every Markdown file, split it into chunks, embed and save them.

    Use this when search_knowledge_base says the knowledge base is empty, or when the user asks to (re)build or
    refresh it. If the store already exists it is kept unless rebuild is True.

    Args:
        rebuild: delete the existing store and build it again from the files.
    """
    store = _get_vectorstore()
    if store is not None and not rebuild:
        count = _count(store)
        if count > 0:
            return f"The vector store already exists with {count} chunks. Pass rebuild=True to build it again."

    if not KNOWLEDGE_BASE_DIR.is_dir():
        return f"Knowledge base folder not found: {KNOWLEDGE_BASE_DIR}"

    documents = []
    for folder in sorted(p for p in KNOWLEDGE_BASE_DIR.iterdir() if p.is_dir()):
        loader = DirectoryLoader(
            str(folder), glob="**/*.md", loader_cls=TextLoader, loader_kwargs={"encoding": "utf-8"}
        )
        for doc in loader.load():
            doc.metadata["doc_type"] = folder.name
            documents.append(doc)
    if not documents:
        return f"No Markdown files found in {KNOWLEDGE_BASE_DIR}"

    splitter = RecursiveCharacterTextSplitter(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
    chunks = splitter.split_documents(documents)

    _delete_store_files()  # a clean folder: no old index files left behind
    global _vectorstore
    _vectorstore = Chroma.from_documents(
        documents=chunks, embedding=_get_embeddings(), persist_directory=str(DB_PATH)
    )
    return (
        f"Vector store built: {len(documents)} documents split into {_count(_vectorstore)} chunks, "
        f"embedded with {EMBEDDING_MODEL}."
    )


@tool
def cleanup_vector_store() -> str:
    """Delete the knowledge-base vector store and all its files. This cannot be undone.

    Use this only when the user explicitly asks to delete, clear or reset the vector store.
    Searching won't work afterwards until initialize_vector_store builds it again.
    """
    if not DB_PATH.exists():
        return "There is no vector store to delete."
    _delete_store_files()
    return f"Deleted the vector store at {DB_PATH.name}/."


def _delete_store_files() -> None:
    _release_vectorstore()
    shutil.rmtree(DB_PATH, ignore_errors=True)


# Every tool, for the agent
TOOLS = [search_knowledge_base, initialize_vector_store, cleanup_vector_store]
