"""Offline, pure-data checkpoint identity metadata; never reads checkpoint bytes."""
import json
from dataclasses import dataclass, fields


@dataclass(frozen=True, slots=True)
class CheckpointMetadata:
    version: int
    tokenizer: str
    base: str
    policy: str
    optimizer: str
    rollout: str
    reward_transform: str
    archive: str
    task: str
    evaluator: str

    def __setstate__(self, state):
        raise TypeError("metadata cannot be mutated")

    def __post_init__(self):
        if type(self.version) is not int or self.version != 1:
            raise ValueError("unsupported metadata version")
        for field in fields(self)[1:]:
            value = getattr(self, field.name)
            if type(value) is not str or not value or value != value.strip() or len(value) > 256:
                raise ValueError(f"invalid {field.name} identity")

    def to_json(self):
        return json.dumps({field.name: getattr(self, field.name) for field in fields(self)}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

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
            if not isinstance(data, dict) or set(data) != {f.name for f in fields(cls)}:
                raise ValueError("incorrect metadata fields")
            return cls(**data)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid metadata") from exc

    def same_task(self, other):
        if not isinstance(other, CheckpointMetadata):
            raise TypeError("expected CheckpointMetadata")
        return (self.task, self.evaluator) == (other.task, other.evaluator)
