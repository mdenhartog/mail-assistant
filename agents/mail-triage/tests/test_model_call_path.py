"""U-daily-budget-partial-plan-05, criterion 6 (SAC-18): every call to the model goes through the spend path."""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.adapters.judge_anthropic import BudgetSpent, ModelPoster
from tests.fakes.memory_budget import MemoryBudget

APP = Path(__file__).resolve().parents[1] / "app"
POSTER = "adapters/judge_anthropic.py"
PROVIDER_MARKS = ("api.anthropic.com", "x-api-key", "anthropic-version")


def _sources() -> dict[str, str]:
    return {p.relative_to(APP).as_posix(): p.read_text(encoding="utf-8") for p in APP.rglob("*.py")}


def test_given_the_code_when_scanned_then_only_the_poster_knows_how_to_reach_the_model() -> None:
    assert [name for name, text in _sources().items() if any(mark in text for mark in PROVIDER_MARKS)] == [POSTER]


def test_given_the_code_when_scanned_then_no_model_library_is_imported() -> None:
    for name, text in _sources().items():
        for node in ast.walk(ast.parse(text)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            names += [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            assert not [n for n in names if n.split(".")[0] in {"anthropic", "openai", "litellm", "strands"}], name


def test_given_the_poster_when_read_then_it_sends_at_one_place_right_after_the_spend() -> None:
    tree = ast.parse(_sources()[POSTER])
    calls = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert calls.count("self._client.post") == 1
    assert calls.count("self._budget.try_spend") == 1


@pytest.mark.parametrize("limit", [0, 1, 2])
async def test_given_a_budget_of_n_calls_when_the_model_keeps_failing_then_n_requests_are_sent(limit: int) -> None:
    sent: list[httpx.Request] = []

    def model(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(503)

    async def no_sleep(_seconds: float) -> None:
        return None

    client = httpx.AsyncClient(transport=httpx.MockTransport(model))
    poster = ModelPoster(client, SecretStr("k"), MemoryBudget(limit), sleep=no_sleep)

    with pytest.raises(BudgetSpent):
        await poster.post({})

    assert len(sent) == limit
