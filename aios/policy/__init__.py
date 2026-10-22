"""Cross-cutting platform rules: permissions, digests, schemas, quotas, governance.

Every domain package (``agent``, ``services``, ``skills``, ``tools``, ``rag``,
``memory``, ``session``, ``mcp``, ``models``) enforces the same tenant, version, schema
and size rules. They live here so that no domain package has to depend on another one for
them, which keeps the import graph acyclic:

    infra  ->  policy  ->  domain packages  ->  control  ->  interface

This package is pure: it decides, it does not query. Every statement it needs lives in
``infra.database.repos``, and ``tests/test_layering.py`` refuses any SQL under here - a
rule that could edit the database is not a rule any more.
"""
from .approvals import Approvals
from .assets import Assets
from .auth import digest, permit, readable, uid
from .guardrails import (GUARDRAILS, STAGES, apply_guardrails, validate_guardrails)
from .hooks import REDACTED_FIELDS, Hooks, redact
from .quotas import state_budget, state_bytes
from .sharing import sharing
from .schema_rules import schema_check, schema_validate

__all__ = ["Assets", "Approvals", "Hooks", "GUARDRAILS", "REDACTED_FIELDS", "STAGES",
           "apply_guardrails", "digest", "permit", "readable", "redact", "schema_check",
           "schema_validate", "sharing", "state_budget", "state_bytes", "uid",
           "validate_guardrails"]