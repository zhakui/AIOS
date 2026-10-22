import base64
import hashlib
import json
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from ..infra.errors import require, text
from ..infra.package.bundle import read_package
from ..infra.schema import check_schema
from ..infra.signing import crypto, verify
from ..infra.database.store import encode, token_hash
from ..agent.definitions import dag as validate_dag


class Releases:
    def __init__(self, store, supervisor):
        self.store = store
        self.supervisor = supervisor

    def trust(self, public_key, app_prefix):
        text(public_key, "public_key", 128)
        text(app_prefix, "app_prefix", 128)
        require(app_prefix.endswith(".") and all(p.isalnum() for p in app_prefix[:-1].split(".")),
                "INVALID_ARGUMENT", "publisher scope must be a reverse-domain prefix ending in '.'")
        try:
            raw = base64.b64decode(public_key, validate=True)
            crypto()[1].from_public_bytes(raw)
        except (ValueError, TypeError) as error:
            from ..infra.errors import AiosError
            raise AiosError("INVALID_ARGUMENT", "invalid Ed25519 public key") from error
        key_id = hashlib.sha256(raw).hexdigest()
        self.store.db.execute("INSERT OR REPLACE INTO trust_keys VALUES(?,?,?,0)", (key_id, public_key, app_prefix))
        return {"key_id": key_id, "app_prefix": app_prefix}

    def active(self, app_id):
        row = self.store.db.execute("SELECT releases.* FROM releases JOIN deployments ON releases.digest=deployments.active WHERE deployments.app_id=?", (app_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        inventory = self.store.db.execute("SELECT inventory FROM release_integrity WHERE digest=?", (row["digest"],)).fetchone()
        result["inventory"] = json.loads(inventory[0]) if inventory else None
        return result

    def recover_credentials(self):
        if self.supervisor.root is None:
            return
        for row in self.store.db.execute("SELECT a.* FROM apps a JOIN deployments d ON a.id=d.app_id").fetchall():
            path = self.supervisor.token_path(row["id"])
            token = path.read_text(encoding="utf-8") if path.exists() else secrets.token_urlsafe(32)
            require(len(token) >= 32, "INVALID_STATE", "managed credential file corrupt")
            if token_hash(token) != row["token_hash"]:
                self.supervisor.credential(row["id"], token)
                self.store.db.execute("UPDATE apps SET token_hash=? WHERE id=?", (token_hash(token), row["id"]))
                self.store.event("app.credential.recovered", {}, row["id"], row["user_id"])

    def prepare(self, data):
        require(self.supervisor.root is not None, "NOT_SUPPORTED", "package deployment requires app_root")
        package = read_package(data)
        signature = package["signature"]
        require(isinstance(signature, dict), "SIGNATURE_REQUIRED", "executable deployment requires publisher signature")
        key = self.store.db.execute("SELECT * FROM trust_keys WHERE id=? AND revoked=0", (signature.get("key_id"),)).fetchone()
        require(key is not None, "UNTRUSTED_PUBLISHER", "publisher is not trusted")
        verify(package["inventory"], signature, key["public_key"])
        manifest = package["manifest"]
        require(manifest["app"]["id"].startswith(key["app_prefix"]), "PERMISSION_DENIED", "publisher outside application scope")
        self.supervisor.support(manifest)
        require(manifest["runtime"]["type"] in ("agent", "native", "android"), "NOT_SUPPORTED", "unsupported package runtime")
        entry = manifest["runtime"].get("entrypoint")
        require(entry in package["files"], "INVALID_PACKAGE", "entrypoint is not a package file")
        if manifest["runtime"]["type"] == "agent":
            require(entry.endswith(".py"), "INVALID_PACKAGE", "agent process entrypoint must be a Python file")
        if manifest["runtime"]["type"] == "android":
            require(self.supervisor.android is not None, "NOT_SUPPORTED", "configure the existing Android guest first")
            require(entry.endswith(".apk") and "android" in manifest["runtime"], "INVALID_PACKAGE", "Android package needs APK entrypoint and version_code")
            require(not manifest["runtime"].get("args"), "NOT_SUPPORTED", "Android host does not interpret process args")
        exports = []
        for export in manifest.get("exports", []):
            try:
                schemas = json.loads(package["files"][export["schema"]])
                definition = json.loads(package["files"][export.get("workflow", "workflows/" + export["name"] + ".json")])
            except (KeyError, ValueError) as error:
                from ..infra.errors import AiosError
                raise AiosError("INVALID_PACKAGE", "export schema/workflow missing or invalid") from error
            require(isinstance(schemas, dict) and set(schemas) == {"input", "output"}, "INVALID_SCHEMA", "export requires input/output schemas")
            check_schema(schemas["input"])
            check_schema(schemas["output"])
            # An export is a DAG, the same form `workflow.run` executes. The sequential
            # step form is gone: it had its own engine, its own table and its own
            # expression evaluator, none of which participated in run budgets, stall
            # detection or provenance revalidation.
            validate_dag(definition)
            exports.append({**export, "schemas": schemas, "definition": definition,
                            "permission": export.get("permission", "capability." + export["name"] + ".invoke")})
        package["exports"] = exports
        package["publisher"] = key["id"]
        root = self.supervisor.root / "releases"
        root.mkdir(parents=True, exist_ok=True)
        target = root / package["digest"]
        if not target.exists():
            stage = Path(tempfile.mkdtemp(prefix="stage-", dir=root))
            try:
                for name, content in package["files"].items():
                    path = stage / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as stream:
                        stream.write(content)
                        stream.flush()
                        os.fsync(stream.fileno())
                if manifest["runtime"]["type"] == "native":
                    (stage / entry).chmod(0o755)
                os.replace(stage, target)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
        package["path"] = str(target)
        return package

    def deploy(self, package, grants, user_id):
        db = self.store.db
        manifest = package["manifest"]
        application_id = manifest["app"]["id"]
        app_id = self.store.choose_installation(application_id, user_id)
        row = db.execute("SELECT * FROM apps WHERE id=?", (app_id,)).fetchone()
        current = self.active(app_id)
        if row:
            require(row["user_id"] == user_id, "CONFLICT", "installation belongs to another user")
            require(row["state"] in ("installed", "stopped", "suspended"), "INVALID_STATE", "stop the application before updating")
            old = json.loads(row["manifest"])
            require(old["runtime"]["type"] == manifest["runtime"]["type"], "MIGRATION_REQUIRED", "runtime type cannot change during upgrade")
            require(tuple(map(int, manifest["app"]["version"].split("."))) > tuple(map(int, old["app"]["version"].split("."))),
                    "VERSION_CONFLICT", "upgrade version must increase; use rollback for older releases")
            require(old["app"].get("data_version", 1) == manifest["app"].get("data_version", 1),
                    "MIGRATION_REQUIRED", "data schema changes require a migration implementation")
            if current:
                require(current["publisher"] == package["publisher"], "UNTRUSTED_PUBLISHER", "publisher change requires explicit reprovisioning")
        require(isinstance(grants, list) and all(isinstance(p, str) for p in grants) and
                set(grants) <= set(manifest["permissions"]), "INVALID_ARGUMENT", "grants exceed manifest")
        text(user_id, "user_id", 128)
        used = db.execute("SELECT COALESCE(SUM(bytes),0) FROM objects WHERE app_id=?", (app_id,)).fetchone()[0]
        require(used <= manifest["resources"]["storage_quota_bytes"], "QUOTA_EXCEEDED", "new storage budget is below retained data size")
        deployment = db.execute("SELECT * FROM deployments WHERE app_id=?", (app_id,)).fetchone()
        generation = deployment["generation"] + 1 if deployment else 1
        token = secrets.token_urlsafe(32)
        android_key = "android.pending." + app_id
        if manifest["runtime"]["type"] == "android":
            others = db.execute("SELECT 1 FROM installations i JOIN deployments d ON i.id=d.app_id WHERE i.application_id=? AND i.id!=?", (application_id, app_id)).fetchone()
            require(not others, "NOT_SUPPORTED", "map a separate Android guest/user before managing a second APK installation")
            host = self.supervisor.android
            pending = db.execute("SELECT value FROM meta WHERE key=?", (android_key,)).fetchone()
            intent = json.loads(pending[0]) if pending else None
            require(intent is None or intent["digest"] == package["digest"], "ANDROID_RECONCILIATION_REQUIRED",
                    "retry the exact pending signed package before another update")
            owned = current is not None or intent is not None
            require(owned or host.installed_version(application_id) is None, "CONFLICT", "refusing to replace an APK outside AIOS ownership")
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (android_key, encode({
                "digest": package["digest"], "version_code": manifest["runtime"]["android"]["version_code"],
                "android_user": host.user, "previous": current["digest"] if current else None})))
            # Durable intent spans the non-atomic Android PackageManager / SQLite boundary.
            host.install(manifest, Path(package["path"]) / manifest["runtime"]["entrypoint"], owned=owned)
        # Credentials are rotated on every activation; no old process may retain authority.
        self.supervisor.stop(app_id)
        credential_path = self.supervisor.token_path(app_id)
        old_token = credential_path.read_text(encoding="utf-8") if credential_path.exists() else None
        self.supervisor.credential(app_id, token)
        try:
            with self.store.transaction():
                db.execute("INSERT OR IGNORE INTO releases VALUES(?,?,?,?,?,?,?,?)",
                           (package["digest"], application_id, manifest["app"]["version"], encode(manifest),
                            package["publisher"], package["path"], encode(package["exports"]), time.time()))
                db.execute("INSERT OR REPLACE INTO release_integrity VALUES(?,?)", (package["digest"], encode(package["inventory"])))
                db.execute("INSERT INTO snapshots SELECT app_id,?,user_id,key,value,bytes,source_key FROM objects WHERE app_id=?", (generation, app_id))
                db.execute("INSERT OR REPLACE INTO apps VALUES(?,?,?,?,?,?)",
                           (app_id, encode(manifest), encode(sorted(set(grants))), token_hash(token), user_id, "stopped"))
                self.store.register_installation(app_id, application_id, user_id)
                db.execute("INSERT OR REPLACE INTO deployments VALUES(?,?,?,?)",
                           (app_id, package["digest"], deployment["active"] if deployment else None, generation))
                db.execute("DELETE FROM meta WHERE key=?", (android_key,))
                self.store.event("app.deployed", {"version": manifest["app"]["version"], "digest": package["digest"]}, app_id, user_id)
        except Exception:
            # The credential was already handed to the supervisor. If the database half of
            # the deploy failed, the credential has to go back to what it was, or the
            # installation is left with a token the database does not know about.
            if old_token:
                self.supervisor.credential(app_id, old_token)
            else:
                credential_path.unlink(missing_ok=True)
            raise
        return {"app_id": app_id, "installation_id": app_id, "application_id": application_id, "version": manifest["app"]["version"], "digest": package["digest"],
                "state": "stopped", "token": token, "generation": generation}

    def rollback(self, app, restore_data=False):
        require(app["manifest"]["runtime"]["type"] != "android", "NOT_SUPPORTED",
                "Android user-build downgrade requires OEM RollbackManager integration; APK data is not rolled back by SQLite")
        require(type(restore_data) is bool, "INVALID_ARGUMENT", "restore_data must be boolean")
        require(app["state"] in ("stopped", "suspended"), "INVALID_STATE", "stop app before rollback")
        db = self.store.db
        deployment = db.execute("SELECT * FROM deployments WHERE app_id=?", (app["id"],)).fetchone()
        require(deployment is not None and deployment["previous"], "NOT_FOUND", "no previous release")
        release = db.execute("SELECT * FROM releases WHERE digest=?", (deployment["previous"],)).fetchone()
        trusted = db.execute("SELECT revoked FROM trust_keys WHERE id=?", (release["publisher"],)).fetchone()
        require(trusted is not None and not trusted[0], "UNTRUSTED_PUBLISHER", "previous publisher revoked")
        manifest = json.loads(release["manifest"])
        self.supervisor.support(manifest)
        if not restore_data:
            used = db.execute("SELECT COALESCE(SUM(bytes),0) FROM objects WHERE app_id=?", (app["id"],)).fetchone()[0]
            require(used <= manifest["resources"]["storage_quota_bytes"], "QUOTA_EXCEEDED", "previous quota cannot hold current data")
        grants = sorted(set(app["grants"]) & set(manifest["permissions"]))
        token = secrets.token_urlsafe(32)
        self.supervisor.stop(app["id"])
        old_token = self.supervisor.token_path(app["id"]).read_text(encoding="utf-8")
        self.supervisor.credential(app["id"], token)
        try:
            with self.store.transaction():
                if restore_data:
                    db.execute("DELETE FROM vectors WHERE app_id=?", (app["id"],))
                    db.execute("DELETE FROM index_jobs WHERE app_id=?", (app["id"],))
                    db.execute("DELETE FROM objects WHERE app_id=?", (app["id"],))
                    db.execute("INSERT INTO objects SELECT app_id,user_id,key,value,bytes,source_key FROM snapshots WHERE app_id=? AND generation=?",
                               (app["id"], deployment["generation"]))
                db.execute("UPDATE apps SET manifest=?,grants=?,token_hash=?,state='stopped' WHERE id=?",
                           (release["manifest"], encode(grants), token_hash(token), app["id"]))
                # One-way rollback; no ambiguous repeated snapshot toggle.
                db.execute("UPDATE deployments SET active=previous,previous=NULL WHERE app_id=?", (app["id"],))
                self.store.event("app.rolled_back", {"version": release["version"], "data_restored": restore_data}, app["id"], app["user_id"])
        except Exception:
            self.supervisor.credential(app["id"], old_token)
            raise
        return {"version": release["version"], "token": token, "data_restored": restore_data,
                "restore_scope": "private-json-objects" if restore_data else "none", "state": "stopped"}

    def remove_files(self, paths):
        if self.supervisor.root is None:
            return
        root = (self.supervisor.root / "releases").resolve()
        for path in paths:
            target = Path(path)
            require(target.resolve().is_relative_to(root) and target.resolve() != root,
                    "INVALID_STATE", "release cleanup path outside managed root")
            if target.exists():
                shutil.rmtree(target)
