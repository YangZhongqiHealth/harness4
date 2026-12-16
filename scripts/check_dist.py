"""Check release artifacts contain current code and the runnable source fixtures.

Run after python -m build. Reads archives without extracting or executing them.
"""
from pathlib import Path
import sys
import tarfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def main(directory):
    metadata = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']
    stem = f"{metadata['name']}-{metadata['version']}"
    code = {p.relative_to(ROOT / 'src').as_posix(): p for p in (ROOT / 'src/harness4').rglob('*.py')}
    with zipfile.ZipFile(directory / f'{stem}-py3-none-any.whl') as wheel:
        actual = {name for name in wheel.namelist() if name.startswith('harness4/') and name.endswith('.py')}
        if actual != set(code):
            raise ValueError('Wheel contains missing or stale Python modules.')
        for name, path in code.items():
            if wheel.read(name) != path.read_bytes():
                raise ValueError(f'Wheel source mismatch: {name}')
    required = {'src/' + name: path for name, path in code.items()}
    for folder, pattern in [('tests', '*.py'), ('tests/fixtures', '*.json'),
                            ('examples', '*.py'), ('examples', '*.json'), ('examples', '*.yml'),
                            ('docs', '*.md'), ('docs', '*.svg'), ('scripts', '*.py')]:
        required.update({p.relative_to(ROOT).as_posix(): p for p in (ROOT / folder).rglob(pattern)})
    required.update({name: ROOT / name for name in
                     ('README.md', 'LICENSE', 'SECURITY.md', 'CONTRIBUTING.md', 'CHANGELOG.md', 'pyproject.toml', 'MANIFEST.in')})
    with tarfile.open(directory / f'{stem}.tar.gz') as archive:
        for name, path in required.items():
            member = archive.extractfile(f'{stem}/{name}')
            if member is None or member.read() != path.read_bytes():
                raise ValueError(f'Source distribution mismatch: {name}')
    print('Wheel source and source-distribution fixtures, examples and documentation passed.')


if __name__ == '__main__':
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / 'dist')
