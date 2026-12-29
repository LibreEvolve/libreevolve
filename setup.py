"""Keep setuptools' release tree, but honor SOURCE_DATE_EPOCH in both archive layers."""

import gzip
import os
from pathlib import Path
import tarfile

from setuptools import setup
from setuptools.command.sdist import sdist


class ReproducibleSdist(sdist):
    def make_archive(
        self, base_name: str, format: str, root_dir: str | None = None,
        base_dir: str | None = None, owner: str | None = None, group: str | None = None,
    ) -> str:
        value = os.environ.get("SOURCE_DATE_EPOCH")
        if value is None or format != "gztar" or root_dir is not None or base_dir is None:
            return super().make_archive(base_name, format, root_dir, base_dir, owner, group)

        epoch = int(value)

        def normalize(member: tarfile.TarInfo) -> tarfile.TarInfo:
            member.mtime = epoch
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            if member.isdir():
                member.mode = 0o755
            elif member.isfile():
                member.mode = 0o755 if member.mode & 0o111 else 0o644
            return member

        output = Path(f"{base_name}.tar.gz")
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("wb") as raw, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, mtime=epoch,
        ) as compressed, tarfile.open(mode="w", fileobj=compressed) as archive:
            archive.add(base_dir, filter=normalize)
        return str(output)


setup(cmdclass={"sdist": ReproducibleSdist})
