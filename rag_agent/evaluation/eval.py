import asyncio
import math
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from dotenv import load_dotenv
from litellm import acompletion, completion
from pydantic import BaseModel, Field

from evaluation.test import TestQuestion, load_tests
from implementation.answer import aanswer_question, afetch_context, answer_question, fetch_context


load_dotenv(override=True)

MODEL = "openai/gpt-6-luna"
db_name = "vector_db"

# How many tests run at once (lower it if your gateway or provider rate-limits you)
MAX_CONCURRENCY = int(os.getenv("EVAL_CONCURRENCY", "10"))
# How many times LiteLLM retries a failed judge call (e.g. a 429 rate limit), with backoff
NUM_RETRIES = 3


class RetrievalEval(BaseModel):
    """Evaluation metrics for retrieval performance."""

    mrr: float = Field(description="Mean Reciprocal Rank - average across all keywords")
    ndcg: float = Field(description="Normalized Discounted Cumulative Gain (binary relevance)")
    keywords_found: int = Field(description="Number of keywords found in top-k results")
    total_keywords: int = Field(description="Total number of keywords to find")
    keyword_coverage: float = Field(description="Percentage of keywords found")


class AnswerEval(BaseModel):
    """LLM-as-a-judge evaluation of answer quality."""

    feedback: str = Field(
        description="Concise feedback on the answer quality, comparing it to the reference answer and evaluating based on the retrieved context"
    )
    accuracy: float = Field(
        description="How factually correct is the answer compared to the reference answer? 1 (wrong. any wrong answer must score 1) to 5 (ideal - perfectly accurate). An acceptable answer would score 3."
    )
    completeness: float = Field(
        description="How complete is the answer in addressing all aspects of the question? 1 (very poor - missing key information) to 5 (ideal - all the information from the reference answer is provided completely). Only answer 5 if ALL information from the reference answer is included."
    )
    relevance: float = Field(
        description="How relevant is the answer to the specific question asked? 1 (very poor - off-topic) to 5 (ideal - directly addresses question and gives no additional information). Only answer 5 if the answer is completely relevant to the question and gives no additional information."
    )


def calculate_mrr(keyword: str, retrieved_docs: list) -> float:
    """Calculate reciprocal rank for a single keyword (case-insensitive)."""
    keyword_lower = keyword.lower()
    for rank, doc in enumerate(retrieved_docs, start=1):
        if keyword_lower in doc.page_content.lower():
            return 1.0 / rank
    return 0.0


def calculate_dcg(relevances: list[int], k: int) -> float:
    """Calculate Discounted Cumulative Gain."""
    dcg = 0.0
    for i in range(min(k, len(relevances))):
        dcg += relevances[i] / math.log2(i + 2)  # i+2 because rank starts at 1
    return dcg


def calculate_ndcg(keyword: str, retrieved_docs: list, k: int = 10) -> float:
    """Calculate nDCG for a single keyword (binary relevance, case-insensitive)."""
    keyword_lower = keyword.lower()

    # Binary relevance: 1 if keyword found, 0 otherwise
    relevances = [
        1 if keyword_lower in doc.page_content.lower() else 0 for doc in retrieved_docs[:k]
    ]

    # DCG
    dcg = calculate_dcg(relevances, k)

    # Ideal DCG (best case: keyword in first position)
    ideal_relevances = sorted(relevances, reverse=True)
    idcg = calculate_dcg(ideal_relevances, k)

    return dcg / idcg if idcg > 0 else 0.0


def score_retrieval(test: TestQuestion, retrieved_docs: list, k: int = 10) -> RetrievalEval:
    """Score retrieved documents against a test's keywords: MRR, nDCG and keyword coverage."""
    # Calculate MRR (average across all keywords)
    mrr_scores = [calculate_mrr(keyword, retrieved_docs) for keyword in test.keywords]
    avg_mrr = sum(mrr_scores) / len(mrr_scores) if mrr_scores else 0.0

    # Calculate nDCG (average across all keywords)
    ndcg_scores = [calculate_ndcg(keyword, retrieved_docs, k) for keyword in test.keywords]
    avg_ndcg = sum(ndcg_scores) / len(ndcg_scores) if ndcg_scores else 0.0

    # Calculate keyword coverage
    keywords_found = sum(1 for score in mrr_scores if score > 0)
    total_keywords = len(test.keywords)
    keyword_coverage = (keywords_found / total_keywords * 100) if total_keywords > 0 else 0.0

    return RetrievalEval(
        mrr=avg_mrr,
        ndcg=avg_ndcg,
        keywords_found=keywords_found,
        total_keywords=total_keywords,
        keyword_coverage=keyword_coverage,
    )


def evaluate_retrieval(test: TestQuestion, k: int = 10) -> RetrievalEval:
    """
    Evaluate retrieval performance for a test question.

    Args:
        test: TestQuestion object containing question and keywords
        k: Number of top documents to retrieve (default 10)

    Returns:
        RetrievalEval object with MRR, nDCG, and keyword coverage metrics
    """
    return score_retrieval(test, fetch_context(test.question), k)


async def aevaluate_retrieval(test: TestQuestion, k: int = 10) -> RetrievalEval:
    """Async version of evaluate_retrieval."""
    return score_retrieval(test, await afetch_context(test.question), k)


def build_judge_messages(test: TestQuestion, generated_answer: str) -> list[dict]:
    """The LLM-as-a-judge prompt: the question, the generated answer and the reference answer."""
    judge_messages = [
        {
            "role": "system",
            "content": "You are an expert evaluator assessing the quality of answers. Evaluate the generated answer by comparing it to the reference answer. Only give 5/5 scores for perfect answers.",
        },
        {
            "role": "user",
            "content": f"""Question:
{test.question}

Generated Answer:
{generated_answer}

Reference Answer:
{test.reference_answer}

Please evaluate the generated answer on three dimensions:
1. Accuracy: How factually correct is it compared to the reference answer? Only give 5/5 scores for perfect answers.
2. Completeness: How thoroughly does it address all aspects of the question, covering all the information from the reference answer?
3. Relevance: How well does it directly answer the specific question asked, giving no additional information?

Provide detailed feedback and scores from 1 (very poor) to 5 (ideal) for each dimension. If the answer is wrong, then the accuracy score must be 1.""",
        },
    ]
    return judge_messages


def parse_judge_response(judge_response) -> AnswerEval:
    """Turn the judge's structured (JSON) reply into an AnswerEval."""
    content = judge_response.choices[0].message.content
    if not content:
        raise ValueError("The judge returned no content (refused, or the reply was cut off)")
    return AnswerEval.model_validate_json(content)


JUDGE_OPTIONS = dict(
    model=MODEL,
    extra_body={"reasoning_effort": "none"},
    response_format=AnswerEval,
    num_retries=NUM_RETRIES,
)


def evaluate_answer(test: TestQuestion) -> tuple[AnswerEval, str, list]:
    """
    Evaluate answer quality using LLM-as-a-judge.

    Args:
        test: TestQuestion object containing question and reference answer

    Returns:
        Tuple of (AnswerEval object, generated_answer string, retrieved_docs list)
    """
    generated_answer, retrieved_docs = answer_question(test.question)
    judge_response = completion(messages=build_judge_messages(test, generated_answer), **JUDGE_OPTIONS)
    return parse_judge_response(judge_response), generated_answer, retrieved_docs


async def aevaluate_answer(test: TestQuestion) -> tuple[AnswerEval, str, list]:
    """Async version of evaluate_answer: the RAG answer and the judge call don't block other tests."""
    generated_answer, retrieved_docs = await aanswer_question(test.question)
    judge_response = await acompletion(messages=build_judge_messages(test, generated_answer), **JUDGE_OPTIONS)
    return parse_judge_response(judge_response), generated_answer, retrieved_docs


async def run_all(
    evaluate: Callable[[TestQuestion], Awaitable[Any]], max_concurrency: int = MAX_CONCURRENCY
) -> AsyncIterator[tuple[TestQuestion, Any | None, Exception | None, float]]:
    """
    Run `evaluate` on every test, at most `max_concurrency` at a time.

    Yields (test, result, error, progress) as each test finishes, in the order they finish: result is None and
    error is set when that test failed, so one failure doesn't stop the run.
    """
    tests = load_tests()
    limit = asyncio.Semaphore(max_concurrency)

    async def run_one(test: TestQuestion):
        async with limit:
            try:
                return test, await evaluate(test), None
            except Exception as error:
                return test, None, error

    tasks = [asyncio.create_task(run_one(test)) for test in tests]
    try:
        for done, task in enumerate(asyncio.as_completed(tasks), start=1):
            test, result, error = await task
            yield test, result, error, done / len(tests)
    finally:
        # If the caller stops early (e.g. the run is cancelled in the UI), don't leave tests running
        for task in tasks:
            task.cancel()


async def evaluate_all_retrieval() -> AsyncIterator[tuple[TestQuestion, RetrievalEval | None, Exception | None, float]]:
    """Evaluate all retrieval tests concurrently."""
    async for item in run_all(aevaluate_retrieval):
        yield item


async def evaluate_all_answers() -> AsyncIterator[tuple[TestQuestion, AnswerEval | None, Exception | None, float]]:
    """Evaluate all answers concurrently; yields only the judge's AnswerEval for each test."""
    async for test, result, error, progress in run_all(aevaluate_answer):
        yield test, (result[0] if result else None), error, progress


def run_cli_evaluation(test_number: int):
    """Run evaluation for a specific test (CLI)."""
    # Load tests
    tests = load_tests()

    if test_number < 0 or test_number >= len(tests):
        print(f"Error: test_row_number must be between 0 and {len(tests) - 1}")
        sys.exit(1)

    # Get the test
    test = tests[test_number]

    # Print test info
    print(f"\n{'=' * 80}")
    print(f"Test #{test_number}")
    print(f"{'=' * 80}")
    print(f"Question: {test.question}")
    print(f"Keywords: {test.keywords}")
    print(f"Category: {test.category}")
    print(f"Reference Answer: {test.reference_answer}")

    # Retrieval Evaluation
    print(f"\n{'=' * 80}")
    print("Retrieval Evaluation")
    print(f"{'=' * 80}")

    retrieval_result = evaluate_retrieval(test)

    print(f"MRR: {retrieval_result.mrr:.4f}")
    print(f"nDCG: {retrieval_result.ndcg:.4f}")
    print(f"Keywords Found: {retrieval_result.keywords_found}/{retrieval_result.total_keywords}")
    print(f"Keyword Coverage: {retrieval_result.keyword_coverage:.1f}%")

    # Answer Evaluation
    print(f"\n{'=' * 80}")
    print("Answer Evaluation")
    print(f"{'=' * 80}")

    answer_result, generated_answer, retrieved_docs = evaluate_answer(test)

    print(f"\nGenerated Answer:\n{generated_answer}")
    print(f"\nFeedback:\n{answer_result.feedback}")
    print("\nScores:")
    print(f"  Accuracy: {answer_result.accuracy:.2f}/5")
    print(f"  Completeness: {answer_result.completeness:.2f}/5")
    print(f"  Relevance: {answer_result.relevance:.2f}/5")
    print(f"\n{'=' * 80}\n")


def main():
    """CLI to evaluate a specific test by row number."""
    if len(sys.argv) != 2:
        print("Usage: uv run python -m evaluation.eval <test_row_number>")
        sys.exit(1)

    try:
        test_number = int(sys.argv[1])
    except ValueError:
        print("Error: test_row_number must be an integer")
        sys.exit(1)

    run_cli_evaluation(test_number)


if __name__ == "__main__":
    main()