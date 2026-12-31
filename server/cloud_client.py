"""Thin direct client for reMarkable Cloud Sync v3/v4 protocol.

Protocol reference: `ddvk/rmapi` (no runtime dependency on `rmapi`, no `rmfakecloud`).
- Pairing: `POST /token/json/2/device/new` -> device JWT stored in private `auth.json` (0600)
- Session: `POST /token/json/2/user/new` -> short-lived user JWT, auto-refreshed on expiry/401
- Cheap change check: `GET /sync/v4/root` -> `{hash, generation, schemaVersion}`
- Blobs: `GET/PUT /sync/v3/files/{sha256}` with `rm-filename` and Castagnoli `x-goog-hash: crc32c=...`
- Root commit: `PUT /sync/v3/root` with generation CAS and automatic 412 re-mirror + retry.
"""
from __future__ import annotations

import base64
import concurrent.futures
import copy
import datetime as dt
import hashlib
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from config import Config
from content_schema import (
    encode_json_bytes,
    make_document_content,
    make_document_metadata,
    read_document_tags,
    read_last_opened,
    read_page_tags,
    resolve_pages,
    set_last_opened,
    unix_ms_str,
    update_tags,
)

USER_AGENT = "loam-remarkable/0.1"
SCHEMA_V3 = "3"
SCHEMA_V4 = "4"
DOC_TYPE_V3 = "80000000"
FILE_TYPE = "0"


# -------- Pure-Python Castagnoli CRC32C (RFC 3720 / Google Cloud Storage) --------

def _make_crc32c_table() -> list[int]:
    poly = 0x82F63B78  # reversed Castagnoli polynomial (0x1EDC6F41)
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ poly
            else:
                crc >>= 1
        table.append(crc)
    return table


_CRC32C_TABLE = _make_crc32c_table()


def crc32c_u32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    tbl = _CRC32C_TABLE
    for b in data:
        crc = tbl[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def crc32c_b64(data: bytes) -> str:
    return base64.b64encode(struct.pack(">I", crc32c_u32(data))).decode("ascii")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode JWT payload segment without verifying signature (for `exp` & metadata hints)."""
    if not isinstance(token, str) or token.count(".") < 2:
        return {}
    part = token.split(".")[1]
    pad = "=" * ((4 - len(part) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(part + pad)
        val = json.loads(raw.decode("utf-8"))
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


class CloudError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, kind: str = "cloud") -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind


class NotPairedError(CloudError):
    def __init__(self, message: str = "reMarkable is not paired yet. Pair it in Settings › Plugins › reMarkable.") -> None:
        super().__init__(message, status=401, kind="not_paired")


class AuthExpiredError(CloudError):
    def __init__(self, message: str = "reMarkable authorization was rejected. Re-pair in Settings › Plugins › reMarkable.") -> None:
        super().__init__(message, status=401, kind="auth_expired")


class GenerationConflictError(CloudError):
    def __init__(self) -> None:
        super().__init__("Cloud root generation changed (HTTP 412).", status=412, kind="conflict")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


# -------- HashTree data model --------

@dataclass
class FileEntry:
    hash: str
    entry_type: str
    name: str
    subfiles: int
    size: int

    def line(self) -> str:
        return f"{self.hash}:{FILE_TYPE}:{self.name}:0:{self.size}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "hash": self.hash,
            "type": self.entry_type,
            "name": self.name,
            "subfiles": self.subfiles,
            "size": self.size,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FileEntry":
        return cls(
            hash=str(d["hash"]),
            entry_type=str(d.get("type") or FILE_TYPE),
            name=str(d["name"]),
            subfiles=int(d.get("subfiles") or 0),
            size=int(d.get("size") or 0),
        )


@dataclass
class DocRecord:
    doc_id: str
    hash: str = ""
    size: int = 0
    files: list[FileEntry] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    content: dict[str, Any] = field(default_factory=dict)

    def rehash(self) -> str:
        """Compute canonical v3 doc hash: SHA-256 of concatenated raw 32-byte file hashes sorted by name."""
        self.files.sort(key=lambda f: f.name)
        h = hashlib.sha256()
        total = 0
        for f in self.files:
            h.update(bytes.fromhex(f.hash))
            total += int(f.size)
        self.hash = h.hexdigest()
        self.size = total
        return self.hash

    def serialize_doc_index(self) -> bytes:
        self.files.sort(key=lambda f: f.name)
        lines = [SCHEMA_V3] + [f.line() for f in self.files]
        return ("\n".join(lines) + "\n").encode("utf-8")

    def root_line(self, schema: str = SCHEMA_V4) -> str:
        type_field = DOC_TYPE_V3 if schema == SCHEMA_V3 else FILE_TYPE
        return f"{self.hash}:{type_field}:{self.doc_id}:{len(self.files)}:{self.size}"

    def find_file(self, suffix: str) -> FileEntry | None:
        for f in self.files:
            if f.name.endswith(suffix):
                return f
        return None

    def upsert_file(self, name: str, blob_hash: str, size: int) -> None:
        for f in self.files:
            if f.name == name:
                f.hash = blob_hash
                f.size = size
                return
        self.files.append(FileEntry(hash=blob_hash, entry_type=FILE_TYPE, name=name, subfiles=0, size=size))

    @property
    def visible_name(self) -> str:
        return str(self.metadata.get("visibleName") or self.doc_id)

    @property
    def parent(self) -> str:
        return str(self.metadata.get("parent") or "")

    @property
    def doc_type(self) -> str:
        return str(self.metadata.get("type") or "DocumentType")

    @property
    def is_folder(self) -> bool:
        return self.doc_type == "CollectionType"

    @property
    def is_deleted(self) -> bool:
        return bool(self.metadata.get("deleted")) or self.parent == "trash"

    @property
    def file_type(self) -> str:
        return str(self.content.get("fileType") or "")

    @property
    def tags(self) -> list[str]:
        return read_document_tags(self.content)

    @property
    def page_tags(self) -> dict[str, list[str]]:
        return read_page_tags(self.content)

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "hash": self.hash,
            "size": self.size,
            "files": [f.to_dict() for f in self.files],
            "metadata": self.metadata,
            "content": self.content,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "DocRecord":
        return cls(
            doc_id=str(d["doc_id"]),
            hash=str(d.get("hash") or ""),
            size=int(d.get("size") or 0),
            files=[FileEntry.from_dict(x) for x in d.get("files") or []],
            metadata=dict(d.get("metadata") or {}),
            content=dict(d.get("content") or {}),
        )


@dataclass
class HashTree:
    hash: str = ""
    generation: int = 0
    schema_version: str = SCHEMA_V4
    docs: dict[str, DocRecord] = field(default_factory=dict)

    def serialize_root_index(self) -> bytes:
        """Always emit canonical schema v4 root index sorted by doc_id (ddvk/rmapi#75/#76)."""
        ordered = [self.docs[k] for k in sorted(self.docs)]
        total_size = sum(int(d.size) for d in ordered)
        lines = [SCHEMA_V4, f"0:.:{len(ordered)}:{total_size}"]
        for d in ordered:
            lines.append(d.root_line(SCHEMA_V4))
        return ("\n".join(lines) + "\n").encode("utf-8")

    def rehash(self) -> str:
        body = self.serialize_root_index()
        self.hash = sha256_hex(body)
        return self.hash

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "hash": self.hash,
            "generation": self.generation,
            "schema_version": self.schema_version,
            "docs": {k: v.to_dict() for k, v in self.docs.items()},
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "HashTree":
        docs = {k: DocRecord.from_dict(v) for k, v in (d.get("docs") or {}).items()}
        return cls(
            hash=str(d.get("hash") or ""),
            generation=int(d.get("generation") or 0),
            schema_version=str(d.get("schema_version") or SCHEMA_V4),
            docs=docs,
        )


def parse_index_text(text: str) -> tuple[list[FileEntry], str]:
    """Parse reMarkable sync v3 or v4 docSchema index text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise CloudError("Empty docSchema index.")
    schema = lines[0]
    start = 1
    if schema == SCHEMA_V4:
        if len(lines) < 2:
            raise CloudError("Malformed v4 index: missing summary line.")
        # Line 1 is "0:.:<count>:<total_size>"
        parts = lines[1].split(":")
        if len(parts) < 4:
            raise CloudError(f"Malformed v4 summary line: {lines[1]!r}")
        start = 2
    elif schema != SCHEMA_V3:
        raise CloudError(f"Unsupported reMarkable index schema version: {schema!r}")

    entries: list[FileEntry] = []
    for ln in lines[start:]:
        parts = ln.split(":")
        if len(parts) != 5:
            raise CloudError(f"Malformed index entry: {ln!r}")
        entries.append(
            FileEntry(
                hash=parts[0],
                entry_type=parts[1],
                name=parts[2],
                subfiles=int(parts[3]),
                size=int(parts[4]),
            )
        )
    return entries, schema


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RemarkableCloudClient:
    """Thin reMarkable Cloud client with private token storage and SHA-256 blob cache."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.config.ensure_dirs()
        self._lock = threading.RLock()
        self._auth_lock = threading.RLock()
        self._tree: HashTree = self._load_cached_tree()

    # -------- Secret scrubbing --------

    def _secrets(self) -> list[str]:
        auth = self.config.load_auth()
        out = []
        for k in ("device_token", "user_token"):
            v = auth.get(k)
            if isinstance(v, str) and len(v) >= 8:
                out.append(v)
        return out

    def redact(self, text: str) -> str:
        out = str(text or "")
        for sec in self._secrets():
            out = out.replace(sec, "[REDACTED]")
        return out

    # -------- Pairing & Token management --------

    def is_paired(self) -> bool:
        auth = self.config.load_auth()
        return bool(auth.get("device_token"))

    def auth_summary(self) -> dict[str, Any]:
        """Safe non-secret status of pairing (never includes any part of a token)."""
        auth = self.config.load_auth()
        paired = bool(auth.get("device_token"))
        return {
            "paired": paired,
            "paired_at": auth.get("paired_at") if paired else None,
            "device_id": auth.get("device_id") if paired else None,
            "device_desc": auth.get("device_desc") if paired else None,
            "detected_model": auth.get("detected_model"),
            "has_user_token": bool(auth.get("user_token")) if paired else False,
        }

    def record_detected_model(self, model: str) -> None:
        if model not in ("paper_pro", "move", "rm2"):
            return
        with self._auth_lock:
            auth = self.config.load_auth()
            if auth and auth.get("detected_model") != model:
                auth["detected_model"] = model
                self.config.save_auth(auth)

    def register_device(self, code: str) -> dict[str, Any]:
        clean = "".join((code or "").split())
        if len(clean) < 6 or len(clean) > 32:
            raise CloudError("Enter the 8-character one-time code from my.remarkable.com/device/desktop/connect.", status=400, kind="bad_code")

        device_id = str(uuid.uuid4())
        payload = json.dumps({
            "code": clean,
            "deviceDesc": "desktop-linux",
            "deviceID": device_id,
        }).encode("utf-8")

        raw = self._http_raw(
            "POST",
            f"{self.config.auth_url}/token/json/2/device/new",
            body=payload,
            headers={
                "Authorization": "Bearer",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=20,
        )
        device_token = raw.decode("utf-8", errors="replace").strip()
        if not device_token:
            raise CloudError("reMarkable returned an empty device token.", status=502)

        claims = decode_jwt_payload(device_token)
        detected = self._infer_model_from_claims(claims)
        auth_data: dict[str, Any] = {
            "device_token": device_token,
            "user_token": "",
            "user_token_exp": 0,
            "device_id": device_id,
            "device_desc": "desktop-linux",
            "paired_at": _utc_now(),
            "detected_model": detected,
        }
        with self._lock:
            self.config.save_auth(auth_data)
            # Immediately exchange for a short-lived user token to verify the pairing end-to-end
            self.refresh_user_token()
            # Reset cached tree for fresh account
            self._tree = HashTree()
            self._save_cached_tree()
        return self.auth_summary()

    def unpair(self) -> None:
        with self._lock:
            self.config.clear_auth()
            self._tree = HashTree()
            self.config.tree_cache_path.unlink(missing_ok=True)

    @staticmethod
    def _infer_model_from_claims(claims: dict[str, Any]) -> str | None:
        blob = json.dumps(claims).lower()
        if "chiappa" in blob or "paper pro move" in blob or "paper-pro-move" in blob or "rmppm" in blob:
            return "move"
        if "ferrari" in blob or "paper pro" in blob or "paper-pro" in blob or "rmpp" in blob:
            return "paper_pro"
        if "remarkable2" in blob or "rm2" in blob:
            return "rm2"
        return None

    def refresh_user_token(self) -> str:
        with self._auth_lock:
            auth = self.config.load_auth()
            device_token = auth.get("device_token") or ""
            if not device_token:
                raise NotPairedError()
            raw = self._http_raw(
                "POST",
                f"{self.config.auth_url}/token/json/2/user/new",
                body=b"",
                headers={
                    "Authorization": f"Bearer {device_token}",
                    "User-Agent": USER_AGENT,
                },
                timeout=20,
            )
            user_token = raw.decode("utf-8", errors="replace").strip()
            if not user_token:
                raise CloudError("reMarkable returned an empty user token.", status=502)
            claims = decode_jwt_payload(user_token)
            exp = int(claims.get("exp") or 0)
            detected = auth.get("detected_model") or self._infer_model_from_claims(claims)
            auth["user_token"] = user_token
            auth["user_token_exp"] = exp
            if detected:
                auth["detected_model"] = detected
            self.config.save_auth(auth)
            return user_token

    def _get_user_token(self, *, force_refresh: bool = False) -> str:
        with self._auth_lock:
            auth = self.config.load_auth()
            if not auth.get("device_token"):
                raise NotPairedError()
            token = str(auth.get("user_token") or "")
            exp = int(auth.get("user_token_exp") or 0)
            now = int(time.time())
            if force_refresh or not token or (exp > 0 and now >= exp - 300):
                return self.refresh_user_token()
            return token

    # -------- Low-level HTTP --------

    def _http_raw(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 45,
    ) -> bytes:
        hdrs = dict(headers or {})
        hdrs.setdefault("User-Agent", USER_AGENT)
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with _OPENER.open(req, timeout=timeout) as res:
                return res.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            detail = self.redact(detail)
            if exc.code == 401:
                raise AuthExpiredError(f"reMarkable cloud returned HTTP 401 Unauthorized. {detail}".strip()) from None
            if exc.code == 412:
                raise GenerationConflictError() from None
            raise CloudError(
                f"reMarkable cloud {method} failed (HTTP {exc.code}): {detail or exc.reason}",
                status=exc.code,
            ) from None
        except urllib.error.URLError as exc:
            raise CloudError(f"Could not reach reMarkable cloud: {self.redact(str(exc.reason))}", kind="network") from None
        except TimeoutError:
            raise CloudError("Timed out talking to reMarkable cloud.", kind="network") from None

    def _authed_request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 60,
    ) -> bytes:
        token = self._get_user_token()
        hdrs = dict(headers or {})
        hdrs["Authorization"] = f"Bearer {token}"
        try:
            return self._http_raw(method, url, body=body, headers=hdrs, timeout=timeout)
        except AuthExpiredError:
            # Refresh once with device_token and retry
            token = self._get_user_token(force_refresh=True)
            hdrs["Authorization"] = f"Bearer {token}"
            return self._http_raw(method, url, body=body, headers=hdrs, timeout=timeout)

    # -------- Sync v3/v4 primitives --------

    def get_root(self) -> tuple[str, int, int]:
        """Cheap single-request check of the current root hash and generation."""
        raw = self._authed_request("GET", f"{self.config.sync_url}/sync/v4/root", timeout=20)
        data = json.loads(raw.decode("utf-8"))
        return (
            str(data.get("hash") or ""),
            int(data.get("generation") or 0),
            int(data.get("schemaVersion") or 4),
        )

    def put_root(self, root_hash: str, generation: int, *, broadcast: bool = True) -> int:
        payload = json.dumps({
            "broadcast": bool(broadcast),
            "hash": root_hash,
            "generation": int(generation),
        }).encode("utf-8")
        headers = {
            "rm-filename": "roothash",
            "content-type": "application/json",
            "x-goog-hash": f"crc32c={crc32c_b64(payload)}",
        }
        raw = self._authed_request(
            "PUT",
            f"{self.config.sync_url}/sync/v3/root",
            body=payload,
            headers=headers,
            timeout=30,
        )
        data = json.loads(raw.decode("utf-8"))
        if data.get("hash") and data["hash"] != root_hash:
            raise CloudError("Root hash mismatch after commit.")
        return int(data.get("generation") or (generation + 1))

    def download_blob(self, blob_hash: str, filename: str, *, use_cache: bool = True) -> bytes:
        cache_path = self.config.blobs_dir / blob_hash
        if use_cache and cache_path.is_file():
            try:
                return cache_path.read_bytes()
            except OSError:
                pass
        data = self._authed_request(
            "GET",
            f"{self.config.sync_url}/sync/v3/files/{blob_hash}",
            headers={"rm-filename": filename},
            timeout=120,
        )
        if use_cache and len(blob_hash) == 64:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_path.with_suffix(".tmp")
                tmp.write_bytes(data)
                os.replace(tmp, cache_path)
            except OSError:
                pass
        return data

    def upload_blob(self, blob_hash: str, filename: str, data: bytes) -> None:
        ctype = "text/plain; charset=UTF-8" if filename == "root.docSchema" else "application/octet-stream"
        headers = {
            "rm-filename": filename,
            "content-type": ctype,
            "x-goog-hash": f"crc32c={crc32c_b64(data)}",
        }
        self._authed_request(
            "PUT",
            f"{self.config.sync_url}/sync/v3/files/{blob_hash}",
            body=data,
            headers=headers,
            timeout=120,
        )
        # Cache content-addressed blob locally too
        if len(blob_hash) == 64:
            try:
                cache_path = self.config.blobs_dir / blob_hash
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                if not cache_path.is_file():
                    tmp = cache_path.with_suffix(".tmp")
                    tmp.write_bytes(data)
                    os.replace(tmp, cache_path)
            except OSError:
                pass

    # -------- Local tree cache & incremental mirror --------

    def _load_cached_tree(self) -> HashTree:
        if not self.config.tree_cache_path.is_file():
            return HashTree()
        try:
            data = json.loads(self.config.tree_cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return HashTree.from_dict(data)
        except (OSError, ValueError, KeyError):
            pass
        return HashTree()

    def _save_cached_tree(self) -> None:
        self.config.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.config.tree_cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._tree.to_dict(), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.config.tree_cache_path)

    @property
    def cached_tree(self) -> HashTree:
        return self._tree

    def _mirror_one_doc(self, entry: FileEntry, prev: DocRecord | None) -> DocRecord:
        idx_bytes = self.download_blob(entry.hash, f"{entry.name}.docSchema")
        sub_entries, _ = parse_index_text(idx_bytes.decode("utf-8"))
        prev_by_name = {f.name: f for f in (prev.files if prev else [])}
        metadata = copy.deepcopy(prev.metadata) if prev else {}
        content = copy.deepcopy(prev.content) if prev else {}

        for sub in sub_entries:
            old = prev_by_name.get(sub.name)
            changed = old is None or old.hash != sub.hash
            if sub.name.endswith(".metadata") and (changed or not metadata):
                raw = self.download_blob(sub.hash, sub.name)
                try:
                    metadata = json.loads(raw.decode("utf-8"))
                except ValueError:
                    pass
            elif sub.name.endswith(".content") and (changed or not content):
                raw = self.download_blob(sub.hash, sub.name)
                try:
                    content = json.loads(raw.decode("utf-8"))
                except ValueError:
                    pass

        sub_entries.sort(key=lambda f: f.name)
        return DocRecord(
            doc_id=entry.name,
            hash=entry.hash,
            size=entry.size,
            files=sub_entries,
            metadata=metadata,
            content=content,
        )

    def mirror(self, *, force: bool = False) -> tuple[HashTree, bool, list[str]]:
        """Incrementally sync the cloud hash tree.

        Returns `(tree, changed, changed_doc_ids)`. When the root hash matches our
        local cache, performs ONLY a single `GET /sync/v4/root` call.
        """
        with self._lock:
            root_hash, generation, _schema = self.get_root()
            if not root_hash and generation == 0:
                changed = bool(self._tree.docs or self._tree.hash)
                self._tree = HashTree(hash="", generation=0, schema_version=SCHEMA_V4, docs={})
                self._save_cached_tree()
                return self._tree, changed, []

            if not force and root_hash == self._tree.hash and self._tree.docs:
                self._tree.generation = generation
                return self._tree, False, []

            root_bytes = self.download_blob(root_hash, "root.docSchema")
            root_entries, schema = parse_index_text(root_bytes.decode("utf-8"))

            new_docs: dict[str, DocRecord] = {}
            to_fetch: list[tuple[FileEntry, DocRecord | None]] = []
            changed_ids: list[str] = []

            for e in root_entries:
                prev = self._tree.docs.get(e.name)
                if prev is not None and prev.hash == e.hash and not force:
                    new_docs[e.name] = prev
                else:
                    to_fetch.append((e, prev))
                    changed_ids.append(e.name)

            # Detect removed docs
            new_id_set = {e.name for e in root_entries}
            for old_id in self._tree.docs:
                if old_id not in new_id_set:
                    changed_ids.append(old_id)

            if to_fetch:
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                    futs = {pool.submit(self._mirror_one_doc, e, prev): e.name for e, prev in to_fetch}
                    for fut in concurrent.futures.as_completed(futs):
                        rec = fut.result()
                        new_docs[rec.doc_id] = rec

            self._tree = HashTree(
                hash=root_hash,
                generation=generation,
                schema_version=schema,
                docs=new_docs,
            )
            self._save_cached_tree()
            return self._tree, True, changed_ids

    # -------- CAS root mutation helper --------

    def _mutate_tree(self, mutator: Callable[[HashTree], Any], *, broadcast: bool = True) -> Any:
        """Apply `mutator(tree)` with up to 5 CAS generation retries on HTTP 412."""
        with self._lock:
            self.mirror()
            for attempt in range(5):
                result = mutator(self._tree)
                root_bytes = self._tree.serialize_root_index()
                root_hash = sha256_hex(root_bytes)
                self._tree.hash = root_hash
                self.upload_blob(root_hash, "root.docSchema", root_bytes)
                try:
                    new_gen = self.put_root(root_hash, self._tree.generation, broadcast=broadcast)
                    self._tree.generation = new_gen
                    self._save_cached_tree()
                    return result
                except GenerationConflictError:
                    if attempt >= 4:
                        raise
                    self.mirror(force=True)
        raise CloudError("Failed to commit root after retries.")

    # -------- Path resolution & tree listing --------

    def doc_path(self, doc_id: str) -> str:
        parts: list[str] = []
        seen: set[str] = set()
        cur_id = doc_id
        while cur_id and cur_id not in seen and cur_id != "trash":
            seen.add(cur_id)
            doc = self._tree.docs.get(cur_id)
            if not doc:
                break
            parts.append(doc.visible_name)
            cur_id = doc.parent
        parts.reverse()
        return "/" + "/".join(parts)

    def ancestor_ids(self, doc_id: str) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        doc = self._tree.docs.get(doc_id)
        cur = doc.parent if doc else ""
        while cur and cur not in seen and cur != "trash":
            seen.add(cur)
            out.append(cur)
            pdoc = self._tree.docs.get(cur)
            cur = pdoc.parent if pdoc else ""
        return out

    def resolve_doc(self, ref: str, *, include_trash: bool = False) -> DocRecord | None:
        """Resolve a document or folder by UUID, full path (`/Loam/Book`), or unique name."""
        needle = (ref or "").strip()
        if not needle:
            return None
        if needle in self._tree.docs:
            d = self._tree.docs[needle]
            if include_trash or not d.is_deleted:
                return d

        norm_path = "/" + needle.strip("/")
        norm_lower = norm_path.lower()
        name_lower = needle.strip("/").lower()

        exact_path: list[DocRecord] = []
        exact_name: list[DocRecord] = []
        sub_matches: list[DocRecord] = []
        for d in self._tree.docs.values():
            if not include_trash and d.is_deleted:
                continue
            p = self.doc_path(d.doc_id).lower()
            if p == norm_lower:
                exact_path.append(d)
            elif d.visible_name.lower() == name_lower:
                exact_name.append(d)
            elif name_lower in d.visible_name.lower() or name_lower in p:
                sub_matches.append(d)

        if len(exact_path) == 1:
            return exact_path[0]
        if len(exact_name) == 1:
            return exact_name[0]
        if len(sub_matches) == 1:
            return sub_matches[0]
        return exact_path[0] if exact_path else (exact_name[0] if exact_name else None)

    def summarize_doc(self, d: DocRecord) -> dict[str, Any]:
        pages = resolve_pages(d.content) if not d.is_folder else []
        place = read_last_opened(d.content, d.metadata) if not d.is_folder else None
        return {
            "id": d.doc_id,
            "name": d.visible_name,
            "path": self.doc_path(d.doc_id),
            "parent": d.parent,
            "type": "folder" if d.is_folder else "document",
            "file_type": "" if d.is_folder else (d.file_type or "notebook"),
            "deleted": d.is_deleted,
            "pinned": bool(d.metadata.get("pinned")),
            "tags": d.tags,
            "page_tags_count": sum(len(v) for v in d.page_tags.values()),
            "page_count": len(pages) if pages else int(d.content.get("pageCount") or 0),
            "current_page": place.get("display_page") if place else None,
            "last_modified_ms": str(d.metadata.get("lastModified") or ""),
            "last_opened_ms": str(d.metadata.get("lastOpened") or ""),
            "hash": d.hash,
            "size": d.size,
        }

    def list_items(
        self,
        *,
        folder: str | None = None,
        recursive: bool = False,
        include_trash: bool = False,
        refresh: bool = True,
    ) -> list[dict[str, Any]]:
        if refresh:
            self.mirror()
        parent_id = ""
        if folder and folder.strip() not in ("", "/"):
            fdoc = self.resolve_doc(folder, include_trash=include_trash)
            if not fdoc or not fdoc.is_folder:
                raise CloudError(f"Folder not found on reMarkable: {folder!r}", status=404)
            parent_id = fdoc.doc_id

        out: list[dict[str, Any]] = []
        for d in self._tree.docs.values():
            if not include_trash and d.is_deleted:
                continue
            if recursive:
                if parent_id and parent_id not in self.ancestor_ids(d.doc_id):
                    continue
            else:
                if d.parent != parent_id:
                    continue
            out.append(self.summarize_doc(d))
        out.sort(key=lambda x: (0 if x["type"] == "folder" else 1, x["path"].lower()))
        return out

    def search(self, query: str, *, include_trash: bool = False, refresh: bool = True) -> list[dict[str, Any]]:
        if refresh:
            self.mirror()
        q = (query or "").strip().lower()
        if not q:
            return []
        hits: list[dict[str, Any]] = []
        for d in self._tree.docs.values():
            if not include_trash and d.is_deleted:
                continue
            s = self.summarize_doc(d)
            hay = " ".join([s["name"], s["path"], " ".join(s["tags"]), s["file_type"]]).lower()
            if q in hay:
                hits.append(s)
        hits.sort(key=lambda x: (0 if x["type"] == "folder" else 1, x["path"].lower()))
        return hits

    # -------- High-level write operations --------

    def create_folder(self, name: str, parent_id: str = "") -> DocRecord:
        clean = name.strip().strip("/")
        if not clean:
            raise CloudError("Folder name cannot be empty.", status=400)

        def _mut(tree: HashTree) -> DocRecord:
            # Return existing folder if already present under parent
            for existing in tree.docs.values():
                if not existing.is_deleted and existing.is_folder and existing.parent == parent_id and existing.visible_name == clean:
                    return existing
            doc_id = str(uuid.uuid4())
            meta = make_document_metadata(clean, parent=parent_id, doc_type="CollectionType")
            content: dict[str, Any] = {}
            meta_bytes = encode_json_bytes(meta)
            content_bytes = b"{}\n"
            meta_hash = sha256_hex(meta_bytes)
            content_hash = sha256_hex(content_bytes)
            self.upload_blob(meta_hash, f"{doc_id}.metadata", meta_bytes)
            self.upload_blob(content_hash, f"{doc_id}.content", content_bytes)

            rec = DocRecord(
                doc_id=doc_id,
                files=[
                    FileEntry(content_hash, FILE_TYPE, f"{doc_id}.content", 0, len(content_bytes)),
                    FileEntry(meta_hash, FILE_TYPE, f"{doc_id}.metadata", 0, len(meta_bytes)),
                ],
                metadata=meta,
                content=content,
            )
            rec.rehash()
            idx_bytes = rec.serialize_doc_index()
            self.upload_blob(rec.hash, f"{doc_id}.docSchema", idx_bytes)
            tree.docs[doc_id] = rec
            return rec

        return self._mutate_tree(_mut)

    def ensure_folder_path(self, path: str) -> DocRecord:
        parts = [p.strip() for p in path.strip("/").split("/") if p.strip()]
        if not parts:
            raise CloudError("Folder path cannot be empty.", status=400)
        parent = ""
        last: DocRecord | None = None
        for part in parts:
            last = self.create_folder(part, parent_id=parent)
            parent = last.doc_id
        assert last is not None
        return last

    def upload_document(
        self,
        data: bytes,
        *,
        name: str,
        file_type: str = "pdf",
        parent_id: str = "",
        page_count: int = 0,
        tags: list[str] | None = None,
    ) -> DocRecord:
        ext = file_type.lower().lstrip(".")
        if ext not in ("pdf", "epub"):
            raise CloudError(f"Unsupported upload format: {file_type!r} (expected pdf or epub).", status=400)
        clean_name = name.strip()
        if not clean_name:
            raise CloudError("Document name cannot be empty.", status=400)

        auth = self.config.load_auth()
        device_uuid = str(auth.get("device_id") or uuid.uuid4())
        doc_id = str(uuid.uuid4())

        meta = make_document_metadata(clean_name, parent=parent_id, doc_type="DocumentType")
        content = make_document_content(ext, page_count=page_count, device_uuid=device_uuid, tags=tags)
        pagedata = b"\n" * max(0, page_count)

        blobs: list[tuple[str, bytes]] = [
            (f"{doc_id}.{ext}", data),
            (f"{doc_id}.metadata", encode_json_bytes(meta)),
            (f"{doc_id}.content", encode_json_bytes(content)),
            (f"{doc_id}.pagedata", pagedata),
        ]
        entries: list[FileEntry] = []
        for fname, raw in blobs:
            h = sha256_hex(raw)
            self.upload_blob(h, fname, raw)
            entries.append(FileEntry(h, FILE_TYPE, fname, 0, len(raw)))

        rec = DocRecord(doc_id=doc_id, files=entries, metadata=meta, content=content)
        rec.rehash()
        self.upload_blob(rec.hash, f"{doc_id}.docSchema", rec.serialize_doc_index())

        def _mut(tree: HashTree) -> DocRecord:
            tree.docs[doc_id] = rec
            return rec

        return self._mutate_tree(_mut)

    def move_or_rename(
        self,
        doc_id: str,
        *,
        new_parent_id: str | None = None,
        new_name: str | None = None,
    ) -> DocRecord:
        def _mut(tree: HashTree) -> DocRecord:
            rec = tree.docs.get(doc_id)
            if not rec:
                raise CloudError(f"Document not found: {doc_id}", status=404)
            meta = copy.deepcopy(rec.metadata)
            if new_parent_id is not None:
                meta["parent"] = new_parent_id
                if new_parent_id == "trash":
                    meta["deleted"] = False
                elif meta.get("deleted"):
                    meta["deleted"] = False
            if new_name is not None and new_name.strip():
                meta["visibleName"] = new_name.strip()
            meta["lastModified"] = unix_ms_str()
            meta["version"] = int(meta.get("version") or 0) + 1
            meta["metadatamodified"] = True

            meta_bytes = encode_json_bytes(meta)
            meta_hash = sha256_hex(meta_bytes)
            self.upload_blob(meta_hash, f"{doc_id}.metadata", meta_bytes)
            rec.metadata = meta
            rec.upsert_file(f"{doc_id}.metadata", meta_hash, len(meta_bytes))
            rec.rehash()
            self.upload_blob(rec.hash, f"{doc_id}.docSchema", rec.serialize_doc_index())
            return rec

        return self._mutate_tree(_mut)

    def update_doc_tags(
        self,
        doc_id: str,
        *,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        page_id: str | None = None,
        add_page_tags: list[str] | None = None,
        remove_page_tags: list[str] | None = None,
        pinned: bool | None = None,
    ) -> DocRecord:
        def _mut(tree: HashTree) -> DocRecord:
            rec = tree.docs.get(doc_id)
            if not rec:
                raise CloudError(f"Document not found: {doc_id}", status=404)
            if any(x is not None for x in (add_tags, remove_tags, add_page_tags, remove_page_tags)):
                new_content = update_tags(
                    rec.content,
                    add_tags=add_tags,
                    remove_tags=remove_tags,
                    page_id=page_id,
                    add_page_tags=add_page_tags,
                    remove_page_tags=remove_page_tags,
                )
                content_bytes = encode_json_bytes(new_content)
                content_hash = sha256_hex(content_bytes)
                self.upload_blob(content_hash, f"{doc_id}.content", content_bytes)
                rec.content = new_content
                rec.upsert_file(f"{doc_id}.content", content_hash, len(content_bytes))

            meta = copy.deepcopy(rec.metadata)
            if pinned is not None:
                meta["pinned"] = bool(pinned)
            meta["lastModified"] = unix_ms_str()
            meta["version"] = int(meta.get("version") or 0) + 1
            meta["metadatamodified"] = True
            meta_bytes = encode_json_bytes(meta)
            meta_hash = sha256_hex(meta_bytes)
            self.upload_blob(meta_hash, f"{doc_id}.metadata", meta_bytes)
            rec.metadata = meta
            rec.upsert_file(f"{doc_id}.metadata", meta_hash, len(meta_bytes))

            rec.rehash()
            self.upload_blob(rec.hash, f"{doc_id}.docSchema", rec.serialize_doc_index())
            return rec

        return self._mutate_tree(_mut)

    def set_reading_place(
        self,
        doc_id: str,
        *,
        pdf_page: int | None = None,
        display_page: int | None = None,
        page_id: str | None = None,
    ) -> dict[str, Any]:
        """Write `cPages.lastOpened` (strictly newer CRDT timestamp) + `.metadata` lastOpened."""
        def _mut(tree: HashTree) -> dict[str, Any]:
            rec = tree.docs.get(doc_id)
            if not rec:
                raise CloudError(f"Document not found: {doc_id}", status=404)
            new_content, new_meta, info = set_last_opened(
                rec.content,
                rec.metadata,
                pdf_page=pdf_page,
                display_page=display_page,
                page_id=page_id,
            )
            content_bytes = encode_json_bytes(new_content)
            content_hash = sha256_hex(content_bytes)
            self.upload_blob(content_hash, f"{doc_id}.content", content_bytes)
            rec.content = new_content
            rec.upsert_file(f"{doc_id}.content", content_hash, len(content_bytes))

            meta_bytes = encode_json_bytes(new_meta)
            meta_hash = sha256_hex(meta_bytes)
            self.upload_blob(meta_hash, f"{doc_id}.metadata", meta_bytes)
            rec.metadata = new_meta
            rec.upsert_file(f"{doc_id}.metadata", meta_hash, len(meta_bytes))

            rec.rehash()
            self.upload_blob(rec.hash, f"{doc_id}.docSchema", rec.serialize_doc_index())
            return {
                "doc_id": doc_id,
                "doc_hash": rec.hash,
                **info,
            }

        return self._mutate_tree(_mut)

    def delete_item(self, doc_id: str, *, permanent: bool = False) -> dict[str, Any]:
        """Delete a document or folder: moves to Trash by default, or removes from root index when `permanent=True`."""
        if not permanent:
            rec = self.move_or_rename(doc_id, new_parent_id="trash")
            return {"ok": True, "doc_id": doc_id, "name": rec.visible_name, "action": "trashed"}

        def _mut(tree: HashTree) -> dict[str, Any]:
            rec = tree.docs.get(doc_id)
            if not rec:
                raise CloudError(f"Document not found: {doc_id}", status=404)
            name = rec.visible_name
            del tree.docs[doc_id]
            return {"ok": True, "doc_id": doc_id, "name": name, "action": "deleted_permanently"}

        return self._mutate_tree(_mut)
