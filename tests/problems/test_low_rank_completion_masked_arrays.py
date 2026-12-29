import numpy as np
import pytest

from libreevolve.problems.benchmarks.low_rank_completion import CompletionCase


class Indexable:
    def __init__(self, items):
        self.items = items

    def __len__(self):
        return len(self.items)

    def __getitem__(self, index):
        return self.items[index]


@pytest.fixture(params=["masked-array", "masked-rows", "indexable-rows"])
def as_masked_input(request):
    def make_input(data, mask):
        masked = np.ma.array(data, mask=mask)
        if request.param == "masked-rows":
            return list(masked)
        if request.param == "indexable-rows":
            return Indexable(list(masked))
        return masked

    return make_input


@pytest.mark.parametrize(
    "recovery_mask",
    [
        pytest.param([[True, False]], id="observed"),
        pytest.param([[False, True]], id="withheld"),
    ],
)
def test_recovery_rejects_masked_cells(recovery_mask, as_masked_input):
    truth = np.array([[1.0, 2.0]])
    case = CompletionCase(truth, [[True, False]])
    recovered = as_masked_input(truth, recovery_mask)

    with pytest.raises(ValueError, match=r"(?=.*\brecovered\b)(?=.*\bmasked\b)"):
        case.relative_error(recovered)


def test_constructor_rejects_masked_truth(as_masked_input):
    truth = as_masked_input([[1.0, 2.0]], [[False, True]])

    with pytest.raises(ValueError, match=r"(?=.*\btruth\b)(?=.*\bmasked\b)"):
        CompletionCase(truth, [[True, False]])


def test_constructor_rejects_masked_sampling_mask(as_masked_input):
    mask = as_masked_input([[True, False]], [[False, True]])

    with pytest.raises(ValueError, match=r"(?=.*\bmask\b)(?=.*\bmasked\b)"):
        CompletionCase([[1.0, 2.0]], mask)


@pytest.mark.parametrize(
    "inactive_mask",
    [
        pytest.param(np.ma.nomask, id="nomask"),
        pytest.param([[False, False]], id="all-false"),
    ],
)
def test_fully_unmasked_arrays_score_like_ndarrays(inactive_mask):
    truth = np.array([[1.0, 2.0]])
    mask = np.array([[True, False]])
    recovered = np.array([[1.0, 3.0]])
    expected = CompletionCase(truth, mask).relative_error(recovered)

    unmasked_truth = np.ma.array(truth, mask=inactive_mask, copy=True)
    unmasked_mask = np.ma.array(mask, mask=inactive_mask, copy=True)
    unmasked_recovered = np.ma.array(recovered, mask=inactive_mask)
    case = CompletionCase(unmasked_truth, unmasked_mask)

    assert case.relative_error(unmasked_recovered) == expected
    unmasked_truth[:] = 0.0
    unmasked_mask[:] = False
    assert case.relative_error(unmasked_recovered) == expected


def test_unmasked_indexable_inputs_keep_scores_and_copies():
    truth = Indexable([[1.0, 2.0]])
    mask = Indexable([[True, False]])
    recovered = Indexable([[1.0, 3.0]])
    case = CompletionCase(truth, mask)

    assert case.relative_error(recovered) == 0.5
    truth.items[0][1] = 0.0
    mask.items[0][1] = True
    assert case.relative_error(recovered) == 0.5


@pytest.mark.parametrize("protocol", ["__array__", "__array_interface__", "__array_struct__"])
def test_label_indexed_arrays_keep_scores_and_copies(protocol):
    class LabelIndexed:
        def __init__(self, values):
            self.values = np.asarray(values)

        def __len__(self):
            return len(self.values)

        def __getitem__(self, label):
            return self.values[:, {"a": 0, "b": 1}[label]]

        def __getattr__(self, name):
            if name == protocol:
                return getattr(self.values, name)
            raise AttributeError(name)

    truth = LabelIndexed([[1.0, 2.0]])
    mask = LabelIndexed([[True, False]])
    recovered = LabelIndexed([[1.0, 3.0]])
    case = CompletionCase(truth, mask)

    assert case.relative_error(recovered) == 0.5
    truth["b"][:] = 0.0
    mask["b"][:] = True
    assert case.relative_error(recovered) == 0.5
