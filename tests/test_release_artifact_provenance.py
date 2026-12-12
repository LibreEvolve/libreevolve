import io
import json
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from libreevolve.tools.release_artifact_provenance import (
    RELEASE_ARTIFACT_PROVENANCE_SCHEMA,
    collect_release_artifact_provenance,
    main,
    validate_release_artifact_provenance,
    write_release_artifact_provenance,
)


_HEAD = "a" * 40
_REV_PARSE = ["git", "rev-parse", "HEAD"]
_STATUS = ["git", "status", "--porcelain", "--untracked-files=no"]
_WHEEL = "libreevolve-0.1.0-py3-none-any.whl"
_SDIST = "libreevolve-0.1.0.tar.gz"


class TestReleaseArtifactProvenance(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _write_source_files(self.root)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.git_run = self.enterContext(
            patch("libreevolve.tools.release_artifact_provenance.subprocess.run")
        )
        self.git_run.side_effect = [
            subprocess.CalledProcessError(128, _REV_PARSE),
            subprocess.CalledProcessError(128, _STATUS),
        ]

    def test_release_artifact_provenance_records_distribution_hashes(self):
        wheel = self.dist / _WHEEL
        sdist = self.dist / _SDIST
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("libreevolve/__init__.py", "")
        with tarfile.open(sdist, "w:gz") as archive:
            source = self.root / "pyproject.toml"
            archive.add(source, "libreevolve-0.1.0/pyproject.toml")

        record = collect_release_artifact_provenance(root=self.root)

        self.assertEqual(record["schema"], RELEASE_ARTIFACT_PROVENANCE_SCHEMA)
        self.assertEqual(record["dist_dir"], "dist")
        self.assertEqual(record["artifact_count"], 2)
        self.assertEqual(
            {artifact["kind"] for artifact in record["artifacts"]}, {"wheel", "sdist"}
        )
        self.assertEqual(
            {artifact["filename"] for artifact in record["artifacts"]}, {_WHEEL, _SDIST}
        )
        self.assertTrue(all(len(artifact["sha256"]) == 64 for artifact in record["artifacts"]))
        self.assertIsNone(record["source"]["git_commit"])
        self.assertIs(record["source"]["tracked_files_dirty"], False)
        self.assertEqual(
            set(record["source"]["source_file_sha256"]),
            {".github/workflows/tests.yml", "MANIFEST.in", "pyproject.toml"},
        )
        self.assertEqual(validate_release_artifact_provenance(record), [])

    def test_write_release_artifact_provenance_validates_before_writing(self):
        self._write_distributions()
        self.git_run.side_effect = [
            subprocess.CompletedProcess(_REV_PARSE, 0, stdout=f"{_HEAD}\n"),
            subprocess.CompletedProcess(_STATUS, 0, stdout=""),
        ]

        output = self.dist / "release_artifact_provenance.json"
        record = write_release_artifact_provenance(output=output, root=self.root)

        self.assertTrue(output.is_file())
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")), record)
        self.assertEqual(record["source"]["git_commit"], _HEAD)
        self.assertIs(record["source"]["tracked_files_dirty"], False)
        self._assert_git_calls(_REV_PARSE, _STATUS)

    def test_release_artifact_provenance_reports_dirty_tracked_files(self):
        self._write_distributions()
        self.git_run.side_effect = [
            subprocess.CompletedProcess(_REV_PARSE, 0, stdout=f"{_HEAD}\n"),
            subprocess.CompletedProcess(_STATUS, 0, stdout=" M pyproject.toml\n"),
        ]

        record = collect_release_artifact_provenance(root=self.root)

        self.assertEqual(record["source"]["git_commit"], _HEAD)
        self.assertIs(record["source"]["tracked_files_dirty"], True)
        self.assertEqual(validate_release_artifact_provenance(record), [])
        self._assert_git_calls(_REV_PARSE, _STATUS)

    def test_release_artifact_provenance_requires_wheel_and_sdist(self):
        (self.dist / _WHEEL).write_bytes(b"wheel")

        issues = validate_release_artifact_provenance(
            collect_release_artifact_provenance(root=self.root)
        )

        self.assertIn("provenance must include at least one wheel and one sdist", issues)

    def test_cli_rejects_git_head_timeout(self):
        self.git_run.side_effect = [
            subprocess.TimeoutExpired(
                _REV_PARSE, 5.0, output=b"fictional output", stderr=b"fictional stderr"
            )
        ]

        self._assert_cli_rejects("Git rev-parse timed out while collecting release provenance")
        self._assert_git_calls(_REV_PARSE)

    def test_cli_rejects_git_status_timeout(self):
        self.git_run.side_effect = [
            subprocess.CompletedProcess(_REV_PARSE, 0, stdout=f"{_HEAD}\n"),
            subprocess.TimeoutExpired(
                _STATUS, 5.0, output=b"fictional output", stderr=b"fictional stderr"
            ),
        ]

        self._assert_cli_rejects("Git status timed out while collecting release provenance")
        self._assert_git_calls(_REV_PARSE, _STATUS)

    def test_cli_rejects_failed_git_status_with_known_head(self):
        failures = [
            subprocess.CalledProcessError(
                128, _STATUS, output="fictional output", stderr="fictional stderr"
            ),
            OSError("fictional launch error"),
        ]
        for failure in failures:
            with self.subTest(error=type(failure).__name__):
                self.git_run.reset_mock()
                self.git_run.side_effect = [
                    subprocess.CompletedProcess(_REV_PARSE, 0, stdout=f"{_HEAD}\n"),
                    failure,
                ]

                self._assert_cli_rejects("Unable to determine tracked source status with Git")
                self._assert_git_calls(_REV_PARSE, _STATUS)

    def _write_distributions(self):
        (self.dist / _WHEEL).write_bytes(b"wheel")
        (self.dist / _SDIST).write_bytes(b"sdist")

    def _assert_cli_rejects(self, message):
        self._write_distributions()
        output = self.dist / "release_artifact_provenance.json"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            main(["--root", str(self.root)])

        self.assertEqual(error.exception.code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertTrue(stderr.getvalue().rstrip().endswith(f": error: {message}"))
        self.assertNotIn("fictional", stderr.getvalue())
        self.assertFalse(output.exists())

    def _assert_git_calls(self, *commands):
        self.assertEqual(
            self.git_run.call_args_list,
            [
                call(
                    command,
                    cwd=self.root,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                )
                for command in commands
            ],
        )


def _write_source_files(root: Path) -> None:
    (root / "pyproject.toml").write_text("[project]\nname = 'libreevolve'\n", encoding="utf-8")
    (root / "MANIFEST.in").write_text("recursive-include libreevolve *.py\n", encoding="utf-8")
    workflow = root / ".github" / "workflows"
    workflow.mkdir(parents=True)
    (workflow / "tests.yml").write_text("name: Tests\n", encoding="utf-8")
