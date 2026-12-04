from more_itertools import chunked_even


source = iter([10, 20, 30])
assert list(chunked_even(source, 0)) == []
assert list(source) == [10, 20, 30]

source = iter([40, 50, 60])
try:
    list(chunked_even(source, -2))
except ValueError:
    pass
else:
    raise AssertionError("a negative chunk size must raise ValueError")
assert list(source) == [40, 50, 60]
