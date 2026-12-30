"""U-daily-budget-partial-plan-07: a mail on which the model keeps failing is given up after three tries (SAC-4)."""

from __future__ import annotations

from app.core.resort_plan import MODEL_ATTEMPTS, ModelFailures

X, Y = "2:x", "1:y"


def _failed(times: int, mark: str) -> ModelFailures:
    failures = ModelFailures()
    for _ in range(times):
        failures = failures.after_failure(mark)
    return failures


def test_given_three_failures_on_one_mail_when_asked_then_it_is_given_up_and_not_before() -> None:
    assert MODEL_ATTEMPTS == 3
    assert not ModelFailures().gives_up(X)
    assert not _failed(2, X).gives_up(X)
    assert _failed(3, X).gives_up(X)
    assert _failed(4, X).gives_up(X)


def test_given_a_stored_count_when_read_after_a_restart_then_the_mail_is_still_given_up() -> None:
    before = _failed(3, X)

    assert ModelFailures(mark=before.mark, count=before.count).gives_up(X)


def test_given_two_failures_on_x_when_y_is_next_then_y_has_three_tries_of_its_own() -> None:
    failures = _failed(2, X)

    assert not failures.gives_up(Y)
    assert failures.after_failure(Y) == ModelFailures(mark=Y, count=1)
    assert _failed(3, X).gives_up(Y) is False
