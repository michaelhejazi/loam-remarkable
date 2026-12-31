"""reMarkable plugin configuration, private auth storage, vault folder validation, settings, and device geometry."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

PLUGIN_ID = "remarkable"

CONNECT_URL = "https://my.remarkable.com/device/desktop/connect"
DEFAULT_AUTH_URL = "https://webapp-prod.cloud.remarkable.engineering"
DEFAULT_SYNC_URL = "https://internal.cloud.remarkable.com"

DEFAULT_DOCUMENTS_FOLDER = "reMarkable/Documents"
DEFAULT_NOTEBOOKS_FOLDER = "reMarkable/Notebooks"
DEFAULT_ATTACHMENTS_FOLDER = "Attachments/remarkable"

_RESERVED_TOP_DIRS = frozenset({".git", "Conversations", "15_CONVERSATIONS"})
_RESERVED_PREFIXES = ("System/Loam", "99_SYSTEM/Loam")
_SCAN_SKIP_TOP = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    "Conversations",
    "15_CONVERSATIONS",
    "System",
    "99_SYSTEM",
})

DEFAULTS: dict[str, str] = {
    "devices": "",
    "text_size_paper_pro": "standard",
    "text_size_move": "standard",
    "text_size_rm2": "standard",
    "device_model": "auto",
    "sync_enabled": "on",
    "sync_interval": "3m",
    "sync_sent_docs": "on",
    "sync_loam_tag": "on",
    "auto_move_finished": "on",
    "write_place": "on",
    "place_mode": "auto",
    "transcribe_handwriting": "on",
    "documents_folder": DEFAULT_DOCUMENTS_FOLDER,
    "notebooks_folder": DEFAULT_NOTEBOOKS_FOLDER,
    "attachments_folder": DEFAULT_ATTACHMENTS_FOLDER,
    "sync_folders": "",
    "sync_items": "",
}

_LEGACY_KEY_ALIASES: dict[str, str] = {
    "sync_loam_books": "sync_sent_docs",
}

_SWITCH_KEYS = frozenset({
    "sync_enabled",
    "sync_sent_docs",
    "sync_loam_tag",
    "auto_move_finished",
    "write_place",
    "transcribe_handwriting",
})

_FOLDER_KEYS = frozenset({
    "documents_folder",
    "notebooks_folder",
    "attachments_folder",
})

INTERVAL_SECONDS: dict[str, int] = {
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
}

VALID_MODELS = ("auto", "paper_pro", "move", "rm2")
DEVICE_ORDER = ("paper_pro", "move", "rm2")
VALID_TEXT_SIZES = ("small", "standard", "large")
VALID_PLACE_MODES = ("auto", "write", "fallback")


def clean_device_list(raw: str) -> list[str]:
    """Known tablet ids from a comma-separated setting, in a fixed order."""
    asked = {x.strip() for x in str(raw or "").split(",")}
    return [m for m in DEVICE_ORDER if m in asked]


def normalize_vault_folder(raw: str, vault_root: Path) -> tuple[str, Path]:
    """Validate and normalize a vault-relative folder path inside `vault_root`.

    Returns `(normalized_posix_rel, absolute_path)` or raises `ValueError` with
    a plain owner-facing message.
    """
    if not isinstance(raw, str):
        raise ValueError("Enter a folder path inside your vault (for example, reMarkable/Documents).")
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        raise ValueError("Enter a folder path inside your vault (for example, reMarkable/Documents).")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Folder path contains unsupported control characters.")
    if cleaned.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", cleaned):
        raise ValueError("Choose a folder inside your vault (for example, reMarkable/Documents).")
    parts = [seg.strip() for seg in cleaned.split("/") if seg != ""]
    if not parts:
        raise ValueError("Choose a subfolder inside your vault (for example, reMarkable/Documents).")
    for seg in parts:
        if seg in (".", ".."):
            raise ValueError("Folder path cannot contain '.' or '..'.")
        if seg == ".git":
            raise ValueError("That system folder cannot be used.")
    norm = "/".join(parts)
    if len(norm) > 240:
        raise ValueError("Folder path is too long (maximum 240 characters).")
    if parts[0] in _RESERVED_TOP_DIRS or any(
        norm.lower() == p.lower() or norm.lower().startswith(p.lower() + "/")
        for p in _RESERVED_PREFIXES
    ):
        raise ValueError("That system folder cannot be used.")

    root_resolved = vault_root.resolve()
    target = vault_root / Path(*parts)
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise ValueError(f"Could not inspect that folder: {exc}") from None
    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        raise ValueError("Choose a subfolder inside your vault.")
    return norm, target


def resolve_vault_or_local_file(raw: str, vault_root: Path) -> Path:
    """Resolve a vault-relative file path (strictly inside `vault_root`) or an existing absolute path."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Provide a file path.")
    cleaned = raw.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("File path contains unsupported control characters.")
    p = Path(cleaned).expanduser()
    if p.is_absolute():
        return p.resolve()
    norm_str = cleaned.replace("\\", "/").lstrip("/")
    parts = [seg for seg in norm_str.split("/") if seg != ""]
    if not parts or any(seg in (".", "..") for seg in parts):
        raise ValueError("Relative file paths cannot contain '.' or '..'.")
    root_resolved = vault_root.resolve()
    resolved = (vault_root / Path(*parts)).resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError("Relative file path must stay inside your vault.")
    return resolved


def resolve_vault_output_path(raw: str, vault_root: Path) -> Path:
    """Validate an output path: relative paths stay inside `vault_root` outside reserved dirs."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Provide an output path.")
    cleaned = raw.strip().replace("\\", "/")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Output path contains unsupported control characters.")
    if cleaned.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", cleaned):
        raise ValueError("Output path must be vault-relative (for example, reMarkable/Exports/note.pdf).")
    parts = [seg.strip() for seg in cleaned.split("/") if seg != ""]
    if not parts or any(seg in (".", "..", ".git") for seg in parts):
        raise ValueError("Output path cannot contain '.', '..', or '.git'.")
    norm = "/".join(parts)
    if parts[0] in _RESERVED_TOP_DIRS or any(
        norm.lower() == p.lower() or norm.lower().startswith(p.lower() + "/")
        for p in _RESERVED_PREFIXES
    ):
        raise ValueError("Cannot write into a reserved system folder.")
    root_resolved = vault_root.resolve()
    target = (vault_root / Path(*parts)).resolve()
    if target == root_resolved or not target.is_relative_to(root_resolved):
        raise ValueError("Output path must stay inside your vault.")
    return target


def list_vault_folders(vault_root: Path, *, max_depth: int = 3, max_folders: int = 300) -> list[dict[str, Any]]:
    """Return existing non-system subfolders inside `vault_root` for folder pickers."""
    if not vault_root.is_dir():
        return []
    root_resolved = vault_root.resolve()
    results: list[dict[str, Any]] = []

    def walk(cur: Path, rel_parts: list[str], depth: int) -> None:
        if depth > max_depth or len(results) >= max_folders:
            return
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name.lower())
        except OSError:
            return
        for entry in entries:
            if len(results) >= max_folders:
                break
            name = entry.name
            if not name or name.startswith("."):
                continue
            if depth == 1 and name in _SCAN_SKIP_TOP:
                continue
            if name in ("node_modules", "__pycache__"):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                target = Path(entry.path).resolve()
                if not target.is_relative_to(root_resolved):
                    continue
            except OSError:
                continue
            sub_parts = [*rel_parts, name]
            rel = "/".join(sub_parts)
            results.append({"path": rel, "exists": True})
            walk(Path(entry.path), sub_parts, depth + 1)

    walk(vault_root, [], 1)
    return results


@dataclass(frozen=True)
class DeviceSpec:
    id: str
    name: str
    short_name: str
    screen_inches: str
    px_width: int
    px_height: int
    ppi: int
    page_width_mm: float
    page_height_mm: float
    margin_left_mm: float
    margin_right_mm: float
    margin_top_mm: float
    margin_bottom_mm: float
    font_size_pt: float
    leading_em: float
    heading_size_pt: float
    folder_name: str = ""
    unit_mm: float = 1.0  # scale for the typesetter's vertical gaps, insets and rules
    figure_width_frac: float = 0.88
    figure_max_height_mm: float = 85.0

    def with_text_size(self, text_size: str | None) -> "DeviceSpec":
        k = TEXT_SIZE_SCALE.get(text_size or "standard", 1.0)
        if k == 1.0:
            return self
        return replace(
            self,
            font_size_pt=round(self.font_size_pt * k, 2),
            heading_size_pt=round(self.heading_size_pt * k, 2),
        )

    @property
    def text_width_mm(self) -> float:
        return round(self.page_width_mm - self.margin_left_mm - self.margin_right_mm, 2)

    @property
    def margin_x_frac(self) -> float:
        """Normalized X (0..1) where the right margin starts (a label for marks only)."""
        return (self.page_width_mm - self.margin_right_mm) / self.page_width_mm

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "short_name": self.short_name,
            "screen_inches": self.screen_inches,
            "px_width": self.px_width,
            "px_height": self.px_height,
            "ppi": self.ppi,
            "page_width_mm": self.page_width_mm,
            "page_height_mm": self.page_height_mm,
            "margin_left_mm": self.margin_left_mm,
            "margin_right_mm": self.margin_right_mm,
            "margin_top_mm": self.margin_top_mm,
            "margin_bottom_mm": self.margin_bottom_mm,
            "text_width_mm": self.text_width_mm,
            "font_size_pt": self.font_size_pt,
            "leading_em": self.leading_em,
        }


TEXT_SIZE_SCALE: dict[str, float] = {"small": 0.9, "standard": 1.0, "large": 1.14}

DEVICE_SPECS: dict[str, DeviceSpec] = {
    "paper_pro": DeviceSpec(
        id="paper_pro",
        name="reMarkable Paper Pro",
        short_name="Paper Pro",
        screen_inches='11.8"',
        px_width=1620,
        px_height=2160,
        ppi=229,
        page_width_mm=179.5,
        page_height_mm=239.3,
        margin_left_mm=20.0,
        margin_right_mm=20.0,
        margin_top_mm=17.0,
        margin_bottom_mm=18.0,
        font_size_pt=12.5,
        leading_em=0.72,
        heading_size_pt=17.5,
        folder_name="Paper Pro",
    ),
    "move": DeviceSpec(
        id="move",
        name="reMarkable Paper Pro Move",
        short_name="Move",
        screen_inches='7.3"',
        px_width=954,
        px_height=1696,
        ppi=264,
        page_width_mm=91.8,
        page_height_mm=163.2,
        margin_left_mm=8.0,
        margin_right_mm=8.0,
        margin_top_mm=11.0,
        margin_bottom_mm=12.0,
        font_size_pt=10.5,
        leading_em=0.66,
        heading_size_pt=14.0,
        folder_name="Move",
        unit_mm=0.58,
        figure_width_frac=1.0,
        figure_max_height_mm=78.0,
    ),
    "rm2": DeviceSpec(
        id="rm2",
        name="reMarkable 2",
        short_name="rM2",
        screen_inches='10.3"',
        px_width=1404,
        px_height=1872,
        ppi=226,
        page_width_mm=157.8,
        page_height_mm=210.4,
        margin_left_mm=17.0,
        margin_right_mm=17.0,
        margin_top_mm=15.0,
        margin_bottom_mm=16.0,
        font_size_pt=12.0,
        leading_em=0.68,
        heading_size_pt=16.0,
        folder_name="reMarkable 2",
    ),
}


def spec_for_model(model: str | None, detected: str | None = None) -> DeviceSpec:
    if model in DEVICE_SPECS:
        return DEVICE_SPECS[model]
    if detected in DEVICE_SPECS:
        return DEVICE_SPECS[detected]
    return DEVICE_SPECS["paper_pro"]


def _vault_root() -> Path:
    env = os.environ.get("LOAM_VAULT", "").strip()
    if env:
        return Path(env)
    vdata = os.environ.get("LOAM_VAULT_DATA_DIR", "").strip()
    if vdata:
        p = Path(vdata).resolve()
        if len(p.parents) >= 4:
            return p.parents[3]
    return Path.home() / "vault"


def _private_dir() -> Path:
    env = os.environ.get("LOAM_PLUGIN_PRIVATE", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "loam" / "plugins" / "private" / PLUGIN_ID


def _settings_dir() -> Path:
    env = os.environ.get("LOAM_PLUGIN_SETTINGS_DIR", "").strip()
    if env:
        return Path(env)
    sfile = os.environ.get("LOAM_PLUGIN_SETTINGS", "").strip()
    if sfile:
        return Path(sfile).parent
    return Path.home() / "plugins" / "_settings" / PLUGIN_ID


def _plugin_data_dir() -> Path:
    env = os.environ.get("LOAM_PLUGIN_DATA", "").strip()
    if env:
        return Path(env)
    return Path.home() / "plugins" / "_data" / PLUGIN_ID


def _vault_data_dir() -> Path:
    env = os.environ.get("LOAM_VAULT_DATA_DIR", "").strip()
    if env:
        return Path(env)
    return _vault_root() / "System" / "Loam" / "data" / PLUGIN_ID


def _write_private_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class Config:
    def __init__(self) -> None:
        self.plugin_dir = Path(os.environ.get("LOAM_PLUGIN_DIR") or Path(__file__).resolve().parents[1])
        self.vault_root = _vault_root()
        self._env_documents_dir = (
            os.environ.get("REMARKABLE_DOCUMENTS_DIR")
            or os.environ.get("REMARKABLE_ARTICLES_DIR")
            or ""
        ).strip()
        self._env_notebooks_dir = (os.environ.get("REMARKABLE_NOTEBOOKS_DIR") or "").strip()
        self._env_attachments_dir = (
            os.environ.get("REMARKABLE_ATTACHMENTS_DIR")
            or os.environ.get("REMARKABLE_INK_DIR")
            or ""
        ).strip()

        self.private_dir = _private_dir()
        self.settings_dir = _settings_dir()
        self.values_path = self.settings_dir / "values.json"
        self.plugin_data_dir = _plugin_data_dir()
        self.vault_data_dir = _vault_data_dir()
        self.keys_file = Path(os.environ.get("LOAM_PLUGIN_KEYS") or (self.private_dir / "keys.env"))

        # Dedicated private credential & cache storage (never in git or vault)
        self.auth_path = self.private_dir / "auth.json"
        self.state_path = self.private_dir / "sync_state.json"
        self.cache_dir = self.private_dir / "cache"
        self.blobs_dir = self.cache_dir / "blobs"
        self.typeset_dir = self.cache_dir / "typeset"
        self.renders_dir = self.cache_dir / "renders"
        self.tree_cache_path = self.cache_dir / "tree.json"
        self.transcriptions_path = self.cache_dir / "transcriptions.json"

        self.port = int(os.environ.get("PORT") or os.environ.get("LOAM_PLUGIN_PORT") or "0")
        self.base_path = (os.environ.get("LOAM_PLUGIN_BASE") or "/x/remarkable/").rstrip("/") + "/"
        self.auth_url = (os.environ.get("RM_AUTH_URL") or DEFAULT_AUTH_URL).rstrip("/")
        self.sync_url = (os.environ.get("RM_SYNC_URL") or DEFAULT_SYNC_URL).rstrip("/")

        self.gemini_url = (os.environ.get("GEMINI_API_URL") or "https://generativelanguage.googleapis.com").rstrip("/")
        self.openai_url = (os.environ.get("OPENAI_API_URL") or "https://api.openai.com").rstrip("/")
        self.vision_model = (os.environ.get("REMARKABLE_VISION_MODEL") or "gemini-flash-latest").strip()
        self.openai_vision_model = (os.environ.get("REMARKABLE_OPENAI_VISION_MODEL") or "gpt-4o-mini").strip()

        env_typst = os.environ.get("REMARKABLE_TYPST_BIN")
        if env_typst is not None:
            self.typst_bin = env_typst.strip()
        elif Path("/usr/local/bin/typst").is_file() and os.access("/usr/local/bin/typst", os.X_OK):
            self.typst_bin = "/usr/local/bin/typst"
        else:
            self.typst_bin = shutil.which("typst") or ""

    # -------- Dynamic vault folder resolution (env override -> saved setting -> fresh default) --------

    def _resolve_folder(self, key: str, env_val: str, default_rel: str) -> tuple[str, Path, bool]:
        if env_val:
            abs_p = Path(env_val).expanduser()
            try:
                rel = abs_p.resolve().relative_to(self.vault_root.resolve()).as_posix()
            except ValueError:
                rel = default_rel
            return rel, abs_p, True
        raw = self.settings_values().get(key, default_rel)
        try:
            rel, abs_p = normalize_vault_folder(raw, self.vault_root)
            return rel, abs_p, False
        except ValueError:
            rel, abs_p = normalize_vault_folder(default_rel, self.vault_root)
            return rel, abs_p, False

    @property
    def documents_folder_rel(self) -> str:
        return self._resolve_folder("documents_folder", self._env_documents_dir, DEFAULT_DOCUMENTS_FOLDER)[0]

    @property
    def documents_dir(self) -> Path:
        return self._resolve_folder("documents_folder", self._env_documents_dir, DEFAULT_DOCUMENTS_FOLDER)[1]

    @property
    def notebooks_folder_rel(self) -> str:
        return self._resolve_folder("notebooks_folder", self._env_notebooks_dir, DEFAULT_NOTEBOOKS_FOLDER)[0]

    @property
    def notebooks_dir(self) -> Path:
        return self._resolve_folder("notebooks_folder", self._env_notebooks_dir, DEFAULT_NOTEBOOKS_FOLDER)[1]

    @property
    def attachments_folder_rel(self) -> str:
        return self._resolve_folder("attachments_folder", self._env_attachments_dir, DEFAULT_ATTACHMENTS_FOLDER)[0]

    @property
    def attachments_dir(self) -> Path:
        return self._resolve_folder("attachments_folder", self._env_attachments_dir, DEFAULT_ATTACHMENTS_FOLDER)[1]

    def folder_info(self) -> dict[str, dict[str, Any]]:
        doc_rel, doc_abs, doc_env = self._resolve_folder("documents_folder", self._env_documents_dir, DEFAULT_DOCUMENTS_FOLDER)
        nb_rel, nb_abs, nb_env = self._resolve_folder("notebooks_folder", self._env_notebooks_dir, DEFAULT_NOTEBOOKS_FOLDER)
        att_rel, att_abs, att_env = self._resolve_folder("attachments_folder", self._env_attachments_dir, DEFAULT_ATTACHMENTS_FOLDER)
        return {
            "documents_folder": {"path": doc_rel, "exists": doc_abs.is_dir(), "from_env": doc_env},
            "notebooks_folder": {"path": nb_rel, "exists": nb_abs.is_dir(), "from_env": nb_env},
            "attachments_folder": {"path": att_rel, "exists": att_abs.is_dir(), "from_env": att_env},
        }

    def ensure_dirs(self) -> None:
        """Create private cache directories only (never creates vault folders until a note is written)."""
        for d in (
            self.private_dir,
            self.cache_dir,
            self.blobs_dir,
            self.typeset_dir,
            self.renders_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.private_dir, 0o700)
        except OSError:
            pass

    def read_key(self, name: str) -> str:
        env_val = os.environ.get(f"REMARKABLE_OVERRIDE_{name}", "").strip()
        if env_val:
            return env_val
        try:
            text = self.keys_file.read_text(encoding="utf-8")
        except OSError:
            return ""
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == name:
                return v.strip().strip('"').strip("'")
        return ""

    # -------- Private auth token storage (0600, never printed) --------

    def load_auth(self) -> dict[str, Any]:
        if not self.auth_path.is_file():
            return {}
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_auth(self, data: dict[str, Any]) -> None:
        self.ensure_dirs()
        _write_private_json(self.auth_path, data)

    def clear_auth(self) -> None:
        self.auth_path.unlink(missing_ok=True)

    # -------- Plugin settings (`settings.entry` values.json) --------

    def raw_saved_settings(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.values_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def settings_values(self) -> dict[str, str]:
        raw = self.raw_saved_settings()
        out = dict(DEFAULTS)
        for old_k, new_k in _LEGACY_KEY_ALIASES.items():
            if old_k in raw and new_k not in raw and isinstance(raw[old_k], str):
                out[new_k] = raw[old_k]
        for k, v in raw.items():
            if k in DEFAULTS and isinstance(v, str):
                out[k] = v
        if out["device_model"] not in VALID_MODELS:
            out["device_model"] = DEFAULTS["device_model"]
        out["devices"] = ",".join(clean_device_list(out["devices"]))
        for model in DEVICE_ORDER:
            if out[f"text_size_{model}"] not in VALID_TEXT_SIZES:
                out[f"text_size_{model}"] = "standard"
        if out["sync_interval"] not in INTERVAL_SECONDS:
            out["sync_interval"] = DEFAULTS["sync_interval"]
        if out["place_mode"] not in VALID_PLACE_MODES:
            out["place_mode"] = DEFAULTS["place_mode"]
        for sk in _SWITCH_KEYS:
            if out[sk] not in ("on", "off"):
                out[sk] = DEFAULTS[sk]
        for fk in _FOLDER_KEYS:
            try:
                norm, _ = normalize_vault_folder(out[fk], self.vault_root)
                out[fk] = norm
            except ValueError:
                out[fk] = DEFAULTS[fk]
        return out

    def set_setting(self, key: str, value: str) -> dict[str, str]:
        key = _LEGACY_KEY_ALIASES.get(key, key)
        if key not in DEFAULTS:
            raise ValueError(f"Unknown setting: {key}")
        val = str(value)
        if key == "device_model" and val not in VALID_MODELS:
            raise ValueError(f"device_model must be one of {VALID_MODELS}")
        if key == "devices":
            asked = [x.strip() for x in val.split(",") if x.strip()]
            unknown = [x for x in asked if x not in DEVICE_ORDER]
            if unknown:
                raise ValueError(f"devices takes a comma-separated list of {', '.join(DEVICE_ORDER)}")
            val = ",".join(clean_device_list(val))
        if key.startswith("text_size_") and val not in VALID_TEXT_SIZES:
            raise ValueError(f"{key} must be one of {VALID_TEXT_SIZES}")
        if key == "sync_interval" and val not in INTERVAL_SECONDS:
            raise ValueError(f"sync_interval must be one of {list(INTERVAL_SECONDS)}")
        if key == "place_mode" and val not in VALID_PLACE_MODES:
            raise ValueError(f"place_mode must be one of {VALID_PLACE_MODES}")
        if key in _SWITCH_KEYS and val not in ("on", "off"):
            raise ValueError(f"{key} must be 'on' or 'off'")
        if key in _FOLDER_KEYS:
            env_locked = (
                (key == "documents_folder" and bool(self._env_documents_dir))
                or (key == "notebooks_folder" and bool(self._env_notebooks_dir))
                or (key == "attachments_folder" and bool(self._env_attachments_dir))
            )
            if env_locked:
                raise PermissionError(f"{key} is set by an environment override on this server.")
            val, _ = normalize_vault_folder(val, self.vault_root)

        loam_lib = os.environ.get("LOAM_LIB", "").strip()
        used_loam = False
        if loam_lib and Path(loam_lib).is_dir() and not os.environ.get("REMARKABLE_LOCAL_SETTINGS"):
            if loam_lib not in sys.path:
                sys.path.insert(0, loam_lib)
            try:
                import loam_contributions  # type: ignore

                loam_contributions.set_setting(PLUGIN_ID, key, val)
                used_loam = True
            except Exception:
                used_loam = False

        if not used_loam:
            self.settings_dir.mkdir(parents=True, exist_ok=True)
            cur = self.raw_saved_settings()
            cur[key] = val
            tmp = self.values_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cur, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, self.values_path)

        return self.settings_values()

    def text_size_for(self, model: str) -> str:
        return self.settings_values().get(f"text_size_{model}", "standard")

    def parse_csv_setting(self, key: str) -> list[str]:
        raw = self.settings_values().get(key, "")
        return [x.strip() for x in raw.split(",") if x.strip()]

    def set_csv_setting(self, key: str, items: list[str]) -> dict[str, str]:
        cleaned = list(dict.fromkeys(x.strip() for x in items if x.strip()))
        # Keep within Loam's 500-char text setting limit
        joined = ",".join(cleaned)
        if len(joined) > 500:
            raise ValueError(f"{key} exceeds 500-character setting limit.")
        return self.set_setting(key, joined)
