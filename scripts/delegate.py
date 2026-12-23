#!/usr/bin/env python3
"""工作树的建、列、合、删.

插件本身不建树、不删树、不合并, 只做断言; 这个脚本是运维入口, 不注册成
Hermes 工具. new 固定布局: <repo>/.agents/worktrees/hermes-dsh-<slug>-<4hex>,
分支 hermes-dsh/<slug>-<4hex>, base 是建树时 <repo> 的 HEAD. merge/drop
可操作 .agents/worktrees/ 下任意合法工作树名 (含 dsh 的 dsh-<8hex>),
分支以 git worktree list 为准. new 重复给 --task 时一次建多棵树 (并行派活用),
一棵时输出单个 JSON, 多棵时输出 {"worktrees": [...]}.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

WORKTREES_DIR = ".agents/worktrees"
EXCLUDE_PATTERN = ".agents/worktrees/"
# 旧版误用的单数路径, 建树时从 .git/info/exclude 迁移到新路径.
LEGACY_EXCLUDE_PATTERN = ".agent/worktrees/"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
NAME_RE = re.compile(r"^hermes-dsh-[a-z0-9][a-z0-9-]{1,40}-[0-9a-f]{4}$")
NAME_PREFIX = "hermes-dsh-"
BRANCH_PREFIX = "hermes-dsh/"
SKILL_LINKS = (".dsh/skills", ".agents/skills", ".claude/skills")
_GIT_TIMEOUT = 120.0


class DelegateError(Exception):
    """可预期错误: 打印清楚信息并以非 0 退出."""


# ── git helpers ─────────────────────────────────────────────────────────────

def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DelegateError(f"无法运行 git：{exc}") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DelegateError(f"git {' '.join(args)} 失败：\n{detail}")
    return proc


def _resolve_repo(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise DelegateError(f"仓库目录不存在：{raw}")
    proc = _git(path, "rev-parse", "--show-toplevel", check=False)
    if proc.returncode != 0:
        raise DelegateError(f"不是 git 仓库：{raw}")
    out = proc.stdout.strip()
    if not out:
        raise DelegateError(f"不是 git 仓库：{raw}")
    return Path(out).resolve()


def _head(repo: Path) -> str:
    proc = _git(repo, "rev-parse", "HEAD", check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise DelegateError("仓库还没有提交（HEAD 不存在），无法确定 base")
    return proc.stdout.strip()


def _common_dir(repo: Path) -> Path:
    out = _git(repo, "rev-parse", "--git-common-dir").stdout.strip()
    path = Path(out)
    if not path.is_absolute():
        path = repo / path
    return path.resolve()


def _root(repo: Path) -> Path:
    return repo / WORKTREES_DIR


def _inside(child: str | Path, parent: Path) -> bool:
    try:
        child_real = os.path.realpath(str(child))
        parent_real = os.path.realpath(str(parent))
        return os.path.commonpath([child_real, parent_real]) == parent_real
    except (OSError, ValueError):
        return False


def _branch_exists(repo: Path, branch: str) -> bool:
    proc = _git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    return proc.returncode == 0


# ── names ───────────────────────────────────────────────────────────────────

def _check_slug(slug: str) -> None:
    if not SLUG_RE.fullmatch(slug or ""):
        raise DelegateError(
            f"slug 不合法：{slug!r}；要求匹配 ^[a-z0-9][a-z0-9-]{{1,40}}$"
        )


def _check_name(name: str) -> str:
    """merge/drop 接受受管目录下任意合法目录名, 只挡路径穿越."""
    if (
        not name
        or name.startswith(".")
        or "/" in name
        or "\\" in name
        or ".." in name
    ):
        raise DelegateError(
            f"工作树名字不合法：{name!r}；不能为空、不能以 . 开头、不能包含 /、\\ 或 .."
        )
    return name


def _branch_for(name: str) -> str:
    return BRANCH_PREFIX + name[len(NAME_PREFIX):]


def _pick_name(repo: Path, slug: str) -> str:
    root = _root(repo)
    for _ in range(50):
        name = f"{NAME_PREFIX}{slug}-{secrets.token_hex(2)}"
        path = root / name
        if path.exists() or path.is_symlink():
            continue
        if _branch_exists(repo, _branch_for(name)):
            continue
        return name
    raise DelegateError(f"无法为 {slug} 生成唯一的工作树名字")


# ── worktree list ───────────────────────────────────────────────────────────

def _worktrees(repo: Path) -> list[dict]:
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    entries: list[dict] = []
    current: dict[str, Any] = {}
    for line in out.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current["path"] = value
        elif key == "HEAD":
            current["head"] = value
        elif key == "branch":
            current["branch"] = value[len("refs/heads/"):] if value.startswith("refs/heads/") else value
        elif key in {"bare", "detached", "locked"}:
            current[key] = value or True
        elif key == "prunable":
            current["prunable"] = value or True
    if current:
        entries.append(current)
    return entries


def _entry_for_name(repo: Path, name: str) -> dict:
    _check_name(name)
    root = _root(repo)
    for entry in _worktrees(repo):
        path = Path(entry.get("path") or "")
        if path.name != name:
            continue
        if not _inside(path, root) or os.path.realpath(str(path)) == os.path.realpath(str(root)):
            continue
        return entry
    raise DelegateError(f"找不到工作树 {name}（只管理 {root}/ 下的工作树）")


def _base_for(repo: Path, branch: str | None, head: str | None) -> str | None:
    if branch:
        main_head = _git(repo, "rev-parse", "HEAD", check=False)
        if main_head.returncode == 0 and main_head.stdout.strip():
            merged = _git(repo, "merge-base", branch, main_head.stdout.strip(), check=False)
            if merged.returncode == 0 and merged.stdout.strip():
                return merged.stdout.strip()
    return head


# ── jobs ────────────────────────────────────────────────────────────────────

def _jobs_dir() -> Path:
    override = os.environ.get("HERMES_DSH_DELEGATION_JOB_DIR")
    if override:
        return Path(override).expanduser()
    state = os.environ.get("HERMES_DSH_DELEGATION_STATE_DIR")
    if state:
        return Path(state).expanduser().parent / "dsh-jobs"
    home = os.environ.get("HERMES_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".hermes"
    return base / "state" / "dsh-jobs"


def _running_jobs() -> list[dict]:
    directory = _jobs_dir()
    if not directory.is_dir():
        return []
    jobs: list[dict] = []
    for path in sorted(directory.glob("*.json")):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(job, dict) and job.get("status") == "running":
            jobs.append(job)
    return jobs


def _job_view(job: dict) -> dict:
    started = job.get("started_at") or job.get("created_at")
    try:
        elapsed = max(0.0, time.time() - float(started))
    except (TypeError, ValueError):
        elapsed = None
    task = " ".join(str(job.get("task") or "").replace("\n", " ").split())
    return {
        "id": job.get("id"),
        "task": task[:60],
        "elapsed_s": round(elapsed, 1) if elapsed is not None else None,
        "cwd": job.get("cwd"),
    }


# ── commands ────────────────────────────────────────────────────────────────

def _write_exclude(repo: Path, common: Path) -> None:
    info = common / "info"
    info.mkdir(parents=True, exist_ok=True)
    exclude = info / "exclude"
    try:
        lines = exclude.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    legacy_lines = {LEGACY_EXCLUDE_PATTERN, LEGACY_EXCLUDE_PATTERN.rstrip("/")}
    migrated: list[str] = []
    changed = False
    for line in lines:
        if line.strip() in legacy_lines:
            changed = True
            continue
        migrated.append(line)
    if EXCLUDE_PATTERN not in migrated:
        migrated.append(EXCLUDE_PATTERN)
        changed = True
    if changed:
        exclude.write_text("\n".join(migrated) + "\n", encoding="utf-8")


def _write_root_gitignore(root: Path) -> None:
    path = root / ".gitignore"
    try:
        if path.read_text(encoding="utf-8").strip() == "*":
            return
    except OSError:
        pass
    path.write_text("*\n", encoding="utf-8")


def _link_skills(repo: Path, worktree: Path) -> None:
    for rel in SKILL_LINKS:
        source = repo / rel
        if not source.exists():
            continue
        target = worktree / rel
        if target.exists() or target.is_symlink():
            continue  # 已存在就不动, 可能是 tracked 文件或上一次的半成品
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source, target_is_directory=True)


def _cmd_new(args: argparse.Namespace) -> int:
    repo = _resolve_repo(args.repo)
    slugs = list(args.task or [])
    if not slugs:
        raise DelegateError("缺少 --task")
    for slug in slugs:
        _check_slug(slug)
    base = _head(repo)
    common = _common_dir(repo)
    root = _root(repo)
    root.mkdir(parents=True, exist_ok=True)
    created: list[dict] = []
    for slug in slugs:
        name = _pick_name(repo, slug)
        branch = _branch_for(name)
        path = root / name
        proc = _git(repo, "worktree", "add", "-b", branch, str(path), base, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            done = "、".join(str(item["path"]) for item in created) or "无"
            raise DelegateError(f"git worktree add 失败（已创建：{done}）：\n{detail}")
        created.append({
            "path": str(path),
            "branch": branch,
            "base_oid": base,
            "slug": slug,
        })
        _write_exclude(repo, common)
        _write_root_gitignore(root)
        _link_skills(repo, path)

    if len(created) == 1:
        only = created[0]
        print(json.dumps({
            "path": only["path"],
            "branch": only["branch"],
            "base_oid": only["base_oid"],
            "repo": str(repo),
            "git_common_dir": str(common),
        }, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps({
        "repo": str(repo),
        "git_common_dir": str(common),
        "worktrees": created,
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    repo = _resolve_repo(args.repo)
    root = _root(repo)
    running = _running_jobs()
    entries = _worktrees(repo)
    # 主检出包含 .agents/worktrees, 所以 job 要归给路径最深的那个 worktree.
    owners: dict[str, list[dict]] = {}
    for job in running:
        cwd = job.get("cwd")
        if not isinstance(cwd, str):
            continue
        best: Path | None = None
        for entry in entries:
            candidate = Path(entry.get("path") or "")
            if not _inside(cwd, candidate):
                continue
            if best is None or len(os.path.realpath(str(candidate))) > len(os.path.realpath(str(best))):
                best = candidate
        if best is not None:
            owners.setdefault(os.path.realpath(str(best)), []).append(job)

    items: list[dict] = []
    for entry in entries:
        path = Path(entry.get("path") or "")
        branch = entry.get("branch")
        managed = _inside(path, root) and os.path.realpath(str(path)) != os.path.realpath(str(root))
        candidates = owners.get(os.path.realpath(str(path))) or []
        job = candidates[0] if candidates else None
        base_oid = _base_for(repo, branch, entry.get("head"))
        items.append({
            "path": str(path),
            "name": path.name,
            "branch": branch,
            "base": base_oid,
            "base_oid": base_oid,
            "head": entry.get("head"),
            "managed": managed,
            "is_managed": managed,
            "has_running_job": job is not None,
            "running_job": _job_view(job) if job else None,
        })
    print(json.dumps({
        "repo": str(repo),
        "worktrees_root": str(root),
        "worktrees": items,
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_merge(args: argparse.Namespace) -> int:
    repo = _resolve_repo(args.repo)
    entry = _entry_for_name(repo, args.name)
    branch = entry.get("branch")
    if not branch:
        raise DelegateError(f"工作树 {args.name} 没有关联分支，无法合并")
    command = ["merge"]
    if args.no_ff:
        command.append("--no-ff")
    # 不捕获输出: 冲突信息原样交给调用者, 也不自动解决.
    proc = subprocess.run(["git", "-C", str(repo), *command, branch])
    return proc.returncode if proc.returncode else 0


def _cmd_drop(args: argparse.Namespace) -> int:
    repo = _resolve_repo(args.repo)
    entry = _entry_for_name(repo, args.name)
    path = Path(entry.get("path") or "")
    branch = entry.get("branch")
    if not branch and not entry.get("detached"):
        # 只为 hermes-dsh 命名树保留旧兜底; dsh 树不猜 hermes-dsh/ 分支.
        if NAME_RE.fullmatch(args.name):
            branch = _branch_for(args.name)

    _git(repo, "worktree", "remove", "--force", str(path))
    branch_deleted = False
    if not args.keep_branch and branch:
        proc = _git(repo, "branch", "-D", branch, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise DelegateError(f"工作树已删除，但删分支 {branch} 失败：\n{detail}")
        branch_deleted = True
    print(json.dumps({
        "dropped": args.name,
        "path": str(path),
        "branch": branch,
        "branch_deleted": branch_deleted,
    }, ensure_ascii=False, indent=2))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="delegate.py",
        description="管理 <repo>/.agents/worktrees 下的隔离工作树（不合并到别的仓库）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    new = sub.add_parser("new", help="新建工作树")
    new.add_argument("--repo", required=True, help="主检出路径")
    new.add_argument(
        "--task",
        required=True,
        action="append",
        metavar="SLUG",
        help="slug（^[a-z0-9][a-z0-9-]{1,40}$）；重复给多个可一次建好几棵树",
    )
    new.set_defaults(func=_cmd_new)

    listing = sub.add_parser("list", help="列出工作树与 running job")
    listing.add_argument("--repo", required=True, help="主检出路径")
    listing.set_defaults(func=_cmd_list)

    merge = sub.add_parser("merge", help="在主检出里合并某棵工作树（分支取自 git worktree list）")
    merge.add_argument("--repo", required=True, help="主检出路径")
    merge.add_argument("--name", required=True, help="工作树名字（.agents/worktrees/ 下的目录名）")
    merge.add_argument("--no-ff", action="store_true", help="强制生成合并提交")
    merge.set_defaults(func=_cmd_merge)

    drop = sub.add_parser("drop", help="删除工作树（可选保留分支）")
    drop.add_argument("--repo", required=True, help="主检出路径")
    drop.add_argument("--name", required=True, help="工作树名字（.agents/worktrees/ 下的目录名）")
    drop.add_argument("--keep-branch", action="store_true", help="保留分支（默认删除 git worktree list 里的实际分支）")
    drop.set_defaults(func=_cmd_drop)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (DelegateError, OSError) as exc:
        print(f"delegate: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
