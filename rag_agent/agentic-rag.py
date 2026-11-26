"""Agentic RAG: an agent that answers questions about Insurellm by searching the knowledge base with its tools.

The agent decides when and what to search (search_knowledge_base), and can build (initialize_vector_store) or
delete (cleanup_vector_store) the vector store. Deleting the store, or rebuilding it, pauses for your approval.

Run:
    uv run agentic-rag.py

Settings (optional, from the environment; the repo-root .env supplies OPENAI_BASE_URL and OPENAI_API_KEY):
    RAG_MODEL   the chat model, by the name your gateway knows it (default gpt-6-luna)
"""

import os
import uuid
from collections.abc import Callable

from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from tools import TOOLS

load_dotenv(override=True)

MODEL = os.getenv("RAG_MODEL", "gpt-6-luna")

SYSTEM_PROMPT = """You are the Insurellm knowledge assistant. You answer questions about Insurellm, an insurance \
technology company: the company itself, its products, its contracts with clients and its employees.

How to answer:
- Search the knowledge base with search_knowledge_base before answering any question about Insurellm. \
Never answer from memory.
- Use doc_type to narrow a search when the question is clearly about one area: "company", "contracts", \
"employees" or "products".
- Split questions with several parts into several searches, one per part.
- If the results don't answer the question, search again with a different query or doc_type before giving up.
- Answer only from the passages you retrieved. If they don't contain the answer, say you don't know.
- Cite the files your answer comes from (metadata['source'], file name only).
- Be concise.

The vector store:
- If search_knowledge_base says the knowledge base is empty, call initialize_vector_store, then search again.
- Rebuild it (initialize_vector_store with rebuild=True) or delete it (cleanup_vector_store) only when the user \
explicitly asks. Both are checked with the user before they run."""


def build_agent(model: str = MODEL):
    """The agent: the chat model, the RAG tools, and an approval step before the store is deleted or rebuilt."""
    approval = HumanInTheLoopMiddleware(
        interrupt_on={
            "cleanup_vector_store": {"allowed_decisions": ["approve", "reject"]},
            "initialize_vector_store": {
                "allowed_decisions": ["approve", "reject"],
                # Only a rebuild needs approval; building an empty store doesn't delete anything
                "when": lambda request: bool(request.tool_call["args"].get("rebuild")),
            },
        }
    )
    return create_agent(
        ChatOpenAI(model=model),
        tools=TOOLS,
        system_prompt=SYSTEM_PROMPT,
        middleware=[approval],
        checkpointer=InMemorySaver(),  # keeps the conversation per thread_id, and lets a run pause for approval
    )


def _ask_in_terminal(action: dict) -> bool:
    """Ask in the terminal whether a paused tool call may run."""
    reply = input(f"\n⚠️  The agent wants to run {action['name']}({action['args']}). Allow it? [y/N] ")
    return reply.strip().lower() in {"y", "yes"}


def ask(agent, question: str, thread_id: str, approve: Callable[[dict], bool] = _ask_in_terminal) -> str:
    """Send a question to the agent and return its answer, asking `approve` about any paused tool call."""
    config = {"configurable": {"thread_id": thread_id}}
    result = agent.invoke({"messages": [{"role": "user", "content": question}]}, config, version="v2")

    while result.interrupts:
        decisions = []
        for action in result.interrupts[0].value["action_requests"]:
            if approve(action):
                decisions.append({"type": "approve"})
            else:
                decisions.append({"type": "reject", "message": "The user did not allow this."})
        result = agent.invoke(Command(resume={"decisions": decisions}), config, version="v2")

    answer = result.value["messages"][-1]
    return answer.text if isinstance(answer, AIMessage) else str(answer.content)


def main() -> None:
    agent = build_agent()
    thread_id = str(uuid.uuid4())  # one conversation per run
    print(f"Insurellm knowledge assistant ({MODEL}). Ask a question, or type 'exit' to quit.")
    while True:
        try:
            question = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if question.lower() in {"exit", "quit"}:
            break
        if question:
            print(f"\nAssistant: {ask(agent, question, thread_id)}")


if __name__ == "__main__":
    main()
