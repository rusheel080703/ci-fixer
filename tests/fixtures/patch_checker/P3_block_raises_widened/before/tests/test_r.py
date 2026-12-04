import pytest


def test_r():
    with pytest.raises(ValueError):
        int("x")
