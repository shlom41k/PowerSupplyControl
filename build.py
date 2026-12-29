"""Build a native one-file PowerSupplyControl application using PyInstaller.

Use Python 3.14 (the CI baseline) or 3.15 with compatible installed
dependencies. Run on Windows to produce a Windows EXE; Linux builds are
native Linux binaries for development/smoke testing only.
"""
from datetime import datetime
from pathlib import Path
import os
import re
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
NAME = "PowerSupplyControl"
PACKAGE = ROOT / "src" / "power_supply_control"
VERSION = runpy.run_path(str(PACKAGE / "__init__.py"))["__version__"]


def git_value(*args):
    try:
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def build_metadata():
    commit = os.environ.get("CI_COMMIT_SHA") or git_value("rev-parse", "HEAD") or "local"
    stamp = os.environ.get("CI_COMMIT_TIMESTAMP") or git_value("log", "-1", "--format=%cI")
    try:
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00")).strftime("%Y%m%d")
    except ValueError:
        date = datetime.now().astimezone().strftime("%Y%m%d")
    return commit, date


def windows_version_resource(path, commit, date):
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:-(dev|rc)\.([1-9][0-9]*))?", VERSION)
    if match is None:
        raise ValueError("Expected major.minor.patch or major.minor.patch-dev.N / -rc.N.")
    version_tuple = (*map(int, match.groups()[:3]), 0)
    prerelease_flag = "0x2" if match.group(4) else "0x0"
    if any(not 0 <= value <= 65535 for value in version_tuple):
        raise ValueError("Windows version components must fit in 16 bits.")
    values = {
        "FileDescription": "PowerSupplyControl",
        "FileVersion": VERSION,
        "InternalName": NAME,
        "OriginalFilename": NAME + ".exe",
        "ProductName": NAME,
        "ProductVersion": VERSION,
        "Comments": f"Build date: {date}; commit: {commit}",
    }
    strings = ",\n          ".join(f"StringStruct({key!r}, {value!r})" for key, value in values.items())
    resource = f"""VSVersionInfo(
    ffi=FixedFileInfo(filevers={version_tuple!r}, prodvers={version_tuple!r},
                      mask=0x3f, flags={prerelease_flag}, OS=0x40004, fileType=0x1,
                      subtype=0x0, date=(0, 0)),
    kids=[
      StringFileInfo([StringTable('040904B0', [
          {strings}
      ])]),
      VarFileInfo([VarStruct('Translation', [1033, 1200])])
    ]
)
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(resource, encoding="utf-8")


def build():
    if sys.version_info[:2] not in ((3, 14), (3, 15)):
        raise SystemExit("Build with Python 3.14 or 3.15. CI uses Python 3.14.")
    commit, date = build_metadata()
    # Optional build metadata; no Git repo is required for a local source build.
    (PACKAGE / "_build_info.py").write_text(
        f"VERSION = {VERSION!r}\nBUILD_DATE = {date!r}\nCOMMIT = {commit!r}\n",
        encoding="utf-8")
    command = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--onefile", "--windowed", "--name", NAME, "--paths", "src",
        "--collect-data", "pyqtgraph",
        "--add-data", "src/power_supply_control/config/devices.json:power_supply_control/config",
        "--add-data", "src/power_supply_control/resources/PowerSupplyControl.ico:power_supply_control/resources",
        "--hidden-import", "power_supply_control._build_info",
    ]
    if sys.platform == "win32":
        resource = ROOT / "build" / "release-version.txt"
        windows_version_resource(resource, commit, date)
        command += ["--icon", "src/power_supply_control/resources/PowerSupplyControl.ico",
                    "--version-file", str(resource)]
    command.append("src/gui_main.py")
    subprocess.run(command, cwd=ROOT, check=True)
    output = ROOT / "dist" / (NAME + (".exe" if sys.platform == "win32" else ""))
    if not output.is_file() or not output.stat().st_size:
        raise RuntimeError(f"Expected executable was not produced: {output}")
    print(f"Built {NAME} {VERSION}: {output}")


if __name__ == "__main__":
    build()
