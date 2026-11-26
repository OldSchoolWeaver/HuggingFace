# RAG agent

Question answering over the knowledge base of **Insurellm**, a fictional insurance technology company: its company
profile, products, client contracts and employees (76 Markdown files). Built with LangChain, Chroma and OpenAI models,
with every model call going through the repo's LiteLLM gateway.

The project has two ways to answer a question, and an evaluation to compare them:

- **Plain RAG** (`implementation/answer.py`, used by the chat app): retrieve the 10 closest chunks once, then answer.
- **Agentic RAG** (`agentic-rag.py`): an agent with tools decides when and what to search, can split a question into
  several searches, filter by document type, and search again when the first results miss.
- **Evaluation** (`evaluator.py`): 150 test questions scored on retrieval (MRR, nDCG, keyword coverage) and on answer
  quality (an LLM judge), run concurrently.

## Layout

```
rag_agent/
├── knowledge-base/              the source documents, one folder per doc_type
│   ├── company/                 4 files
│   ├── contracts/               32 files
│   ├── employees/               32 files
│   └── products/                8 files
├── vector_db/                   the Chroma vector store (built from knowledge-base/, git-ignored)
├── implementation/
│   ├── ingest.py                build vector_db/: load, split (500 chars), embed
│   └── answer.py                plain RAG: fetch_context, answer_question (+ async versions)
├── tools.py                     the agent's tools: search_knowledge_base, initialize_vector_store, cleanup_vector_store
├── agentic-rag.py               the agentic RAG: a LangChain agent with the tools, chat in the terminal
├── app.py                       Gradio chat app (plain RAG), with the retrieved context beside each answer
├── evaluation/
│   ├── tests.jsonl              150 test questions: question, keywords, reference answer, category
│   ├── test.py                  TestQuestion, load_tests
│   └── eval.py                  retrieval metrics, LLM judge, concurrent runner, command line
├── evaluator.py                 Gradio evaluation dashboard
├── rag-agent.ipynb              exploration: loading, chunking, embedding, visualising the vectors
├── pyproject.toml               dependencies (uv)
└── .env.example                 optional settings
```

## Setup

From this folder:

```bash
uv sync                                   # creates .venv from uv.lock
uv run python -m ipykernel install --user --name rag-agent --display-name "Python (rag_agent)"   # Jupyter kernel
```

Settings come from the **repo-root `.env`** (each entry point calls `load_dotenv`):

```
OPENAI_BASE_URL=http://localhost:4000   the LiteLLM gateway
OPENAI_API_KEY=sk-...                    a LiteLLM key
```

Start the gateway first (`docker-compose.litellm.yml` at the repo root). The models are referred to by the names the
gateway knows them by: `gpt-6-luna` for chat and judging, `text-embedding-3-large` for embeddings. Optional settings
are listed in [`.env.example`](.env.example).

## Usage

**1. Build the vector store** (once, and again when the documents change):

```bash
uv run implementation/ingest.py
```

The agent can also build it itself with `initialize_vector_store` when the store is empty.

**2. Chat**

```bash
uv run app.py              # plain RAG in the browser, with the retrieved passages shown beside the answer
uv run agentic-rag.py      # agentic RAG in the terminal
```

The agent asks before it deletes the vector store or rebuilds it (`Allow it? [y/N]`).

**3. Evaluate**

```bash
uv run evaluator.py                        # dashboard: run the retrieval and the answer evaluation
uv run python -m evaluation.eval 0         # one test question (row 0) in detail, in the terminal
```

## The agent's tools

| Tool | What it does |
|---|---|
| `search_knowledge_base(query, k=5, doc_type=None)` | Returns the retriever's documents for a query; `doc_type` limits it to `company`, `contracts`, `employees` or `products`; `k` is capped at 20 |
| `initialize_vector_store(rebuild=False)` | Loads `knowledge-base/`, splits it into 1000-character chunks, embeds them and saves `vector_db/`; keeps an existing store unless `rebuild=True` (needs your approval) |
| `cleanup_vector_store()` | Deletes `vector_db/` (needs your approval) |

## Evaluation

Each of the 150 questions in `evaluation/tests.jsonl` has keywords that the retrieved chunks should contain and a
reference answer. Categories: `direct_fact` (70), `temporal` (20), `spanning` (20), `comparative`, `numerical`,
`relationship` and `holistic` (10 each).

| Part | Metric | Meaning |
|---|---|---|
| Retrieval | MRR | How high the first chunk containing each keyword ranks (1 = first place) |
| Retrieval | nDCG | How well the chunks containing the keywords are ranked overall, in the top 10 |
| Retrieval | Keyword coverage | The share of keywords found in any of the top 10 chunks |
| Answer | Accuracy, completeness, relevance | 1–5 scores from an LLM judge comparing the answer with the reference answer, returned as structured output (`AnswerEval`) |

The tests run **concurrently**, 10 at a time by default (`EVAL_CONCURRENCY`). The judge call retries rate-limit and
other temporary errors (`NUM_RETRIES = 3` in `evaluation/eval.py`). A test that still fails is left out of the
averages and listed in the dashboard, so one failure doesn't stop the run. Lower `EVAL_CONCURRENCY` if your gateway or
provider rate-limits you.

## Notes

- **Chunk size:** `implementation/ingest.py` splits into 500-character chunks, `initialize_vector_store` into
  1000-character chunks, and both write the same `vector_db/`. Whichever ran last decides what the app, the agent and the
  evaluation search, so rebuild with the one you want to evaluate.
- **Same embedding model everywhere:** the store must be searched with the model that built it
  (`text-embedding-3-large`). Changing the model means rebuilding the store.
- **Retrieval-only context:** the model only sees what retrieval returns. The whole knowledge base is about 64k tokens, so
  answering with all of it in the prompt is a useful baseline to compare against.
