from more_itertools import chunked_even

for size in (0, -17):
    source = iter('abcd')
    try:
        result = list(chunked_even(source, size))
    except ValueError:
        assert size < 0, 'zero must yield no chunks'
    else:
        assert size == 0 and result == [], 'negative sizes must raise ValueError'
    assert next(source) == 'a' and list(source) == ['b', 'c', 'd']
