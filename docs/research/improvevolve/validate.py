#!/usr/bin/env python3
"""Check this dossier's source anchors and evidence boundaries offline."""
from pathlib import Path
import re
import sys

text = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
manifest = Path(__file__).with_name("SHA256SUMS").read_text(encoding="ascii")
if re.fullmatch(r"[0-9a-f]{64}  2602[.]10233v1[.]pdf\n", manifest) is None:
    sys.exit("Invalid checksum manifest")
if manifest[:64] not in text:
    sys.exit("Checksum manifest does not match dossier")
required = {
    "pinned source": "arxiv.org/abs/2602.10233v1",
    "method locator": "arxiv.org/html/2602.10233v1#S3",
    "hexagon locator": "arxiv.org/html/2602.10233v1#S4.SS1",
    "autocorrelation locator": "arxiv.org/html/2602.10233v1#S4.SS2",
    "ablation locator": "arxiv.org/html/2602.10233v1#S5",
    "reported evidence boundary": "not independent verification",
    "reproduction boundary": "No paper experiment, provider call, or scientific reproduction",
    "human-edited variant": "human-edited",
    "unresolved replay": "remains open",
}
missing = [label for label, value in required.items() if value not in text]
if missing:
    print("Dossier validation failed: " + ", ".join(missing), file=sys.stderr)
    sys.exit(1)
print("Dossier source anchors and evidence boundaries present")
