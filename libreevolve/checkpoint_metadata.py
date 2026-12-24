"""Offline, pure-data checkpoint identity metadata; never reads checkpoint bytes."""
import json
from collections import namedtuple


_FIELDS = ("version", "tokenizer", "base", "policy", "optimizer", "rollout",
           "reward_transform", "archive", "task", "evaluator")


class CheckpointMetadata(namedtuple("_CheckpointMetadata", _FIELDS)):
    __slots__ = ()

    def __init_subclass__(cls, **kwargs):
        raise TypeError("metadata type cannot be subclassed")

    def __new__(cls, version, tokenizer, base, policy, optimizer, rollout,
                reward_transform, archive, task, evaluator):
        values = (version, tokenizer, base, policy, optimizer, rollout,
                  reward_transform, archive, task, evaluator)
        if type(version) is not int or version != 1:
            raise ValueError("unsupported metadata version")
        for name, value in zip(_FIELDS[1:], values[1:]):
            if type(value) is not str or not value or value != value.strip() or len(value) > 256:
                raise ValueError(f"invalid {name} identity")
        return super().__new__(cls, *values)

    @classmethod
    def _make(cls, iterable):
        return cls(*iterable)

    def _replace(self, **changes):
        if not set(changes) <= set(_FIELDS):
            raise ValueError("unknown metadata field")
        return type(self)(**(self._asdict() | changes))

    def to_json(self):
        return json.dumps(self._asdict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    @classmethod
    def from_json(cls, text):
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate field")
                result[key] = value
            return result
        try:
            data = json.loads(text, object_pairs_hook=unique)
            if not isinstance(data, dict) or set(data) != set(_FIELDS):
                raise ValueError("incorrect metadata fields")
            return cls(**data)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid metadata") from exc

    def same_task(self, other):
        if type(other) is not CheckpointMetadata:
            raise TypeError("expected CheckpointMetadata")
        return (self.task, self.evaluator) == (other.task, other.evaluator)
