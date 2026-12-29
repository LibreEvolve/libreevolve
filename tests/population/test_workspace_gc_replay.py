import json
import shutil

import pytest

from libreevolve.core import workspace_retention as wr


GC_ID = "a" * 32
OTHER_ID = "b" * 32


def _symlink_or_skip(link, target, *, target_is_directory=False):
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


@pytest.mark.parametrize("error", [PermissionError, NotImplementedError])
def test_unavailable_symlinks_skip_setup(tmp_path, monkeypatch, error):
    def unavailable(*args, **kwargs):
        raise error("unavailable")

    monkeypatch.setattr(type(tmp_path), "symlink_to", unavailable)
    with pytest.raises(pytest.skip.Exception, match="symlinks unavailable"):
        _symlink_or_skip(tmp_path / "link", "data")


def mark(gc_id=GC_ID, victims=None):
    return {"schema": wr.WORKSPACE_GC_JOURNAL_SCHEMA, "op": "mark", "gc_id": gc_id,
            "policy": "elites_only", "victims": victims if victims is not None else ["one"],
            "roots_sha256": "c" * 64}


def commit(gc_id=GC_ID, deleted=None, restored=None, recovered=False):
    return {"schema": wr.WORKSPACE_GC_JOURNAL_SCHEMA, "op": "commit", "gc_id": gc_id,
            "deleted": deleted if deleted is not None else ["one"],
            "restored": restored if restored is not None else [], "recovered": recovered}


def setup_store(tmp_path):
    store = tmp_path / wr.CANDIDATE_WORKSPACE_STORE
    store.mkdir()
    for name in ("one", "two", f".trash-{GC_ID}-one", ".staging-test"):
        (store / name).mkdir()
        (store / name / "data").write_bytes(name.encode())
    (tmp_path / "history.jsonl").write_text(
        ''.join(json.dumps({"id": name}) + '\n' for name in ("one", "two")), encoding="utf-8"
    )
    return store


def snapshot(store):
    return {str(p.relative_to(store)): p.read_bytes() if p.is_file() else None
            for p in store.rglob('*')}


def lines(*records):
    return ''.join(json.dumps(r) + '\n' for r in records).encode()


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("bad", [
    b'{"schema":"x","schema":"y"}\n', b'{"x":NaN}\n', b'\xff\n', b'[]\n',
    lines(mark(victims=[])), lines({**mark(), "policy": "all"}),
    lines(mark(), commit()).replace(b"\n", b"\r", 1),
    lines(mark(), commit(recovered=True, deleted=["two"])),
    lines(mark(gc_id="../escape")), lines(mark(gc_id="A" * 32)),
    lines(mark(victims=["one", "one"])), lines(mark(victims=[None])),
    lines({**mark(), "policy": "invalid"}), lines({**mark(), "roots_sha256": "bad"}),
    lines({**mark(), "op": []}), lines({**mark(), "victims": "one"}),
    lines(mark(), mark(victims=["two"])), lines(mark(), mark(OTHER_ID, ["one"])),
    lines(commit()), lines(mark(), commit(), commit()),
    lines(mark(), commit(deleted=["two"])),
    lines(mark(), commit(deleted=["one"], restored=["one"])),
    lines(mark(), commit(recovered=1)), lines(mark(), {**commit(), "deleted": ["one", "one"]}),
    lines(mark(), {**commit(), "restored": None}),
    lines(mark(), commit(), mark()),
    lines(mark()) + (json.dumps(mark(OTHER_ID, ["two"]))[:-1] + ', "gc_id": "' + OTHER_ID + '"}\n').encode(),
    lines(mark()) + b'{"invalid": true}\n',
])
def test_bad_complete_journal_never_changes_store(tmp_path, dry_run, bad):
    store = setup_store(tmp_path)
    shutil.rmtree(store / f".trash-{GC_ID}-one")
    journal = store / wr.GC_JOURNAL_NAME
    journal.write_bytes(bad + b'{"torn":')
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=wr.RetentionRoots(), dry_run=dry_run)
    assert snapshot(store) == before


def test_interrupted_sweep_restores_new_pin_once(tmp_path):
    store = setup_store(tmp_path)
    # Model an atomic rename of the original entry, then a torn journal append.
    shutil.rmtree(store / "one")
    trash = store / f".trash-{GC_ID}-one"
    original = snapshot(trash)
    journal = store / wr.GC_JOURNAL_NAME
    journal.write_bytes(lines(mark(victims=["one", "two"])) + b'{"torn":\xff')
    roots = wr.RetentionRoots(pinned_ids=frozenset({"one"}))
    dry = wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots, dry_run=True)
    assert dry.recovered[0]["pending_victims"] == ["one", "two"]
    assert snapshot(trash) == original
    report = wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots)
    assert report.recovered[0]["restored"] == ["one"]
    assert report.recovered[0]["deleted"] == ["two"]
    assert snapshot(store / "one") == original
    assert not trash.exists()
    assert not (store / "two").exists()
    assert wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots).recovered == ()
    assert [r["op"] for r in wr.read_workspace_gc_journal(tmp_path)] == ["mark", "commit"]


@pytest.mark.parametrize(
    "journal_bytes",
    [None, lines(mark())[:-2], lines(mark(OTHER_ID), commit(OTHER_ID))],
    ids=["missing-journal", "torn-mark", "different-transaction"],
)
def test_unmatched_trash_preserves_pinned_workspace(tmp_path, journal_bytes):
    store = setup_store(tmp_path)
    live = store / "one"
    (live / "nested").mkdir()
    (live / "nested" / "data").write_bytes(b"\x00\xff workspace bytes\n")
    original = snapshot(live)
    trash = store / f".trash-{GC_ID}-one"
    shutil.rmtree(trash)
    live.rename(trash)
    journal = store / wr.GC_JOURNAL_NAME
    if journal_bytes is not None:
        journal.write_bytes(journal_bytes)

    staging = store / ".staging-test"
    staging_bytes = (staging / "data").stat().st_size
    roots = wr.RetentionRoots(pinned_ids=frozenset({"one", "two"}))
    before = snapshot(store)
    for dry_run, has_staging in ((True, True), (False, True), (False, False)):
        report = wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
        )
        assert [item["entry"] for item in report.refused] == [trash.name]
        assert report.removed_staging == ((staging.name,) if has_staging else ())
        assert report.reclaimed_bytes == (staging_bytes if has_staging else 0)
        assert report.deleted_ids == ()
        assert report.recovered == ()
        assert snapshot(trash) == original
        assert not live.exists()
        assert staging.exists() == dry_run
        if dry_run:
            assert snapshot(store) == before
        assert (journal.read_bytes() if journal.exists() else None) == journal_bytes


@pytest.mark.parametrize("kind", ["directory", "file", "link"])
def test_unmatched_trash_blocks_live_victim_after_interruption(tmp_path, monkeypatch, kind):
    store = setup_store(tmp_path)
    trash = store / f".trash-{GC_ID}-one"
    if kind != "directory":
        shutil.rmtree(trash)
        if kind == "file":
            trash.write_bytes(b"old")
        else:
            _symlink_or_skip(trash, "missing")
    original_live = snapshot(store / "one")
    original_trash = snapshot(trash) if kind == "directory" else None
    staging_bytes = (store / ".staging-test" / "data").stat().st_size
    two_bytes = (store / "two" / "data").stat().st_size
    roots = wr.RetentionRoots()
    dry = wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots, dry_run=True)
    assert dry.deleted_ids == ("two",)
    assert dry.retained_ids == ("one",)
    assert dry.reclaimed_bytes == staging_bytes + two_bytes

    append = wr._append_journal

    def interrupt_after_mark(journal, record):
        append(journal, record)
        if record["op"] == "mark":
            raise RuntimeError("interrupted")

    with monkeypatch.context() as m:
        m.setattr(wr, "_append_journal", interrupt_after_mark)
        with pytest.raises(RuntimeError, match="interrupted"):
            wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots)
    assert wr.read_workspace_gc_journal(tmp_path)[-1]["victims"] == ["two"]
    roots = wr.RetentionRoots(pinned_ids=frozenset({"one"}))
    report = wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots)
    assert report.recovered[0]["deleted"] == ["two"]
    assert snapshot(store / "one") == original_live
    if kind == "directory":
        assert snapshot(trash) == original_trash
    elif kind == "file":
        assert trash.read_bytes() == b"old"
    else:
        assert trash.is_symlink()
    assert wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots).recovered == ()


@pytest.mark.parametrize("dry_run", [False, True])
def test_incomplete_normal_commit_preserves_pinned_trash(tmp_path, dry_run):
    store = setup_store(tmp_path)
    shutil.rmtree(store / f".trash-{GC_ID}-one")
    shutil.rmtree(store / "one")
    (store / "two").rename(store / f".trash-{GC_ID}-two")
    (store / wr.GC_JOURNAL_NAME).write_bytes(
        lines(mark(victims=["one", "two"]), commit(deleted=["one"]))
    )
    roots = wr.RetentionRoots(pinned_ids=frozenset({"two"}))
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError, match="line 2"):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
        )
    assert snapshot(store) == before


def test_recovery_can_omit_already_deleted_victim(tmp_path):
    store = setup_store(tmp_path)
    shutil.rmtree(store / "one")
    shutil.rmtree(store / "two")
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(mark(victims=["one", "two"])))
    roots = wr.RetentionRoots(pinned_ids=frozenset({"one"}))
    wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots)
    assert wr.read_workspace_gc_journal(tmp_path)[-1] == commit(
        deleted=[], restored=["one"], recovered=True
    )
    assert wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots).recovered == ()
    assert (store / "one" / "data").read_bytes() == f".trash-{GC_ID}-one".encode()


def test_crlf_journal_accepts_complete_mixed_commit(tmp_path):
    store = setup_store(tmp_path)
    shutil.rmtree(store / f".trash-{GC_ID}-one")
    records = [mark(victims=["one", "two"]), commit(restored=["two"])]
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(*records).replace(b"\n", b"\r\n"))
    assert list(wr.read_workspace_gc_journal(tmp_path)) == records


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("trash_kind", ["directory", "file", "dangling_link"])
def test_incomplete_recovered_commit_preserves_pinned_trash(tmp_path, dry_run, trash_kind):
    store = setup_store(tmp_path)
    shutil.rmtree(store / f".trash-{GC_ID}-one")
    shutil.rmtree(store / "two")
    trash = store / f".trash-{GC_ID}-two"
    if trash_kind == "directory":
        trash.mkdir()
        (trash / "data").write_bytes(b"pinned")
    elif trash_kind == "file":
        trash.write_bytes(b"pinned")
    else:
        _symlink_or_skip(trash, "missing")
    (store / wr.GC_JOURNAL_NAME).write_bytes(
        lines(mark(victims=["one", "two"]), commit(deleted=["one"], recovered=True))
    )
    roots = wr.RetentionRoots(pinned_ids=frozenset({"two"}))
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError, match="line 2"):
        wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots, dry_run=dry_run)
    assert snapshot(store) == before
    assert trash.is_symlink() if trash_kind == "dangling_link" else trash.exists()


@pytest.mark.parametrize("link_at_root", [False, True])
def test_recovery_keeps_linked_live_copy_with_single_outcome(tmp_path, link_at_root):
    store = setup_store(tmp_path)
    if link_at_root:
        shutil.rmtree(store / "one")
        _symlink_or_skip(store / "one", "missing")
    else:
        _symlink_or_skip(store / "one" / "link", "data")
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(mark()))
    roots = wr.RetentionRoots()
    result = wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots)
    assert result.recovered[0]["kept"] == ["one"]
    assert result.recovered[0]["deleted"] == []
    link = store / "one" if link_at_root else store / "one" / "link"
    assert link.is_symlink()
    assert not (store / f".trash-{GC_ID}-one").exists()
    assert wr.read_workspace_gc_journal(tmp_path)[1] == commit(
        deleted=[], restored=["one"], recovered=True
    )
    assert wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=roots).recovered == ()
    assert link.is_symlink()


def test_legacy_recovery_commit_with_overlapping_outcomes(tmp_path):
    store = setup_store(tmp_path)
    _symlink_or_skip(store / "one" / "link", "data")
    journal = store / wr.GC_JOURNAL_NAME
    journal.write_bytes(lines(mark()))
    # Reproduce main's old unretained-victim recovery and journal writer.
    deleted, kept = [], []
    live, trash = store / "one", store / f".trash-{GC_ID}-one"
    if trash.exists() or wr.is_path_link(trash):
        wr.remove_tree_refusing_links(trash, missing_ok=False)
        deleted.append("one")
    if live.exists() and not wr.is_path_link(live):
        if wr._tree_size_refusing_links(live) is None:
            kept.append("one")
        else:
            wr.remove_tree_refusing_links(live, missing_ok=False)
            if "one" not in deleted:
                deleted.append("one")
    wr._append_journal(journal, {
        "op": "commit", "gc_id": GC_ID, "deleted": sorted(deleted),
        "restored": sorted(kept), "recovered": True,
    })
    records = [mark(), commit(deleted=["one"], restored=["one"], recovered=True)]
    assert wr.read_workspace_gc_journal(tmp_path) == records
    for dry_run in (True, False, False):
        report = wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=wr.RetentionRoots(), dry_run=dry_run
        )
        assert report.recovered == ()
        assert (store / "one" / "link").is_symlink()
    assert wr.read_workspace_gc_journal(tmp_path)[:2] == records


@pytest.mark.parametrize("dry_run", [False, True])
def test_legacy_overlap_with_remaining_trash_is_rejected(tmp_path, dry_run):
    store = setup_store(tmp_path)
    records = [mark(), commit(deleted=["one"], restored=["one"], recovered=True)]
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(*records))
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.read_workspace_gc_journal(tmp_path)
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=wr.RetentionRoots(), dry_run=dry_run
        )
    assert snapshot(store) == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize("restored", [False, True])
@pytest.mark.parametrize("live", [False, True])
def test_commit_with_remaining_trash(tmp_path, dry_run, recovered, restored, live):
    store = setup_store(tmp_path)
    trash = f".trash-{GC_ID}-one"
    if not live:
        shutil.rmtree(store / "one")
    outcome = commit(
        deleted=[] if restored else ["one"],
        restored=["one"] if restored else [],
        recovered=recovered,
    )
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(mark(), outcome))
    roots = wr.RetentionRoots(pinned_ids=frozenset({"one"}))
    before = snapshot(store)
    if recovered and restored and live:
        report = wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
        )
        assert trash in report.removed_staging
        assert (store / trash).exists() == dry_run
        assert (store / "one" / "data").read_bytes() == b"one"
        if dry_run:
            assert snapshot(store) == before
    else:
        with pytest.raises(wr.WorkspaceRetentionError, match="line 2"):
            wr.collect_workspace_garbage(
                tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
            )
        assert snapshot(store) == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("kind", ["file", "link"])
def test_pinned_recovery_requires_real_live_directory(tmp_path, dry_run, pending, kind):
    store = setup_store(tmp_path)
    live = store / "one"
    shutil.rmtree(live)
    if kind == "file":
        live.touch()
    else:
        _symlink_or_skip(live, "two", target_is_directory=True)
    records = [mark()]
    if not pending:
        records.append(commit(deleted=[], restored=["one"], recovered=True))
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(*records))
    roots = wr.RetentionRoots(pinned_ids=frozenset({"one"}))
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
        )
    assert snapshot(store) == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("pending", [False, True])
def test_unlisted_transaction_trash_preserves_only_copy(tmp_path, dry_run, pending):
    store = setup_store(tmp_path)
    shutil.rmtree(store / f".trash-{GC_ID}-one")
    (store / "two").rename(store / f".trash-{GC_ID}-two")
    records = [mark()] if pending else [mark(), commit()]
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(*records))
    before = snapshot(store)
    roots = wr.RetentionRoots(pinned_ids=frozenset({"two"}))
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
        )
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.read_workspace_gc_journal(tmp_path)
    assert snapshot(store) == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("kind", ["nested_link", "root_link", "file"])
def test_redundant_trash_must_be_removable(tmp_path, dry_run, pending, kind):
    store = setup_store(tmp_path)
    trash = store / f".trash-{GC_ID}-one"
    if kind == "nested_link":
        _symlink_or_skip(trash / "link", "data")
    else:
        shutil.rmtree(trash)
        if kind == "root_link":
            _symlink_or_skip(trash, "missing")
        else:
            trash.touch()
    records = [mark()]
    if not pending:
        records.append(commit(deleted=[], restored=["one"], recovered=True))
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(*records))
    before = snapshot(store)
    pinned = wr.RetentionRoots(pinned_ids=frozenset({"one"}))
    # A pending recovery must not write a commit that a later sweep can break.
    # An existing commit still needs its live copy after the pin is dropped.
    roots = pinned if pending else wr.RetentionRoots()
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
        )
    assert snapshot(store) == before
    assert wr.read_workspace_gc_journal(tmp_path) == records

    if kind == "nested_link":
        (trash / "link").unlink()
    else:
        trash.unlink()
    wr.collect_workspace_garbage(tmp_path, policy="elites_only", roots=pinned)
    assert not trash.exists()
    result = wr.collect_workspace_garbage(
        tmp_path, policy="elites_only", roots=wr.RetentionRoots()
    )
    assert result.deleted_ids == ("one",)
    assert wr.read_workspace_gc_journal(tmp_path)[-1]["deleted"] == ["one"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_pending_mark_cannot_remove_live_copy_before_old_cleanup(tmp_path, dry_run):
    store = setup_store(tmp_path)
    records = [
        mark(),
        commit(deleted=[], restored=["one"], recovered=True),
        mark(OTHER_ID),
    ]
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(*records))
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=wr.RetentionRoots(), dry_run=dry_run
        )
    assert snapshot(store) == before
    assert wr.read_workspace_gc_journal(tmp_path) == records


@pytest.mark.parametrize("dry_run", [False, True])
def test_pending_trash_checked_before_recovering_any_victim(tmp_path, dry_run):
    store = setup_store(tmp_path)
    trash = store / f".trash-{OTHER_ID}-two"
    (store / "two").rename(trash)
    _symlink_or_skip(trash / "link", "data")
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(mark(), mark(OTHER_ID, ["two"])))
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=wr.RetentionRoots(), dry_run=dry_run
        )
    assert snapshot(store) == before


@pytest.mark.parametrize("dry_run", [False, True])
def test_changed_mark_id_preserves_pinned_trash(tmp_path, dry_run):
    store = setup_store(tmp_path)
    shutil.rmtree(store / "one")
    changed_id = GC_ID[:-1] + "b"
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(mark(changed_id)))
    roots = wr.RetentionRoots(pinned_ids=frozenset({"one"}))
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
        )
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.read_workspace_gc_journal(tmp_path)
    assert snapshot(store) == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("kind", ["file", "dangling_link", "directory_link"])
def test_pinned_restore_requires_real_trash_directory(tmp_path, dry_run, kind):
    store = setup_store(tmp_path)
    shutil.rmtree(store / "one")
    trash = store / f".trash-{GC_ID}-one"
    shutil.rmtree(trash)
    if kind == "file":
        trash.write_bytes(b"pinned")
    else:
        target = "missing" if kind == "dangling_link" else "two"
        _symlink_or_skip(trash, target, target_is_directory=True)
    (store / wr.GC_JOURNAL_NAME).write_bytes(lines(mark()))
    roots = wr.RetentionRoots(pinned_ids=frozenset({"one"}))
    before = snapshot(store)
    with pytest.raises(wr.WorkspaceRetentionError):
        wr.collect_workspace_garbage(
            tmp_path, policy="elites_only", roots=roots, dry_run=dry_run
        )
    assert snapshot(store) == before
    assert trash.is_symlink() == (kind != "file")
