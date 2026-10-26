"""Packaged models: a model artifact is a signed, content-addressed, inspectable resource.

The format is the Ollama shape: a manifest describing the model, blobs addressed by
their own sha256, everything inside one zip. The trust machinery is the platform's
own Ed25519 publisher trust, unchanged - a model package publisher is the same kind
of party as an app package publisher, so introducing a second trust system would
mean a second place for an operator to forget a revocation.

Blobs are small in this build (bounded by the same 16 MiB ceiling as an app
package). Real model weights ride outside this path on a device with a filesystem
big enough for them; what matters is that the *identity* chain - manifest, blob
hashes, publisher signature - is already in place when they do.
"""
import hashlib
import json
import zipfile

from ..infra.database.store import encode
from ..infra.errors import AiosError, require, text
from ..infra.package.bundle import MAX_MODEL_PACKAGE, read_package
from ..infra.signing import sign, verify

MANIFEST_NAME = "model-package.json"

# Field closure is the same discipline the app manifest follows: an unknown field is a
# future semantic nobody agreed to, not a harmless extra key.
MANIFEST_FIELDS = {"name", "family", "parameters", "quantization", "license",
                   "target_soc", "sdk_version", "blobs", "_comment"}
BLOB_FIELDS = {"path", "bytes", "sha256"}


def model_package_manifest(data):
    """Validate the model-package.json document."""
    require(isinstance(data, dict) and set(data) <= MANIFEST_FIELDS,
            "INVALID_ARGUMENT", "unsupported model package fields: %s"
            % sorted(set(data or ()) - MANIFEST_FIELDS))
    name = text(data.get("name"), "name", 128)
    require(name and not name.startswith("/") and "\\" not in name,
            "INVALID_ARGUMENT", "invalid model package name")
    for field in ("family", "quantization", "license"):
        text(data.get(field, ""), field, 128)
    if "parameters" in data:
        require(isinstance(data["parameters"], int) and 0 < data["parameters"] <= 2**40,
                "INVALID_ARGUMENT", "parameters must be a positive integer")
    blobs = data.get("blobs", [])
    require(isinstance(blobs, list) and 0 < len(blobs) <= 64, "INVALID_ARGUMENT",
            "model package requires 1..64 blobs")
    seen = set()
    for blob in blobs:
        require(isinstance(blob, dict) and set(blob) <= BLOB_FIELDS,
                "INVALID_ARGUMENT", "invalid blob entry")
        path = text(blob.get("path"), "blob path", 256)
        require(path == "blobs/" + path.split("/")[-1] and not path.startswith("/"),
                "INVALID_ARGUMENT", "blob path must be blobs/<name>")
        require(isinstance(blob.get("bytes"), int) and 0 < blob["bytes"] <= MAX_MODEL_PACKAGE,
                "INVALID_ARGUMENT", "blob bytes out of range")
        require(isinstance(blob.get("sha256"), str) and len(blob["sha256"]) == 64
                and all(c in "0123456789abcdef" for c in blob["sha256"]),
                "INVALID_ARGUMENT", "blob sha256 malformed")
        require(path not in seen, "INVALID_ARGUMENT", "duplicate blob path")
        seen.add(path)
    return data


def pack_model(source, destination, private_key=None):
    """Bundle a model package directory (manifest + blobs/) into a signed zip."""
    from pathlib import Path
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    require(source.is_dir(), "INVALID_ARGUMENT", "model package directory required")
    require(not destination.is_relative_to(source), "INVALID_ARGUMENT", "output must be outside source")
    files = {}
    for path in sorted(source.rglob("*")):
        if any(part in {"__pycache__", ".git"} for part in path.relative_to(source).parts):
            continue
        require(not path.is_symlink(), "INVALID_ARGUMENT", "symlinks are not allowed")
        if path.is_file():
            files[path.relative_to(source).as_posix()] = path.read_bytes()
    require(MANIFEST_NAME in files, "INVALID_ARGUMENT", "model-package.json required")
    manifest = model_package_manifest(json.loads(files[MANIFEST_NAME]))
    for blob in manifest["blobs"]:
        require(blob["path"] in files, "INVALID_ARGUMENT", "blob missing: " + blob["path"])
        require(len(files[blob["path"]]) == blob["bytes"] and
                hashlib.sha256(files[blob["path"]]).hexdigest() == blob["sha256"],
                "INTEGRITY_ERROR", "blob hash mismatch: " + blob["path"])
    integrity = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    signature = sign(integrity, private_key) if private_key else None
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr("integrity.json", encode(integrity))
        if signature:
            archive.writestr("signature.json", encode(signature))
    return {"path": str(destination), "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()}


def read_model_package(data):
    """Read and fully validate a model package payload.

    The generic bundle reader does the path-traversal/symlink/duplicate-entry work;
    what is added here is the model manifest validation and the blob hash re-check
    against the *manifest's* declared sha256 (the inventory hash proves transport
    integrity; the manifest hash proves the manifest describes these blobs).
    """
    package = read_package(data, manifest_name=MANIFEST_NAME, max_package=MAX_MODEL_PACKAGE)
    require(MANIFEST_NAME in package["files"], "INVALID_PACKAGE", "model-package.json missing")
    try:
        manifest = model_package_manifest(json.loads(package["files"][MANIFEST_NAME]))
    except (ValueError, UnicodeError) as error:
        raise AiosError("INVALID_PACKAGE", "model package manifest is not valid JSON") from error
    for blob in manifest["blobs"]:
        content = package["files"].get(blob["path"])
        require(content is not None, "INVALID_PACKAGE", "blob missing: " + blob["path"])
        require(len(content) == blob["bytes"] and hashlib.sha256(content).hexdigest() == blob["sha256"],
                "INTEGRITY_ERROR", "blob hash mismatch: " + blob["path"])
    package["model"] = manifest
    return package


def blob_bytes(package):
    """Total blob payload size, for residency accounting."""
    return sum(blob["bytes"] for blob in package["model"]["blobs"])
