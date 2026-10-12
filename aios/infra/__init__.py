"""Infrastructure: errors, schema, signing, egress, manifest, catalog, loader.

The leaf layer. Nothing here may import a domain package.
"""
from .catalog import METHODS, METHOD_INDEX, contract_info, describe
from .errors import AiosError, integer, require, text
from .manifest import PERMISSIONS, RESOURCES, relative_path, validate_manifest
from .schema import KEYWORDS, check_schema, finite_number, validate
from .signing import canonical, crypto, keygen, sign, verify
from .egress import open_request

__all__ = [
    "METHODS", "METHOD_INDEX", "contract_info", "describe",
    "AiosError", "require", "text", "integer",
    "PERMISSIONS", "RESOURCES", "permission_name", "relative_path",
    "validate_manifest",
    "KEYWORDS", "check_schema", "finite_number", "validate",
    "canonical", "crypto", "keygen", "sign", "verify",
    "open_request",
]
