"""Exact finite base encoding checks for bounded vector prefixes."""

MAX_PAIR_COUNT = 100_000


def _invalid(reason, *, pair_count=None):
    return {
        "is_valid": False,
        "reason": reason,
        "dimension": None,
        "base": None,
        "pair_count": pair_count,
        "sum_count": None,
        "difference_count": None,
    }


def verify_finite_encoding(prefix, bound, *, max_pairs=MAX_PAIR_COUNT):
    """Verify that scalar encoding preserves distinct pair sums and differences.

    ``prefix`` must be a nonempty list or tuple of equally sized vectors. Each
    coordinate is an exact built-in integer in ``[0, bound]``. Pair enumeration
    is rejected before snapshotting vectors or allocating pair result sets when
    its square exceeds ``max_pairs``.
    """
    if type(bound) is not int or bound < 0:
        return _invalid("invalid_bound")
    if type(max_pairs) is not int or max_pairs <= 0:
        return _invalid("invalid_pair_limit")
    if type(prefix) is not list and type(prefix) is not tuple:
        return _invalid("invalid_prefix")
    size = len(prefix)
    if size == 0:
        return _invalid("empty_prefix", pair_count=0)
    pair_count = size * size
    if pair_count > max_pairs:
        return _invalid("pair_limit_exceeded", pair_count=pair_count)

    vectors = tuple(prefix)
    if len(vectors) != size:
        return _invalid("invalid_prefix")
    if any(type(vector) is not list and type(vector) is not tuple for vector in vectors):
        return _invalid("invalid_vector", pair_count=pair_count)
    vectors = tuple(tuple(vector) for vector in vectors)
    dimension = len(vectors[0])
    if dimension == 0:
        return _invalid("invalid_dimension", pair_count=pair_count)
    if any(len(vector) != dimension for vector in vectors):
        return _invalid("ragged_vectors", pair_count=pair_count)
    if any(type(value) is not int for vector in vectors for value in vector):
        return _invalid("invalid_coordinate", pair_count=pair_count)
    if any(value < 0 or value > bound for vector in vectors for value in vector):
        return _invalid("coordinate_out_of_range", pair_count=pair_count)

    base = 2 * bound + 1
    powers = tuple(base**index for index in range(dimension))
    encoded = tuple(
        sum(value * power for value, power in zip(vector, powers))
        for vector in vectors
    )

    vector_sums = {
        tuple(a + b for a, b in zip(left, right))
        for left in vectors
        for right in vectors
    }
    vector_differences = {
        tuple(a - b for a, b in zip(left, right))
        for left in vectors
        for right in vectors
    }
    scalar_sums = {left + right for left in encoded for right in encoded}
    scalar_differences = {left - right for left in encoded for right in encoded}

    encoded_sums = {
        sum(value * power for value, power in zip(vector, powers))
        for vector in vector_sums
    }
    encoded_differences = {
        sum(value * power for value, power in zip(vector, powers))
        for vector in vector_differences
    }
    sums_injective = (
        len(encoded_sums) == len(vector_sums) and encoded_sums == scalar_sums
    )
    differences_injective = (
        len(encoded_differences) == len(vector_differences)
        and encoded_differences == scalar_differences
    )
    valid = sums_injective and differences_injective
    return {
        "is_valid": valid,
        "reason": None if valid else "encoding_not_injective",
        "dimension": dimension,
        "base": base,
        "pair_count": pair_count,
        "sum_count": len(vector_sums),
        "difference_count": len(vector_differences),
    }
