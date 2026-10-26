"""Portable integrity-checked development bundles. Publisher signatures are not implied."""
import hashlib
import io
import json
import zipfile
from pathlib import Path, PurePosixPath

from ..errors import require
from ..manifest import relative_path, validate_manifest
from ..signing import sign
from ..database.store import encode

MAX_PACKAGE = 16777216
# Model packages and app packages share the packaging format, not the size class: a
# small model's Q4 weights do not fit 16 MiB, and the app ceiling bounds a code payload
# an operator reviews, not an inference asset. The model ceiling is its own decision,
# and tightening one must not silently tighten the other (DDS-059).
MAX_MODEL_PACKAGE = 2 * 1024 * 1024 * 1024


def pack(source, destination, private_key=None):
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    require(source.is_dir(), "INVALID_ARGUMENT", "application directory required")
    require(not destination.is_relative_to(source), "INVALID_ARGUMENT", "output must be outside source directory")
    files = {}
    for path in sorted(source.rglob("*")):
        if any(part in {"__pycache__", ".git", ".aios"} for part in path.relative_to(source).parts):
            continue
        require(not path.is_symlink(), "INVALID_ARGUMENT", "symlinks are not allowed")
        if path.is_file():
            require(len(files) < 256, "INVALID_ARGUMENT", "too many package files")
            require(path.stat().st_size <= MAX_PACKAGE, "INVALID_ARGUMENT", "file too large")
            files[path.relative_to(source).as_posix()] = path.read_bytes()
    require("manifest.json" in files and "integrity.json" not in files and "signature.json" not in files,
            "INVALID_ARGUMENT", "manifest required; integrity.json is reserved")
    require(sum(map(len, files.values())) <= MAX_PACKAGE, "INVALID_ARGUMENT", "package too large")
    validate_manifest(json.loads(files["manifest.json"]))
    integrity = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    signature = sign(integrity, private_key) if private_key else None
    # Exclusive create avoids silently overwriting a release artifact.
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr("integrity.json", encode(integrity))
        if signature:
            archive.writestr("signature.json", encode(signature))
    return {"path": str(destination), "files": len(files), "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()}


def inspect_package(path):
    require(Path(path).stat().st_size <= MAX_PACKAGE + 1048576, "INVALID_ARGUMENT", "archive too large")
    return read_package(Path(path).read_bytes())["manifest"]


def read_package(data, manifest_name="manifest.json", max_package=MAX_PACKAGE):
    require(len(data) <= max_package + 1048576, "INVALID_ARGUMENT", "archive too large")
    try:
        return _read_package(data, manifest_name, max_package)
    except (zipfile.BadZipFile, ValueError, KeyError, UnicodeError) as error:
        from ..errors import AiosError
        raise AiosError("INVALID_PACKAGE", "invalid package contents") from error


def _read_package(data, manifest_name="manifest.json", max_package=MAX_PACKAGE):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        require(len(names) <= 258 and len({n.casefold() for n in names}) == len(names), "INVALID_ARGUMENT", "duplicate/excess entries")
        require(sum(info.file_size for info in infos) <= max_package + 65536, "INVALID_ARGUMENT", "expanded package too large")
        for name in names:
            relative_path(name, "package path")
            p = PurePosixPath(name)
            require(not p.is_absolute() and ".." not in p.parts and "\\" not in name and ":" not in name,
                    "INVALID_ARGUMENT", "unsafe package path")
            require(not any(c in name for c in '<>"|?*') and all(
                not part.endswith((" ", ".")) and part.split(".")[0].upper() not in
                {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
                for part in p.parts), "INVALID_ARGUMENT", "nonportable package path")
        require(all((info.external_attr >> 16) & 0o170000 != 0o120000 and not info.is_dir() and
                    not info.flag_bits & 1 for info in infos), "INVALID_ARGUMENT", "symlink/directory/encrypted entry forbidden")
        require("integrity.json" in names and manifest_name in names, "INVALID_ARGUMENT", "invalid package")
        integrity = json.loads(archive.read("integrity.json"))
        require(isinstance(integrity, dict) and set(integrity) == set(names) - {"integrity.json", "signature.json"},
                "INVALID_ARGUMENT", "integrity inventory mismatch")
        files = {name: archive.read(name) for name in integrity}
        for name, digest in integrity.items():
            require(hashlib.sha256(files[name]).hexdigest() == digest,
                    "INTEGRITY_ERROR", "package content hash mismatch")
        manifest_document = json.loads(files[manifest_name])
        if manifest_name != "manifest.json":
            # A model package's manifest is validated by the model layer, not here:
            # bundle.py knows packaging, models.py knows models (layering).
            return {"manifest": manifest_document, "files": files,
                    "inventory": integrity, "digest": hashlib.sha256(data).hexdigest(),
                    "signature": json.loads(archive.read("signature.json")) if "signature.json" in names else None}
        return {"manifest": validate_manifest(manifest_document), "files": files,
                "inventory": integrity, "digest": hashlib.sha256(data).hexdigest(),
                "signature": json.loads(archive.read("signature.json")) if "signature.json" in names else None}
