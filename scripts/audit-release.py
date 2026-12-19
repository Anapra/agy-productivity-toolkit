"""Check archive members and public assets. Print only counts and pattern names."""

from base64 import b32encode
from hashlib import sha256
from pathlib import Path, PurePosixPath
import sys
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agy_eval.redact import scan_for_leaks  # noqa: E402


def audit(directory: Path) -> None:
    reviewed = set(
        (ROOT / "scripts/synthetic-fixtures.sha256").read_text().splitlines()
    )
    count = 0

    def check(name: str, content: bytes):
        nonlocal count
        count += 1
        path = PurePosixPath(name)
        forbidden = {
            ".agy",
            ".agents",
            ".aws",
            ".codex",
            "telemetry",
            "__pycache__",
            ".git",
        }
        if (
            path.is_absolute()
            or ".." in path.parts
            or forbidden.intersection(path.parts)
            or path.name.startswith(".env")
            or path.suffix in {".db", ".sqlite", ".pem", ".key", ".log", ".pyc"}
            or (path.suffix == ".jsonl" and "examples" not in path.parts)
        ):
            raise ValueError("Unexpected runtime or private file")
        data = content.decode()
        unreviewed = []
        for line in data.splitlines():
            hits = scan_for_leaks(line)
            if hits:
                fingerprint = b32encode(
                    sha256((name + "\n" + line).encode()).digest()
                ).decode()
                if fingerprint not in reviewed:
                    raise ValueError("Unreviewed sensitive material: " + ",".join(hits))
            else:
                unreviewed.append(line)
        if "pem_private_key" in scan_for_leaks("\n".join(unreviewed)):
            raise ValueError("Unexpected private key material")

    for item in directory.iterdir():
        if item.suffix == ".whl":
            with zipfile.ZipFile(item) as archive:
                for name in archive.namelist():
                    check(name, archive.read(name))
        elif item.name.endswith(".tar.gz"):
            with tarfile.open(item) as archive:
                for member in archive:
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise ValueError("Unexpected non-file archive member")
                    check(
                        member.name.split("/", 1)[1], archive.extractfile(member).read()
                    )
        else:
            check(item.name, item.read_bytes())
    print("Checked public files and archive members", count)


if __name__ == "__main__":
    audit(Path(sys.argv[1]))
