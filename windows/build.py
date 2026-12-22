"""Build the per-user Windows x64 installer on Linux or Windows with Python and NSIS 3."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.request import urlopen
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DIST = ROOT / "dist"
RUNTIME_URL = "https://www.python.org/ftp/python/3.14.10/python-3.14.10-embed-amd64.zip"
RUNTIME_SHA = "90905e64a840557d8c1bc4f5b74db3d7ee85e3ffb217611cac1c7813acea4159"


def unpack(url, expected, folder):
    with urlopen(url, timeout=90) as response, tempfile.TemporaryFile() as data:
        shutil.copyfileobj(response, data)
        data.seek(0)
        if hashlib.sha256(data.read()).hexdigest() != expected:
            raise RuntimeError(f"Checksum mismatch for {url}")
        with ZipFile(data) as package:
            package.extractall(folder)


def build():
    DIST.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        runtime = Path(tmp) / "runtime"
        unpack(RUNTIME_URL, RUNTIME_SHA, runtime)
        (runtime / "python314._pth").write_text("python314.zip\n.\npackages\n..\nimport site\n", encoding="ascii")
        for line in (HERE / "wheels.sha256").read_text(encoding="ascii").splitlines():
            digest, filename = line.split()
            name, version, _ = filename.split("-", 2)
            with urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=30) as response:
                url = next(w["url"] for w in json.load(response)["urls"] if w["filename"] == filename)
            unpack(url, digest, runtime / "packages")
        prefix = "/" if os.name == "nt" else "-"
        subprocess.run(["makensis", prefix + "V2", f"{prefix}DRUNTIME={runtime}", "installer.nsi"],
                       cwd=HERE, check=True)


if __name__ == "__main__":
    build()
