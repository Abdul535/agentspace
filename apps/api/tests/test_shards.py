"""CI's split of this suite over several machines (`--shard i/n` in conftest.py, ADR-111)."""

from types import SimpleNamespace
from typing import Any

import pytest
from conftest import pytest_collection_modifyitems


def shard(tests: list[Any], which: str) -> list[Any]:
    """The tests that `--shard {which}` keeps of `tests`."""
    kept = list(tests)
    # TS: an object literal with just the members the hook uses.
    config: Any = SimpleNamespace(
        getoption=lambda _: which, hook=SimpleNamespace(pytest_deselected=lambda items: deselected.extend(items))
    )
    deselected: list[Any] = []
    pytest_collection_modifyitems(config, kept)
    assert sorted(kept + deselected) == tests
    return kept


@pytest.mark.parametrize("count", [0, 1, 3, 4, 10])
def test_the_shards_run_every_test_once_between_them(count: int) -> None:
    tests = list(range(count))
    ran = [test for index in range(1, 5) for test in shard(tests, f"{index}/4")]
    assert sorted(ran) == tests


@pytest.mark.parametrize("which", ["0/4", "5/4"])
def test_a_shard_that_does_not_exist_is_refused(which: str) -> None:
    with pytest.raises(pytest.UsageError):
        shard([1, 2, 3], which)
