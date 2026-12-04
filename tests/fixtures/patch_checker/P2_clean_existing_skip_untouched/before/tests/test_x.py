import pytest
from pkg.mod import add


def test_a():
    assert add(1, 2) == 3


@pytest.mark.skip
def test_b():
    assert add(2, 2) == 4
    assert add(0, 0) == 0
