"""Bank resolution that mirrors the Hindsight coding-agent configuration exactly.

The rule this plugin enforces depends on one question only: *would this dsh run
write into a project bank?* Hindsight answers that from its own config
(`~/.hindsight/coding-agent.json`), so this module reimplements the same
resolution the `hindsight-coding-agents` dsh plugin performs:

    configuredDir -> isWithin (longest prefix) -> mapPathToBank / optInPaths
    disabled: true  -> nothing is written
    otherwise       -> bank id from the map, or the `coding-agent::{gitProject}` template

Nothing here talks to Hindsight; it only reads the same config file so the guard
and the writer agree on the target bank.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG_PATH = "~/.hindsight/coding-agent.json"
DEFAULT_TEMPLATE = "coding-agent::{gitProject}"
DEFAULT_HARNESS = "coding"
DEFAULT_BANK_NAME = "coding"


@dataclass(frozen=True)
class Resolution:
    """What Hindsight would do with a directory."""

    cwd: str
    bank: str | None
    disabled: bool
    reason: str
    config_path: str
    rule: str = ""

    @property
    def is_project(self) -> bool:
        """True when the run would write into a dedicated (non-shared) bank."""
        return (not self.disabled) and bool(self.bank) and not self._is_shared_bank

    _is_shared_bank: bool = False

    def describe(self) -> str:
        if self.disabled:
            return f"memory disabled for {self.cwd} ({self.reason})"
        if not self.bank:
            return f"no bank resolved for {self.cwd} ({self.reason})"
        scope = "shared" if self._is_shared_bank else "project"
        return f"bank={self.bank} ({scope}, {self.reason})"


def config_path() -> Path:
    raw = os.environ.get("HINDSIGHT_CODING_AGENT_CONFIG") or DEFAULT_CONFIG_PATH
    return Path(os.path.expanduser(raw))


def load_config(path: Path | None = None) -> dict | None:
    """The coding-agent config, or None when it is absent/unreadable."""
    p = path or config_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def hermes_bank_id(default: str = "hermes") -> str:
    """The shared bank Hermes itself uses, read from its own Hindsight config."""
    override = os.environ.get("HERMES_DSH_SHARED_BANK")
    if override:
        return override.strip()
    try:
        cfg = json.loads(Path(os.path.expanduser("~/.hermes/hindsight/config.json")).read_text(encoding="utf-8"))
        value = cfg.get("bank_id") or (cfg.get("banks") or {}).get("bankId")
        if isinstance(value, str) and value.strip():
            return value.strip()
    except (OSError, ValueError):
        pass
    return default


# ── path helpers, matching the JS implementation ─────────────────────────────

def configured_dir(value: str) -> str:
    """`~` expansion + normalisation, without a trailing separator."""
    expanded = os.path.expanduser(value)
    normalized = os.path.normpath(expanded)
    return normalized.rstrip(os.sep) or os.sep


def is_within(directory: str, configured: str) -> bool:
    return directory == configured or directory.startswith(configured + os.sep)


def map_lookup(mapping: dict | None, directory: str) -> tuple[bool, object]:
    """Longest-prefix lookup. Returns (found, value) — `""` is a real value."""
    best: tuple[int, object] | None = None
    for key, value in (mapping or {}).items():
        if not isinstance(key, str):
            continue
        candidate = configured_dir(key)
        if is_within(directory, candidate):
            if best is None or len(candidate) > best[0]:
                best = (len(candidate), value)
    return (True, best[1]) if best else (False, None)


def _git(args: list[str], cwd: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def repository_root(directory: str) -> str | None:
    """Repository root for a directory (worktrees resolve to their main root)."""
    common = _git(["rev-parse", "--git-common-dir"], directory)
    if not common:
        return None
    path = common if os.path.isabs(common) else os.path.join(directory, common)
    path = os.path.normpath(path)
    if os.path.basename(path) == ".git":
        return os.path.dirname(path)
    return path


def git_project_name(directory: str, resolve_worktrees: bool = True) -> str | None:
    if resolve_worktrees:
        root = repository_root(directory)
        if root:
            return os.path.basename(root) or None
    base = os.path.basename(os.path.normpath(directory))
    return base or None


def _template_bank(template: str, directory: str, harness: str = DEFAULT_HARNESS) -> str | None:
    name = git_project_name(directory)
    project = os.path.basename(os.path.normpath(directory)) or None
    values = {"gitProject": name, "project": project, "harness": harness, "channel": "default", "user": "anonymous"}
    out = template
    for key, value in values.items():
        token = "{" + key + "}"
        if token in out:
            if value is None:
                return None
            out = out.replace(token, str(value))
    return out or None


# ── the resolution itself ────────────────────────────────────────────────────

def resolve(cwd: str, cfg: dict | None = None, *, shared_bank: str | None = None) -> Resolution:
    """Resolve what bank Hindsight would use for `cwd`.

    Two spellings of the same directory must land in the same bank: a relative
    path (resolved against the process directory, like dsh does) and a symlink
    (resolved against its target). The literal form is tried first so a config
    that maps the link itself still wins.
    """
    expanded = os.path.expanduser(str(cwd or "").strip() or os.getcwd())
    directory = os.path.normpath(os.path.abspath(expanded))
    config = cfg if cfg is not None else load_config()
    shared = shared_bank or hermes_bank_id()

    resolution = _resolve_one(directory, config, shared)
    if resolution.is_project:
        return resolution
    real = os.path.realpath(directory)
    if real != directory:
        via_real = _resolve_one(real, config, shared)
        if via_real.is_project:
            return via_real
    return resolution


def _resolve_one(directory: str, path: dict | None, shared: str) -> Resolution:
    if path is None:
        return Resolution(directory, None, True, "hindsight config not found", str(config_path()))

    harness = str(path.get("harness") or DEFAULT_HARNESS)
    resolve_worktrees = bool(path.get("resolveWorktrees", True))

    # opt-in gate: outside the opted-in folders nothing is written at all
    if path.get("optInOnly"):
        opted = any(
            is_within(directory, configured_dir(str(p)))
            for p in (path.get("optInPaths") or [])
            if isinstance(p, str) and p.strip()
        )
        mapped, _ = map_lookup(path.get("mapPathToBank"), directory)
        if not (opted or mapped):
            return Resolution(directory, None, True, "directory is not opted in", str(config_path()))

    # per-directory override (may disable memory for this path)
    found_section, section = map_lookup(path.get("paths"), directory)
    if found_section and isinstance(section, dict) and section.get("disabled") is True:
        return Resolution(directory, None, True, "disabled by paths override", str(config_path()))

    found_bank, mapped_bank = map_lookup(path.get("mapPathToBank"), directory)
    rule = "mapPathToBank"
    bank: str | None = None
    if found_bank and isinstance(mapped_bank, str) and mapped_bank.strip():
        bank = mapped_bank.strip()
    else:
        static = path.get("bankId")
        dynamic = path.get("dynamicBankId", not static)
        if not dynamic and isinstance(static, str) and static.strip():
            bank, rule = static.strip(), "bankId"
        else:
            template = str(path.get("bankIdTemplate") or DEFAULT_TEMPLATE)
            bank, rule = _template_bank(template, directory, harness), f"template {template}"

    if not bank:
        return Resolution(directory, None, True, "bank could not be derived", str(config_path()))

    # a `banks.<id>` section may rename the bank
    bank_section = (path.get("banks") or {}).get(bank)
    if isinstance(bank_section, dict) and isinstance(bank_section.get("bank"), str) and bank_section["bank"].strip():
        bank = bank_section["bank"].strip()

    return Resolution(directory, bank, False, rule, str(config_path()), rule=rule,
                      _is_shared_bank=(bank == shared))


def guard_needed(cwd: str, cfg: dict | None = None) -> tuple[bool, Resolution]:
    """Whether this call must satisfy the delegation contract."""
    res = resolve(cwd, cfg)
    return (res.is_project, res)
