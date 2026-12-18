"""Two independent regression inputs for distinct_permutations."""
from itertools import permutations

from more_itertools import distinct_permutations


def test_interleaved():
    values = ['a', 1, 2, 'a', 3]
    expected = set(permutations(values))
    actual = list(distinct_permutations(values))
    assert len(actual) == len(expected)
    assert set(actual) == expected


def test_unhashable_length_one():
    result = list(distinct_permutations([[1], [1], [2]], r=1))
    assert sorted(result) == [([1],), ([2],)]
