#!/bin/sh
# Execute with an already-provisioned CPython 3.12.3; no installation or network.
set -eu
python=${PYTHON:-python3.12}
"$python" -c 'import sys; assert sys.implementation.name == "cpython" and sys.version_info[:3] == (3, 12, 3), "CPython 3.12.3 required"'
exec "$python" -m unittest discover -s tests -p test_source_audit.py -v
