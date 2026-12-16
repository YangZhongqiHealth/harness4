"""Validate release identity and built metadata; write checksums and release notes."""
from __future__ import annotations

import argparse
from email.parser import BytesParser
import hashlib
from pathlib import Path
import tarfile
import tomllib
import zipfile


def prepare(tag: str, root: Path, dist: Path) -> None:
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    version = project["version"]
    if tag != f"v{version}":
        raise ValueError(f"tag must match project version: v{version}")
    wheel = dist / f"harness4-{version}-py3-none-any.whl"
    source = dist / f"harness4-{version}.tar.gz"
    packages = sorted([*dist.glob("*.whl"), *dist.glob("*.tar.gz")])
    if packages != sorted([wheel, source]):
        raise ValueError("expected exactly the versioned wheel and source distribution")
    with zipfile.ZipFile(wheel) as archive:
        metadata = archive.read(f"harness4-{version}.dist-info/METADATA")
    with tarfile.open(source) as archive:
        member = archive.extractfile(f"harness4-{version}/PKG-INFO")
        if member is None:
            raise ValueError("source distribution is missing metadata")
        source_metadata = member.read()
    for data in (metadata, source_metadata):
        parsed = BytesParser().parsebytes(data)
        if parsed["Name"] != "harness4" or parsed["Version"] != version:
            raise ValueError("distribution metadata does not match project")
    (dist / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in packages
    ))
    notes = root / "docs" / "releases" / f"{tag}.md"
    if not notes.is_file():
        raise ValueError(f"missing versioned release notes: {notes}")
    print(f"Validated {tag}; checksums written for {len(packages)} packages")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    args = parser.parse_args()
    prepare(args.tag, Path(__file__).resolve().parents[1], args.dist)
