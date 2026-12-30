"""Keep setuptools' release tree, but honor SOURCE_DATE_EPOCH in both archive layers."""

import gzip
import os
from pathlib import Path
import tarfile
import zipfile

from setuptools import setup
from setuptools.command.bdist_wheel import bdist_wheel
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


class ReproducibleWheel(bdist_wheel):
    def run(self) -> None:
        super().run()
        if os.environ.get("SOURCE_DATE_EPOCH") is None:
            return

        impl_tag, abi_tag, plat_tag = self.get_tag()
        wheel_path = Path(self.dist_dir) / (
            f"{self.wheel_dist_name}-{impl_tag}-{abi_tag}-{plat_tag}.whl"
        )
        temporary = wheel_path.with_suffix(".whl.tmp")
        with zipfile.ZipFile(wheel_path, "r") as source, zipfile.ZipFile(temporary, "w") as target:
            target.comment = source.comment
            for original in source.infolist():
                member = original
                mode = original.external_attr >> 16
                if original.is_dir():
                    permissions = 0o755
                else:
                    permissions = 0o755 if mode & 0o111 else 0o644
                member.external_attr = ((mode & 0o170000) | permissions) << 16 | (original.external_attr & 0xFFFF)
                target.writestr(member, source.read(original.filename))
        os.replace(temporary, wheel_path)


setup(cmdclass={"bdist_wheel": ReproducibleWheel, "sdist": ReproducibleSdist})
