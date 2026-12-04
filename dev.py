"""Build a Houdini package or register a live-source development package."""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import zipfile
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEV_PACKAGE = ROOT / "out" / "dev" / "blendkit_dev.json"
PROXOR_DIR = ROOT / "houdini" / "scripts" / "python" / "bk_houdini" / "bk_proxor"
PROXOR_SOURCE = PROXOR_DIR / "src"
LIB_DIR = ROOT / "houdini" / "scripts" / "python" / "bk_houdini" / "lib"
CLIENT_DIR = ROOT / "houdini" / "client"
CLIENT_SOURCE = ROOT / "bk_client" / "client"


def client_path(version: str) -> Path:
    system = platform.system().lower()
    system = "macos" if system == "darwin" else system
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    if system not in {"windows", "linux", "macos"} or machine not in {
        "x86_64",
        "arm64",
    }:
        raise RuntimeError(f"Unsupported client platform: {system}/{machine}")
    binary = f"bk_client-{system}-{machine}" + (".exe" if system == "windows" else "")
    return CLIENT_DIR / f"v{version}" / binary


def build_client() -> Path:
    """Build the shared client for the current host, as in the Maya dev build."""
    version = (CLIENT_SOURCE / "VERSION").read_text(encoding="utf-8").strip()
    target = client_path(version)
    target.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "CGO_ENABLED": "0"}
    subprocess.run(
        [
            "go",
            "build",
            "-o",
            str(target),
            "-ldflags",
            f"-X main.ClientVersion={version}",
            ".",
        ],
        cwd=CLIENT_SOURCE,
        env=env,
        check=True,
    )
    (CLIENT_DIR / "RESOLVED_VERSION").write_text(f"v{version}\n", encoding="utf-8")
    return target


def find_hython() -> Path:
    """Find a Houdini installation, preferring the active Houdini environment."""
    executable = "hython.exe" if sys.platform == "win32" else "hython"
    hfs = os.environ.get("HFS")
    if hfs and (Path(hfs) / "bin" / executable).is_file():
        return Path(hfs) / "bin" / executable
    on_path = shutil.which("hython")
    if on_path:
        return Path(on_path)

    if sys.platform == "win32":
        root = (
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Side Effects Software"
        )
        pattern = "Houdini *"
        binary = Path("bin") / executable
    elif sys.platform == "darwin":
        root = Path("/Applications/Houdini")
        pattern = "Houdini*"
        binary = Path(
            "Frameworks/Houdini.framework/Versions/Current/Resources/bin/hython"
        )
    else:
        root = Path("/opt")
        pattern = "hfs*"
        binary = Path("bin/hython")

    candidates = []
    for installation in root.glob(pattern):
        match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", installation.name)
        if match and (installation / binary).is_file():
            version = tuple(int(part or 0) for part in match.groups())
            if version >= (22, 0, 0):
                candidates.append((version, installation / binary))
    if not candidates:
        raise FileNotFoundError(
            "Houdini 22+ hython not found; supply --hython or --packages."
        )
    return max(candidates)[1]


def default_packages(hython: Path | None = None) -> Path:
    """Ask Houdini for its version-specific user preferences directory."""
    executable = hython if hython is not None else find_hython()
    script = (
        "import json, hou; "
        "print('BK_HOUDINI_PREFS=' + json.dumps("
        "[hou.applicationVersion()[:2], hou.getenv('HOUDINI_USER_PREF_DIR')]))"
    )
    try:
        result = subprocess.run(
            [str(executable), "-c", script],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Could not query Houdini preferences from {executable}:\n{exc.stderr or exc.stdout}"
        ) from exc
    prefix = "BK_HOUDINI_PREFS="
    for line in result.stdout.splitlines():
        if line.startswith(prefix):
            version, pref_dir = json.loads(line[len(prefix) :])
            if tuple(version) < (22, 0):
                raise ValueError(f"Houdini 22+ is required: {executable}")
            if not pref_dir:
                raise ValueError(
                    f"Houdini did not report a preferences directory: {executable}"
                )
            return Path(pref_dir) / "packages"
    raise RuntimeError(
        f"Could not determine Houdini preferences from {executable}: {result.stdout} {result.stderr}"
    )


def vendor() -> None:
    """Copy the installed pure-Python QtPy dependencies into the plugin."""
    for name in ("qtpy", "packaging"):
        dist = metadata.distribution(name)
        files = dist.files
        if files is None:
            raise RuntimeError(
                f"Package files unavailable for {name}; run project setup."
            )
        dist_info = next(
            (path.parts[0] for path in files if path.parts[0].endswith(".dist-info")),
            None,
        )
        if dist_info is None:
            raise RuntimeError(f"Package metadata unavailable for {name}.")
        for directory in (name, dist_info):
            shutil.copytree(
                dist.locate_file(directory),
                LIB_DIR / directory,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )


def require_vendor() -> None:
    for name in ("qtpy", "packaging"):
        if not (LIB_DIR / name / "__init__.py").is_file():
            raise FileNotFoundError(
                "QtPy dependencies are missing; run the VS Code project setup."
            )


def require_proxor() -> None:
    if not (PROXOR_SOURCE / "bk_proxor" / "prx_format.py").is_file():
        raise FileNotFoundError(
            "Proxor submodule is missing; run git submodule update --init --recursive"
        )


def build() -> Path:
    require_proxor()
    require_vendor()
    version_file = CLIENT_DIR / "RESOLVED_VERSION"
    if not version_file.is_file():
        raise FileNotFoundError(
            "Blendkit Client is missing; run the VS Code project setup."
        )
    version = version_file.read_text(encoding="utf-8").strip().lstrip("v")
    if not client_path(version).is_file():
        raise FileNotFoundError(
            "Blendkit Client binary is missing; run Build Blendkit Client."
        )
    output = ROOT / "out" / "blendkit-houdini-poc.zip"
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(ROOT / "LICENSE", "LICENSE")
        archive.writestr(
            "blendkit.json",
            json.dumps({"hpath": "$HOUDINI_PACKAGE_PATH/blendkit"}, indent=2),
        )
        for path in sorted((ROOT / "houdini").rglob("*")):
            if (
                path.is_file()
                and PROXOR_DIR not in path.parents
                and "__pycache__" not in path.parts
                and path.suffix != ".pyc"
            ):
                archive.write(
                    path, Path("blendkit") / path.relative_to(ROOT / "houdini")
                )
        for path in sorted((PROXOR_SOURCE / "bk_proxor").rglob("*.py")):
            archive.write(
                path,
                Path("blendkit/scripts/python/bk_houdini")
                / path.relative_to(PROXOR_SOURCE),
            )
    return output


def register(packages: Path) -> Path:
    require_proxor()
    require_vendor()
    packages = packages.expanduser().resolve()
    packages.mkdir(parents=True, exist_ok=True)
    target = packages / DEV_PACKAGE.name
    if target.exists():
        if DEV_PACKAGE.exists() and os.path.samefile(target, DEV_PACKAGE):
            return target
        raise FileExistsError(f"Refusing to overwrite existing package: {target}")
    DEV_PACKAGE.parent.mkdir(parents=True, exist_ok=True)
    DEV_PACKAGE.write_text(
        json.dumps({"hpath": str(ROOT / "houdini")}, indent=2),
        encoding="utf-8",
    )
    os.link(DEV_PACKAGE, target)
    return target


def unregister(packages: Path) -> None:
    target = packages.expanduser().resolve() / DEV_PACKAGE.name
    if not target.exists():
        raise FileNotFoundError(f"Package not found: {target}")
    if not DEV_PACKAGE.exists() or not os.path.samefile(target, DEV_PACKAGE):
        raise RuntimeError(
            f"Refusing to remove a package not linked to this checkout: {target}"
        )
    target.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("build")
    subparsers.add_parser("vendor")
    subparsers.add_parser("client")
    for command in ("register", "unregister"):
        subparser = subparsers.add_parser(command)
        subparser.add_argument(
            "--packages", type=Path, help="Override the Houdini packages directory"
        )
        subparser.add_argument("--hython", type=Path, help="Houdini hython executable")
    args = parser.parse_args()
    if args.command == "build":
        print(f"Built {build()}")
    elif args.command == "vendor":
        vendor()
        print(f"Vendored QtPy dependencies in {LIB_DIR}")
    elif args.command == "client":
        print(f"Built {build_client()}")
    elif args.command == "register":
        packages = (
            args.packages
            if args.packages is not None
            else default_packages(args.hython)
        )
        print(f"Registered {register(packages)}")
    else:
        packages = (
            args.packages
            if args.packages is not None
            else default_packages(args.hython)
        )
        unregister(packages)
        print("Unregistered development package")


if __name__ == "__main__":
    main()
