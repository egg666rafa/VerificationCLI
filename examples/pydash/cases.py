"""Known PyDash correction 050bbdf432. Replay the four original development candidates."""
import pytest
import pydash


def pair(a, b):
    return [a, b]


@pytest.mark.parametrize('args, expected', [
    pytest.param(([3, 1, 2], None), 2, id='last-value'),
    pytest.param(([1, 3, 2], pair), [[2, 3], 1], id='right-to-left'),
    pytest.param(([1, 3, 2], pair, 0), [[[0, 2], 3], 1], id='with-seed'),
    pytest.param(({'a': 1, 'b': 2, 'c': 3}, pair, 0), [[[0, 3], 2], 1], id='mapping'),
])
def test_reduce_right_order(args, expected):
    assert pydash.reduce_right(*args) == expected
