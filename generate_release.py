#!/usr/bin/env python3
"""
Generate a Windows release zip that bundles:
- A clean export of the tracked repository files (via git archive)
- A Python embeddable distribution with dependencies installed

Requirements:
- git
- 7z (7-Zip CLI)
- On Linux/macOS: wine (to run the Windows embeddable python.exe)

Notes:
- `git archive` does not respect `.gitignore`, and exports tracked files only, regardless of ignore rules. 
- `.git` is not included because it's not part of the tracked tree.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Iterable, Optional

try:
    from tqdm import tqdm
except ImportError:
    tqdm = None


SCRIPT_TAG = "[generate_release.py]"
LOG_PATH = Path("generate_release.log")


def is_interactive() -> bool:
    return sys.stdout.isatty()


def setup_logging() -> logging.Logger:
    """Configure file-only logging (stdout stays clean for tqdm)."""
    logger = logging.getLogger("release")
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    return logger


LOGGER = setup_logging()


def log(msg: str, level: int = logging.INFO, *, console: bool = False) -> None:
    """
    Log to file always. Optionally emit to console (disabled by default to keep tqdm clean).

    If console=True and tqdm is available, uses tqdm.write() to avoid breaking the bar.
    """
    LOGGER.log(level, msg)

    if console and is_interactive():
        if tqdm is not None:
            tqdm.write(f"{SCRIPT_TAG} {msg}")
        else:
            print(f"{SCRIPT_TAG} {msg}")


def die(msg: str, code: int = 1) -> None:
    log(f"ERROR: {msg}", logging.ERROR, console=True)
    raise SystemExit(code)


def require_tool(name: str) -> None:
    """Ensure an external command is available on PATH."""
    if shutil.which(name) is None:
        die(f"Missing required tool on PATH: {name}")


def run_logged(cmd: list[str], *, cwd: Optional[Path] = None) -> None:
    """
    Run a command. Stream combined stdout/stderr into the logfile.
    """
    log(f"Running: {' '.join(cmd)}")
    p = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    assert p.stdout is not None
    for line in p.stdout:
        LOGGER.debug(line.rstrip("\n"))

    rc = p.wait()
    if rc != 0:
        raise RuntimeError(f"Command failed ({rc}): {' '.join(cmd)}")


def run_capture(cmd: list[str], *, cwd: Optional[Path] = None) -> str:
    """Run a command and return stdout. stderr goes to logfile."""
    log(f"Running: {' '.join(cmd)}")
    p = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if p.stderr:
        for line in p.stderr.splitlines():
            LOGGER.debug(line)
    if p.returncode != 0:
        raise RuntimeError(f"Command failed ({p.returncode}): {' '.join(cmd)}")
    return p.stdout.strip()


def is_posix() -> bool:
    return os.name == "posix"


def wine_cmd(cmd: list[str]) -> list[str]:
    """Prefix with wine on posix; on Windows run directly."""
    if is_posix():
        return ["wine", *cmd]
    if os.name == "nt":
        return cmd
    die(f"Unsupported OS: {os.name}")
    return cmd


def clean_tree(path: Path) -> None:
    if path.exists():
        log(f"Removing old {path}")
        shutil.rmtree(path)


def remove_files_with_extensions(root: Path, extensions: Iterable[str]) -> None:
    """Recursively delete files with specific extensions."""
    exts = {e.lower() for e in extensions}
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in exts:
            p.unlink()


def remove_distinfo_and_pycache(root: Path) -> None:
    """Remove __pycache__ and *.dist-info directories safely."""
    for dirpath, dirnames, _filenames in os.walk(root):
        keep: list[str] = []
        for d in dirnames:
            if d == "__pycache__" or d.endswith(".dist-info"):
                shutil.rmtree(Path(dirpath) / d, ignore_errors=True)
            else:
                keep.append(d)
        dirnames[:] = keep


def sha256_file(path: Path) -> str:
    """Compute SHA256 of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def download_if_missing(url: str, dest: Path, *, sha256: Optional[str] = None) -> None:
    """
    Download url to dest if it doesn't exist.
    """
    if dest.exists():
        log(f"Using existing {dest.name}")
        if sha256:
            digest = sha256_file(dest)
            if digest.lower() != sha256.lower():
                raise RuntimeError(f"{dest.name} has wrong hash (expected {sha256}, got {digest})")
        return

    log(f"Downloading {dest.name} from {url}")
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    hasher = hashlib.sha256() if sha256 else None

    req = urllib.request.Request(url, headers={"User-Agent": "generate_release.py"})
    with urllib.request.urlopen(req) as r, tmp.open("wb") as f:
        total = int(r.headers.get("Content-Length") or 0)

        bar = None
        if tqdm is not None and is_interactive():
            bar = tqdm(
                total=total if total > 0 else None,
                unit="B",
                unit_scale=True,
                desc=dest.name,
                leave=False,
            )

        try:
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                if hasher:
                    hasher.update(chunk)
                if bar:
                    bar.update(len(chunk))
        finally:
            if bar:
                bar.close()

    if sha256:
        digest = hasher.hexdigest() if hasher else ""
        if digest.lower() != sha256.lower():
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"{dest.name} has wrong hash (expected {sha256}, got {digest})")

    tmp.replace(dest)
    log(f"Finished downloading {dest.name}")


def export_repo_to_dir(export_dir: Path, *, git_ref: str) -> None:
    """
    Export tracked files to export_dir using:
      git archive --format=tar <ref> | 7z x -si -ttar -o<dir>
    """
    clean_tree(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)

    log(f"Exporting repo (ref={git_ref}) to {export_dir}")

    git = subprocess.Popen(
        ["git", "archive", "--format=tar", git_ref],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        seven = subprocess.run(
            ["7z", "x", "-y", "-si", "-ttar", f"-o{str(export_dir)}"],
            stdin=git.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    finally:
        if git.stdout:
            git.stdout.close()

    git_stderr = git.stderr.read().decode("utf-8", errors="replace") if git.stderr else ""
    git_rc = git.wait()
    if git_rc != 0:
        LOGGER.debug(git_stderr.strip())
        raise RuntimeError(f"git archive failed (rc={git_rc})")

    if seven.stdout:
        for line in seven.stdout.splitlines():
            LOGGER.debug(line)
    if seven.stderr:
        for line in seven.stderr.splitlines():
            LOGGER.debug(line)

    if seven.returncode != 0:
        raise RuntimeError(f"7z extract failed (rc={seven.returncode})")

    if not any(export_dir.iterdir()):
        raise RuntimeError("Export directory is empty; repo export failed")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate yt-local Windows release zip with embedded Python distribution.")
    parser.add_argument("version", help="Python version (e.g. 3.12.7) or 'oldwin' for Vista/7 (only 3.7.9)")
    parser.add_argument("--bitness", choices=["32", "64"], default="64", help="Target bitness (default: 64). oldwin forces 32.")
    parser.add_argument("--git-ref", default="HEAD", help="Git ref to archive for release export (default: HEAD).")
    args = parser.parse_args()

    latest_version: str = args.version
    bitness: str = args.bitness

    if latest_version == "oldwin":
        bitness = "32"
        latest_version = "3.7.9"
        suffix = "windows-vista-7-only"
    else:
        suffix = "windows"

    # Required tools
    require_tool("git")
    require_tool("7z")
    if is_posix():
        require_tool("wine")

    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

    log("Getting current release version")
    release_tag = run_capture(["git", "describe", "--tags"])

    export_dir = Path("./yt-local")
    export_repo_to_dir(export_dir, git_ref=args.git_ref)

    get_pip_url = "https://bootstrap.pypa.io/get-pip.py"
    get_pip_path = Path("./get-pip.py")

    base = f"https://www.python.org/ftp/python/{latest_version}/python-{latest_version}"
    python_embed_url = base + ("-embed-win32.zip" if bitness == "32" else "-embed-amd64.zip")
    python_dist_zip = Path(f"./python-dist-{latest_version}-{bitness}.zip")

    if bitness == "32":
        visual_c_runtime_url = "https://github.com/yuempek/vc-archive/raw/master/archives/vc15_(14.10.25017.0)_2017_x86.7z"
        visual_c_runtime_sha256 = "2549eb4d2ce4cf3a87425ea01940f74368bf1cda378ef8a8a1f1a12ed59f1547"
        visual_c_name = Path("./vc15_(14.10.25017.0)_2017_x86.7z")
        visual_c_path_to_dlls = "runtime_minimum/System"
    else:
        visual_c_runtime_url = "https://github.com/yuempek/vc-archive/raw/master/archives/vc15_(14.10.25017.0)_2017_x64.7z"
        visual_c_runtime_sha256 = "4f00b824c37e1017a93fccbd5775e6ee54f824b6786f5730d257a87a3d9ce921"
        visual_c_name = Path("./vc15_(14.10.25017.0)_2017_x64.7z")
        visual_c_path_to_dlls = "runtime_minimum/System64"

    download_if_missing(get_pip_url, get_pip_path)
    download_if_missing(python_embed_url, python_dist_zip)
    download_if_missing(visual_c_runtime_url, visual_c_name, sha256=visual_c_runtime_sha256)

    python_dir = Path("./python")
    clean_tree(python_dir)

    log("Extracting python distribution")
    run_logged(["7z", "x", "-y", f"-o{str(python_dir)}", str(python_dist_zip)])

    log("Executing get-pip.py")
    run_logged(wine_cmd([str(python_dir / "python.exe"), "-I", str(get_pip_path)]))

    log("Removing ._pth and adding path_fixes.pth")
    minor = latest_version.split(".")[1]
    embedded_pth = python_dir / f"python3{minor}._pth"
    if not embedded_pth.exists():
        raise RuntimeError(f"Expected embedded path file not found: {embedded_pth}")
    embedded_pth.unlink()
    (python_dir / "path_fixes.pth").write_text("import sys; sys.path.insert(0, '')\n", encoding="utf-8")

    log("Inserting Microsoft C Runtime")
    run_logged(["7z", "e", "-y", f"-o{str(python_dir)}", str(visual_c_name), visual_c_path_to_dlls])

    log("Installing dependencies")
    run_logged(wine_cmd([str(python_dir / "python.exe"), "-I", "-m", "pip", "install", "--no-compile", "-r", "./requirements.txt"]))

    log("Uninstalling unnecessary gevent stuff")
    run_logged(wine_cmd([str(python_dir / "python.exe"), "-I", "-m", "pip", "uninstall", "--yes", "cffi", "pycparser"]))
    shutil.rmtree(python_dir / "Lib/site-packages/gevent/tests", ignore_errors=True)
    shutil.rmtree(python_dir / "Lib/site-packages/gevent/testing", ignore_errors=True)
    remove_files_with_extensions(python_dir / "Lib/site-packages/gevent", [".html"])

    log("Uninstalling pip and others")
    run_logged(wine_cmd([str(python_dir / "python.exe"), "-I", "-m", "pip", "uninstall", "--yes", "pip", "wheel"]))

    log("Removing pyc files")
    remove_files_with_extensions(python_dir, [".pyc"])

    log("Removing dist-info and __pycache__")
    remove_distinfo_and_pycache(python_dir)

    log("Copying python distribution into release folder")
    dst_python = export_dir / "python"
    clean_tree(dst_python)
    shutil.copytree(python_dir, dst_python)

    output_filename = Path(f"./yt-local-{release_tag}-{suffix}.zip")
    if output_filename.exists():
        log("Removing previous zipped release")
        output_filename.unlink()

    log("Zipping release")
    run_logged(["7z", "a", "-mx=9", str(output_filename), str(export_dir)])

    log("Finished")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        LOGGER.exception("Fatal error")
        die(str(e))
