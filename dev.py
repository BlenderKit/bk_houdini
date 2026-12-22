"""Build a Houdini package or register a live-source development package."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
import zipfile
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
DEV_PACKAGE = ROOT / "out" / "dev" / "blendkit_dev.json"
PROXOR_DIR = ROOT / "houdini" / "scripts" / "python" / "bk_houdini" / "bk_proxor"
PROXOR_SOURCE = PROXOR_DIR / "src"
LIB_DIR = ROOT / "houdini" / "scripts" / "python" / "bk_houdini" / "lib"
CLIENT_DIR = ROOT / "houdini" / "client"
CLIENT_SOURCE = ROOT / "bk_client" / "client"
CLIENT_MODULE = PROXOR_DIR.parent / "client.py"
CLIENT_RELEASE_REPO = "BlenderKit/bk_client"
CLIENT_RELEASE_ASSET = "bk_client.zip"
CLIENT_BINARIES = (
    "bk_client-windows-x86_64.exe",
    "bk_client-windows-arm64.exe",
    "bk_client-linux-x86_64",
    "bk_client-linux-arm64",
    "bk_client-macos-x86_64",
    "bk_client-macos-arm64",
)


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
    _write_package(output)
    return output


def _write_package(output, *, client_bundle=None, build_info=None):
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
                and (client_bundle is None or CLIENT_DIR not in path.parents)
                and (
                    build_info is None
                    or path
                    != ROOT
                    / "houdini"
                    / "scripts"
                    / "python"
                    / "bk_houdini"
                    / "_build_version.py"
                )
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
        if client_bundle is not None:
            with zipfile.ZipFile(client_bundle) as bundle:
                version, members = _client_bundle_contents(bundle)
                archive.writestr("blendkit/client/RESOLVED_VERSION", f"v{version}\n")
                for member, relative in members:
                    target = zipfile.ZipInfo(f"blendkit/client/v{version}/{relative}")
                    target.create_system = 3
                    mode = (
                        0o755
                        if relative in CLIENT_BINARIES and not relative.endswith(".exe")
                        else 0o644
                    )
                    target.external_attr = (stat.S_IFREG | mode) << 16
                    archive.writestr(
                        target, bundle.read(member), compress_type=zipfile.ZIP_DEFLATED
                    )
        if build_info is not None:
            archive.writestr(
                "blendkit/scripts/python/bk_houdini/_build_version.py",
                "# Generated at release build time.\n"
                + "".join(f"{key} = {value!r}\n" for key, value in build_info.items()),
            )
            archive.writestr(
                "INSTALL.txt",
                f"Blendkit for Houdini {build_info['VERSION']} ({build_info['CHANNEL']})\n\n"
                "Requires Houdini 22+ and Blender 5+ (installed separately).\n"
                "Extract blendkit.json and the blendkit directory together into your\n"
                "Houdini user preferences packages directory, then restart Houdini.\n"
                "Do not enable the live-source dev package at the same time.\n"
                "Solaris USD/MaterialX is the recommended/default workflow.\n"
                "QtPy, Proxor and the published Client binaries/tools are bundled.\n",
            )


def _client_bundle_contents(bundle):
    names = set(bundle.namelist())
    version_file = next(
        (name for name in ("client/VERSION", "VERSION") if name in names), None
    )
    if version_file is None:
        raise ValueError("Client bundle is missing VERSION.")
    version = bundle.read(version_file).decode("utf-8").strip().lstrip("v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(f"Invalid Client bundle version: {version}")
    members = []
    seen = set()
    for member in bundle.infolist():
        if member.is_dir():
            continue
        name = member.filename
        relative = name.removeprefix("client/")
        if (
            "\\" in name
            or PurePosixPath(name).is_absolute()
            or ".." in PurePosixPath(name).parts
            or ":" in relative
            or not relative
        ):
            raise ValueError(f"Invalid Client bundle path: {name}")
        if relative in seen:
            raise ValueError(f"Duplicate Client bundle path: {relative}")
        seen.add(relative)
        members.append((member, relative))
    available = {relative for member, relative in members if member.file_size > 0}
    missing = set(CLIENT_BINARIES) - available
    if missing:
        raise ValueError(
            f"Client bundle is missing binaries: {', '.join(sorted(missing))}"
        )
    if "tools/export_usd.py" not in available:
        raise ValueError("Client bundle is missing tools/export_usd.py.")
    return version, members


def next_release_base(base):
    """Return X.Y of the upcoming release: a minor after the newest stable tag.

    Returns base if that is higher. Needs the git tags, a shallow clone has none.
    """
    tags = subprocess.run(
        ["git", "tag", "--list", "v*"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    released = [
        (int(major), int(minor))
        for major, minor in re.findall(r"^v(\d+)\.(\d+)\.\d{10}$", tags, re.MULTILINE)
    ]
    major, minor = max(released, default=(0, -1))
    base_major, base_minor = map(int, base.split("."))
    major, minor = max((major, minor + 1), (base_major, base_minor))
    return f"{major}.{minor}"


def compute_version(channel, explicit=None):
    if channel not in {"alpha", "stable"}:
        raise ValueError(f"Invalid release channel: {channel}")
    if explicit is not None:
        pattern = r"\d+\.\d+\.\d{10}" + ("-alpha" if channel == "alpha" else "")
        if not re.fullmatch(pattern, explicit):
            raise ValueError(f"Invalid {channel} release version: {explicit}")
        return explicit
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = project["project"]["version"]
    match = re.fullmatch(r"(\d+\.\d+)\.\d+", version)
    if match is None:
        raise ValueError(f"Invalid project version: {version}")
    stamp = datetime.now(UTC).strftime("%y%m%d%H%M")
    base = next_release_base(match[1])
    return f"{base}.{stamp}" + ("-alpha" if channel == "alpha" else "")


def _github_json(path):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Blendkit-Houdini",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        f"https://api.github.com/repos/{CLIENT_RELEASE_REPO}/{path}", headers=headers
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def read_client_version_pin() -> str:
    """Read the pinned Client series (vX.Y) without importing the Houdini package."""
    source = CLIENT_MODULE.read_text(encoding="utf-8")
    match = re.search(r'^CLIENT_VERSION = "(v\d+\.\d+)"$', source, re.MULTILINE)
    if match is None:
        raise ValueError(f"Missing or invalid CLIENT_VERSION in {CLIENT_MODULE}")
    return match[1]


def download_client_release(destination):
    pin = read_client_version_pin()
    pattern = re.compile(rf"^{re.escape(pin)}\.(\d+)$")
    releases = _github_json("releases?per_page=100")
    candidates = [
        (int(found[1]), release)
        for release in releases
        if not release.get("draft")
        and not release.get("prerelease")
        and (found := pattern.fullmatch(release.get("tag_name", "")))
    ]
    if not candidates:
        raise RuntimeError(f"No published Client release found for {pin}.*")
    published = max(candidates, key=lambda candidate: candidate[0])[1]
    asset = next(
        (
            asset
            for asset in published.get("assets", [])
            if asset["name"] == CLIENT_RELEASE_ASSET
        ),
        None,
    )
    if asset is None:
        raise RuntimeError(
            f"Client release {published['tag_name']} has no {CLIENT_RELEASE_ASSET}."
        )
    print(
        f"Downloading published Client {published['tag_name']} ({CLIENT_RELEASE_ASSET})"
    )
    request = urllib.request.Request(
        asset["browser_download_url"], headers={"User-Agent": "Blendkit-Houdini"}
    )
    with (
        urllib.request.urlopen(request, timeout=120) as response,
        destination.open("wb") as output,
    ):
        shutil.copyfileobj(response, output)
    digest = asset.get("digest")
    if (
        digest is not None
        and digest != "sha256:" + hashlib.sha256(destination.read_bytes()).hexdigest()
    ):
        raise ValueError("Downloaded Client bundle checksum does not match GitHub.")
    with zipfile.ZipFile(destination) as bundle:
        version, _ = _client_bundle_contents(bundle)
    if f"v{version}" != published["tag_name"]:
        raise ValueError("Client bundle version does not match its release tag.")


def release(channel="alpha", client_build=None, *, version=None):
    """Package the published signed Client, never the local development binaries."""
    require_proxor()
    require_vendor()
    version = compute_version(channel, version)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    info = {
        "VERSION": version,
        "CHANNEL": channel,
        "BUILD_TIME": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "GIT_COMMIT": commit,
    }
    output = ROOT / "out" / f"blendkit-houdini-{version}.zip"
    with tempfile.TemporaryDirectory() as directory:
        local = client_build or os.environ.get("BLENDKIT_CLIENT_BINARIES")
        if local:
            bundle_path = Path(local).expanduser().resolve()
            if bundle_path.is_dir():
                bundle_path /= CLIENT_RELEASE_ASSET
        else:
            bundle_path = Path(directory) / CLIENT_RELEASE_ASSET
            download_client_release(bundle_path)
        with zipfile.ZipFile(bundle_path) as bundle:
            _client_bundle_contents(bundle)
        try:
            _write_package(output, client_bundle=bundle_path, build_info=info)
        except Exception:
            output.unlink(missing_ok=True)
            raise
    checksum = hashlib.sha256(output.read_bytes()).hexdigest()
    (output.parent / "SHA256SUMS.txt").write_text(
        f"{checksum}  {output.name}\n", encoding="utf-8"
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
    release_parser = subparsers.add_parser("release")
    release_parser.add_argument(
        "--channel", choices=("alpha", "stable"), default="alpha"
    )
    release_parser.add_argument(
        "--client-build",
        type=Path,
        help="Published signed bk_client.zip or its directory",
    )
    release_parser.add_argument(
        "--version", help="Override the timestamped release version"
    )
    for command in ("register", "unregister"):
        subparser = subparsers.add_parser(command)
        subparser.add_argument(
            "--packages", type=Path, help="Override the Houdini packages directory"
        )
        subparser.add_argument("--hython", type=Path, help="Houdini hython executable")
    args = parser.parse_args()
    if args.command == "build":
        print(f"Built {build()}")
    elif args.command == "release":
        print(f"Built {release(args.channel, args.client_build, version=args.version)}")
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
