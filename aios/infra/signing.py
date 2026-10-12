"""Ed25519 release signatures; keys are never embedded in app packages."""
import base64
import hashlib
import json

from .errors import AiosError, require


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def crypto():
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
        return Ed25519PrivateKey, Ed25519PublicKey
    except ImportError as error:
        raise AiosError("NOT_SUPPORTED", "install vehicle-aios[release] to use Ed25519 packages") from error


def keygen():
    crypto()
    from cryptography.hazmat.primitives import serialization
    private = crypto()[0].generate()
    raw = private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"private_key": base64.b64encode(raw).decode(), "public_key": base64.b64encode(public).decode(),
            "key_id": hashlib.sha256(public).hexdigest()}


def sign(inventory, private_b64):
    crypto()
    from cryptography.hazmat.primitives import serialization
    private = crypto()[0].from_private_bytes(base64.b64decode(private_b64, validate=True))
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"algorithm": "Ed25519", "key_id": hashlib.sha256(public).hexdigest(),
            "signature": base64.b64encode(private.sign(canonical(inventory))).decode()}


def verify(inventory, signature, public_b64):
    try:
        require(isinstance(signature, dict) and signature.get("algorithm") == "Ed25519",
                "SIGNATURE_INVALID", "Ed25519 signature required")
        public = base64.b64decode(public_b64, validate=True)
        require(hashlib.sha256(public).hexdigest() == signature.get("key_id"), "SIGNATURE_INVALID", "key identity mismatch")
        crypto()[1].from_public_bytes(public).verify(base64.b64decode(signature["signature"], validate=True), canonical(inventory))
    except AiosError:
        raise
    except Exception as error:
        raise AiosError("SIGNATURE_INVALID", "release signature verification failed") from error
