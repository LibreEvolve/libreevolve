import copy
import unittest

from libreevolve.core.archive_identity_contract import identity_digest, validate_archive


def record(ident, role, parent=None, promoted=False):
    result = {"id": ident, "role": role, "parent_id": parent}
    result["identity_sha256"] = identity_digest(result)
    result["promotion"] = ({"subject_id": ident, "identity_sha256": result["identity_sha256"],
                            "evidence_id": "fictional-evidence"} if promoted else None)
    return result


class ArchiveIdentityContractTests(unittest.TestCase):
    def setUp(self):
        self.records = [record("meta-root", "meta"), record("candidate-root", "candidate"),
                        record("meta-child", "meta", "meta-root", True)]

    def test_valid_fictional_lineage(self):
        self.assertIsNone(validate_archive(self.records))

    def test_cross_role_and_missing_parent_rejected_even_with_fresh_hash(self):
        for parent in ("candidate-root", "missing"):
            records = copy.deepcopy(self.records)
            records[2]["parent_id"] = parent
            records[2]["identity_sha256"] = identity_digest(records[2])
            with self.subTest(parent=parent), self.assertRaises(ValueError):
                validate_archive(records)

    def test_tampering_duplicates_and_evidence_mismatch(self):
        for mutate in (lambda r: r[2].update(id="altered-child"),
                       lambda r: r[2]["promotion"].update(identity_sha256="0" * 64),
                       lambda r: r[2].update(role="candidate"),
                       lambda r: r.append(copy.deepcopy(r[0])),
                       lambda r: r[2]["promotion"].update(subject_id="candidate-root"),
                       lambda r: r[2]["promotion"].update(evidence_id="")):
            records = copy.deepcopy(self.records)
            mutate(records)
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                validate_archive(records)
