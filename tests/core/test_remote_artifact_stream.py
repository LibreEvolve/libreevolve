import copy
import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace

import pytest

from libreevolve.core.candidate import CandidateWorkspace, workspace_tree_sha256
from libreevolve.core.remote_artifact_stream import (
    ArtifactStreamStore,
    MissingChunksResponse,
    NegotiateBlobsRequest,
    WorkspaceBlobManifest,
)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def test_chunking_identity_and_round_trip():
    files = {"z.bin": b"abab\xff", "main.py": "a€b", "empty": b"", "repeat": b"abab"}
    manifest = WorkspaceBlobManifest.from_files(files, chunk_size=2)
    record = manifest.to_dict()
    assert record == WorkspaceBlobManifest.from_files(dict(reversed(list(files.items()))), chunk_size=2).to_dict()
    assert WorkspaceBlobManifest.from_dict(json.loads(json.dumps(record))).to_dict() == record
    entries = {item["path"]: item for item in record["files"]}
    assert entries["main.py"]["chunks"] == [digest(b"a\xe2"), digest(b"\x82\xac"), digest(b"b")]
    assert entries["repeat"]["chunks"] == [digest(b"ab"), digest(b"ab")]
    assert entries["empty"]["chunks"] == []
    assert entries["z.bin"]["sha256"] == digest(b"abab\xff")
    assert record["tree_sha256"] == workspace_tree_sha256(CandidateWorkspace(files=files))
    assert record["total_bytes"] == 14
    assert record["chunk_count"] == 8


@pytest.mark.parametrize("files", [{"../x": "x"}, {"A": "x", "a": "y"}, {"a": "x", "a/b": "y"}, {"é": "x", "e\u0301": "y"}])
def test_unsafe_paths_and_collisions(files):
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_files(files)


@pytest.mark.parametrize("kwargs", [{"chunk_size": 0}, {"chunk_size": True}, {"chunk_size": -1}, {"max_files": 0}, {"max_bytes": 1}, {"max_chunks": 1, "chunk_size": 1}])
def test_build_limits(kwargs):
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_files({"main.py": "abc"}, **kwargs)


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(total_bytes=0),
    lambda r: r.update(chunk_count=0),
    lambda r: r.update(tree_sha256="0" * 64),
    lambda r: r.update(schema="bad"),
    lambda r: r.update(extra=True),
    lambda r: r["files"][0].update(size=3),
    lambda r: r["files"][0].update(chunks=["bad"]),
    lambda r: r["files"][0].update(path="../x"),
    lambda r: r["files"][0].update(sha256="A" * 64),
    lambda r: r["files"].append(copy.deepcopy(r["files"][0])),
])
def test_reader_rejects_inconsistent_records(mutate):
    record = WorkspaceBlobManifest.from_files({"main.py": "ab"}, chunk_size=2).to_dict()
    mutate(record)
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_reader_enforces_local_limits_and_canonical_order():
    record = WorkspaceBlobManifest.from_files({"a": "a", "b": "b"}, chunk_size=1).to_dict()
    for limits in ({"max_files": 1}, {"max_bytes": 1}, {"max_chunks": 1}):
        with pytest.raises(ValueError):
            WorkspaceBlobManifest.from_dict(record, **limits)
    record["files"].reverse()
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_builder_snapshots_mutable_values_before_fetching_next_file():
    class ChangingMapping(Mapping):
        def __init__(self):
            self.buffer = bytearray(b"a")

        def __iter__(self):
            return iter(("a", "b"))

        def __len__(self):
            return 2

        def __getitem__(self, key):
            if key == "a":
                return self.buffer
            if key == "b":
                self.buffer.extend(b"bc")
                return bytearray()
            raise KeyError(key)

    manifest = WorkspaceBlobManifest.from_files(
        ChangingMapping(), chunk_size=1, max_bytes=1, max_chunks=1
    )
    record = manifest.to_dict()
    assert record["total_bytes"] == record["chunk_count"] == 1
    assert record["files"][0]["sha256"] == digest(b"a")
    assert record["files"][0]["chunks"] == [digest(b"a")]
    assert WorkspaceBlobManifest.from_dict(record, max_bytes=1, max_chunks=1) == manifest


@pytest.mark.parametrize("refs", [[digest(b"")], [digest(b"a"), digest(b"b")]])
def test_reader_rejects_positive_size_with_empty_file_digest(refs):
    record = WorkspaceBlobManifest.from_files({"a": b""}, chunk_size=1).to_dict()
    record.update(total_bytes=len(refs), chunk_count=len(refs))
    record["files"][0].update(size=len(refs), chunks=refs)
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_reader_rejects_empty_digest_in_multichunk_file():
    record = WorkspaceBlobManifest.from_files({"a": b"ab"}, chunk_size=1).to_dict()
    record["files"][0]["chunks"][1] = digest(b"")
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_builder_limits_growing_mapping():
    class GrowingMapping(dict):
        def items(self):
            self["b"] = b""
            return super().items()

    with pytest.raises(ValueError, match="file count"):
        WorkspaceBlobManifest.from_files(
            GrowingMapping(a=b""), max_files=1, max_bytes=0, max_chunks=0
        )


class GrowingList(list):
    def __iter__(self):
        self.append(dict(self[-1], path="b") if isinstance(self[-1], dict) else self[-1])
        return super().__iter__()


@pytest.mark.parametrize("field", ["files", "chunks"])
def test_reader_limits_growing_lists(field):
    content = b"" if field == "files" else b"a"
    record = WorkspaceBlobManifest.from_files({"a": content}, chunk_size=1).to_dict()
    if field == "files":
        record[field] = GrowingList(record[field])
    else:
        record["files"][0][field] = GrowingList([digest(b"a")])
    with pytest.raises(ValueError, match="manifest exceeds limits|chunk count"):
        WorkspaceBlobManifest.from_dict(record, max_files=1, max_chunks=1)


def test_reader_rejects_files_list_that_hides_duplicate():
    class HiddenDuplicate(list):
        def __iter__(self):
            return iter(self[:1])

    record = WorkspaceBlobManifest.from_files({"a": b"a"}).to_dict()
    record["files"] = HiddenDuplicate(record["files"] * 2)
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_reader_rejects_chunks_list_that_substitutes_digest():
    class SubstitutedChunk(list):
        def __iter__(self):
            return iter([digest(b"a")])

    record = WorkspaceBlobManifest.from_files({"a": b"a"}).to_dict()
    record["files"][0]["chunks"] = SubstitutedChunk(["invalid"])
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


@pytest.mark.parametrize("files, replacement", [
    ({"a": b"abc"}, b"ab"),
    ({"a": b"abcd", "b": b"efg"}, b"ab"),
    ({"a": b"abcd", "b": b"efgh"}, b"abcd"),
    ({"a": b"abc", "b": b"defg"}, b"c"),
])
def test_reader_rejects_conflicting_digest_lengths(files, replacement):
    record = WorkspaceBlobManifest.from_files(files, chunk_size=2).to_dict()
    record["files"][-1]["chunks"][-1] = digest(replacement)
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_repeated_file_digest_requires_same_ordered_chunks():
    manifest = WorkspaceBlobManifest.from_files({"a": b"abcd", "b": b"abcd"}, chunk_size=2)
    record = manifest.to_dict()
    assert WorkspaceBlobManifest.from_dict(record) == manifest
    record["files"][1]["chunks"].reverse()
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_identical_chunks_require_same_file_digest():
    record = WorkspaceBlobManifest.from_files({"a": b"abcd", "b": b"efgh"}, chunk_size=2).to_dict()
    record["files"][1]["chunks"] = record["files"][0]["chunks"].copy()
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


@pytest.mark.parametrize("base", [bytes, bytearray])
def test_binary_subclass_uses_underlying_buffer(base):
    class MisleadingBuffer(base):
        def __len__(self):
            return 1

        def __bytes__(self):
            return b"ab"

    limits = dict(max_bytes=1, max_chunks=1)
    manifest = WorkspaceBlobManifest.from_files(
        {"a": MisleadingBuffer(b"a")}, chunk_size=1, **limits
    )
    assert manifest == WorkspaceBlobManifest.from_files({"a": b"a"}, chunk_size=1)
    assert WorkspaceBlobManifest.from_dict(manifest.to_dict(), **limits) == manifest


@pytest.mark.parametrize("base", [bytes, bytearray])
@pytest.mark.parametrize("limit", [{"max_bytes": 2}, {"max_chunks": 2}])
def test_binary_subclass_cannot_hide_excess_bytes(base, limit):
    class UnderreportedBuffer(base):
        def __len__(self):
            return 1

        def __bytes__(self):
            return b"a"

    with pytest.raises(ValueError, match="manifest limits"):
        WorkspaceBlobManifest.from_files(
            {"a": b"x", "b": UnderreportedBuffer(b"ab")}, chunk_size=1, **limit
        )


@pytest.mark.parametrize("base", [bytes, bytearray])
def test_binary_subclass_cannot_substitute_buffer(base):
    class SubstituteBuffer(base):
        def __buffer__(self, flags):
            return memoryview(b"x")

    files = {"a": SubstituteBuffer(b"abc")}
    with pytest.raises(ValueError, match="manifest limits"):
        WorkspaceBlobManifest.from_files(files, chunk_size=1, max_bytes=1)
    with pytest.raises(ValueError, match="manifest limits"):
        WorkspaceBlobManifest.from_files(files, chunk_size=1, max_chunks=1)

    manifest = WorkspaceBlobManifest.from_files(files, chunk_size=1, max_bytes=3, max_chunks=3)
    assert manifest == WorkspaceBlobManifest.from_files({"a": b"abc"}, chunk_size=1)


def test_text_subclass_uses_underlying_utf8():
    class MisleadingText(str):
        def __iter__(self):
            return iter("a")

        def encode(self, encoding):
            return b"ab"

    files = {"a": MisleadingText("€")}
    with pytest.raises(ValueError, match="manifest limits"):
        WorkspaceBlobManifest.from_files(files, max_bytes=2)
    manifest = WorkspaceBlobManifest.from_files(files, chunk_size=1)
    assert manifest == WorkspaceBlobManifest.from_files({"a": "€"}, chunk_size=1)
    assert WorkspaceBlobManifest.from_dict(manifest.to_dict()) == manifest


def test_builder_rejects_chunk_size_that_inflates_budget():
    class ChunkSize(int):
        def __rmul__(self, remaining):
            return 2

    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_files({"a": b"ab"}, chunk_size=ChunkSize(1), max_chunks=1)


def test_reader_rejects_size_that_hides_bytes():
    class Size(int):
        def __radd__(self, total):
            return 0

    record = WorkspaceBlobManifest.from_files({"a": b"a"}).to_dict()
    record["files"][0]["size"] = Size(1)
    record["total_bytes"] = 0
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record, max_bytes=0)


@pytest.mark.parametrize("limit", ["max_files", "max_bytes", "max_chunks"])
def test_manifest_rejects_integer_subclass_limits(limit):
    class Limit(int):
        pass

    limits = {limit: Limit(1)}
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_files({}, **limits)
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(WorkspaceBlobManifest.from_files({}).to_dict(), **limits)


def test_reader_rejects_duplicate_empty_paths_with_overridden_order():
    class Path(str):
        def __le__(self, other):
            return False

    record = WorkspaceBlobManifest.from_files({"a": b""}).to_dict()
    record["files"].append(dict(record["files"][0], path=Path("a")))
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_builder_rejects_path_that_overrides_normalization():
    class Path(str):
        def replace(self, old, new):
            return "a"

    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_files({Path("../a"): b""})


@pytest.mark.parametrize("field", ["schema", "tree_sha256", "chunk"])
def test_reader_rejects_strings_that_override_consistency_checks(field):
    class AlwaysMatches(str):
        def __ne__(self, other):
            return False

    record = WorkspaceBlobManifest.from_files({"a": b"a"}).to_dict()
    if field == "chunk":
        record["files"][0]["chunks"][0] = AlwaysMatches(digest(b"b"))
    else:
        record[field] = AlwaysMatches(digest(b"b"))
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


@pytest.mark.parametrize("field", ["total_bytes", "size"])
def test_reader_rejects_keys_that_impersonate_required_fields(field):
    class Alias(str):
        def __hash__(self):
            return hash(field)

        def __eq__(self, other):
            return other == field

    record = WorkspaceBlobManifest.from_files({"a": b"a"}).to_dict()
    target = record if field == "total_bytes" else record["files"][0]
    target[Alias("unknown")] = target.pop(field)
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(record)


def test_reader_rejects_dictionary_that_hides_extra_fields():
    class HiddenField(dict):
        def __iter__(self):
            return (key for key in super().__iter__() if key != "extra")

    record = WorkspaceBlobManifest.from_files({}).to_dict()
    with pytest.raises(ValueError):
        WorkspaceBlobManifest.from_dict(HiddenField(record, extra=True))


def test_second_generation_uploads_only_changed_tail(monkeypatch):
    store = ArtifactStreamStore()
    uploads = []
    upload = store.upload

    def record(request, chunks):
        uploads.append(chunks.copy())
        return upload(request, chunks)

    monkeypatch.setattr(store, "upload", record)
    files = {"asset.bin": b"\xffPNGDATA!", "main.py": "keepold", "sibling.py": b"util", "empty": b""}
    first = store.transfer(files, chunk_size=4)
    assert (first.bytes_sent, first.bytes_saved) == (20, 0)
    assert uploads[0] == {digest(c): c for c in (b"\xffPNG", b"DATA", b"!", b"keep", b"old", b"util")}

    files["main.py"] = "keepnew"
    request = NegotiateBlobsRequest(WorkspaceBlobManifest.from_files(files, chunk_size=4))
    assert store.negotiate(request) == MissingChunksResponse((digest(b"new"),))
    second = store.transfer(files, chunk_size=4)
    assert uploads[1] == {digest(b"new"): b"new"}
    assert second.uploaded_chunks == (digest(b"new"),)
    assert (second.bytes_sent, second.bytes_saved) == (3, 17)
    assert second.files == {**files, "main.py": b"keepnew"}
    assert second.tree_sha256 == workspace_tree_sha256(CandidateWorkspace(files=files))
    assert first.tree_sha256 != second.tree_sha256
    again = store.transfer(files, chunk_size=4)
    assert uploads[2] == {}
    assert (again.bytes_sent, again.bytes_saved) == (0, 20)
    assert (store.cache_bytes, store.cache_chunks) == (23, 7)


def test_repeated_references_and_binary_snapshot_are_accounted_once():
    store = ArtifactStreamStore()
    buffer = bytearray(b"abab")
    result = store.transfer({"a": buffer, "b": "ab", "c": "€"}, chunk_size=2)
    buffer.clear()
    assert result.files == {"a": b"abab", "b": b"ab", "c": "€".encode()}
    assert result.uploaded_chunks == (digest(b"ab"), digest(b"\xe2\x82"), digest(b"\xac"))
    assert (result.bytes_sent, result.bytes_saved) == (5, 4)
    assert (store.cache_chunks, store.cache_bytes) == (3, 5)
    assert store.transfer({"renamed": "ab"}).bytes_sent == 0
    empty = store.transfer({})
    assert empty.files == {} and empty.bytes_saved == empty.bytes_sent == 0


def test_lru_refresh_byte_eviction_and_working_set_larger_than_cache():
    store = ArtifactStreamStore(max_cache_bytes=4)
    store.transfer({"f": b"aabb"}, chunk_size=2)
    store.transfer({"f": b"aa"})  # refresh aa, making bb oldest
    request = NegotiateBlobsRequest(WorkspaceBlobManifest.from_files({"f": b"aabbcc"}, chunk_size=2))
    assert store.negotiate(request).missing_chunks == (digest(b"cc"),)  # read only
    store.transfer({"f": b"cc"})
    assert store.negotiate(request).missing_chunks == (digest(b"bb"),)
    assert (store.cache_bytes, store.cache_chunks) == (4, 2)
    # Inserting bb first would evict aa, which is still needed in this tree.
    result = store.transfer({"f": b"bbaacc"}, chunk_size=2)
    assert result.files == {"f": b"bbaacc"}
    assert (result.bytes_sent, result.bytes_saved) == (2, 4)
    assert store.negotiate(request).missing_chunks == (digest(b"bb"),)
    store.transfer({"f": b"xyz"})
    assert (store.cache_bytes, store.cache_chunks) == (3, 1)
    store.transfer({"f": b"oversized"})
    assert store.transfer({"f": b"xyz"}).bytes_saved == 3


def test_lru_chunk_limit_tracks_last_reference_including_repeats():
    store = ArtifactStreamStore(max_cache_chunks=1)
    result = store.transfer({"f": b"aba"}, chunk_size=1)
    assert (result.bytes_sent, result.bytes_saved) == (2, 1)
    assert (store.cache_chunks, store.cache_bytes) == (1, 1)
    assert store.transfer({"f": b"a"}).bytes_sent == 0


@pytest.mark.parametrize("limit", ["max_cache_bytes", "max_cache_chunks"])
def test_cache_limits_are_nonnegative_plain_integers(limit):
    for invalid in (False, -1, 1.5, "1"):
        with pytest.raises(ValueError, match=limit):
            ArtifactStreamStore(**{limit: invalid})
    store = ArtifactStreamStore(**{limit: 0})
    for _ in range(2):
        assert store.transfer({"a": b"abc"}).bytes_sent == 3
        assert store.cache_bytes == store.cache_chunks == 0


def test_corrupt_upload_or_file_digest_does_not_change_cache():
    store = ArtifactStreamStore(max_cache_bytes=4)
    store.transfer({"seed": b"seed"})
    manifest = WorkspaceBlobManifest.from_files({"f": b"abcd"}, chunk_size=2)
    request = NegotiateBlobsRequest(manifest)
    chunks = {digest(b"ab"): b"ab", digest(b"cd"): b"XX"}
    with pytest.raises(ValueError, match="chunk digest mismatch"):
        store.upload(request, chunks)
    # Reordered references have valid sizes and individual digests, but the
    # actual file does not match the digest committed by the manifest.
    record = manifest.to_dict()
    record["files"][0]["chunks"].reverse()
    wrong = NegotiateBlobsRequest(WorkspaceBlobManifest.from_dict(record))
    chunks[digest(b"cd")] = b"cd"
    with pytest.raises(ValueError, match="file digest mismatch"):
        store.upload(wrong, chunks)
    assert store.negotiate(request).missing_chunks == tuple(chunks)
    assert store.transfer({"seed": b"seed"}).bytes_sent == 0
    assert store.upload(request, chunks).files == {"f": b"abcd"}


def test_cached_chunk_is_verified_on_reuse():
    store = ArtifactStreamStore()
    store.transfer({"a": b"ab"})
    store._cache[digest(b"ab")] = b"xx"
    with pytest.raises(ValueError, match="chunk digest mismatch"):
        store.transfer({"b": b"ab"})


@pytest.mark.parametrize("chunks", [
    {}, {digest(b"ab"): b"a"}, {digest(b"ab"): bytearray(b"ab")},
    {digest(b"ab"): b"ab", digest(b"x"): b"x"}, {"invalid": b"ab"}, [],
])
def test_upload_requires_exact_delta_and_immutable_payloads(chunks):
    store = ArtifactStreamStore()
    request = NegotiateBlobsRequest(WorkspaceBlobManifest.from_files({"f": b"ab"}))
    with pytest.raises(ValueError):
        store.upload(request, chunks)
    assert store.cache_chunks == store.cache_bytes == 0


def test_stale_delta_is_rejected_after_eviction_or_fill():
    store = ArtifactStreamStore(max_cache_chunks=1)
    request = NegotiateBlobsRequest(WorkspaceBlobManifest.from_files({"f": b"a"}))
    store.transfer({"f": b"a"})
    with pytest.raises(ValueError, match="exactly"):
        store.upload(request, {digest(b"a"): b"a"})
    assert store.negotiate(request).missing_chunks == ()
    store.transfer({"f": b"b"})
    with pytest.raises(ValueError, match="exactly"):
        store.upload(request, {})


def test_store_validates_direct_manifest_inputs_and_local_limits():
    store = ArtifactStreamStore()
    manifest = WorkspaceBlobManifest.from_files({"f": b"ab"})
    entry = manifest.files[0]
    for invalid in (
        None, replace(manifest, tree_sha256="0" * 64),
        replace(manifest, files=(replace(entry, path="../f"),)),
        replace(manifest, files=(replace(entry, chunks=list(entry.chunks)),)),
        replace(manifest, files=[entry]),
        WorkspaceBlobManifest.from_files({str(i): b"" for i in range(257)}, max_files=257),
    ):
        request = NegotiateBlobsRequest(invalid)
        with pytest.raises(ValueError):
            store.negotiate(request)
        with pytest.raises(ValueError):
            store.upload(request, {digest(b"ab"): b"ab"})
    with pytest.raises(ValueError):
        store.transfer({"../f": b"ab"})
    with pytest.raises(ValueError):
        store.transfer({"f": b"ab"}, chunk_size=True)
    assert store.cache_bytes == 0
