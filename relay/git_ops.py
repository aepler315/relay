"""Run Git queries and manage Relay's isolated worktrees."""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Iterable, Mapping
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_IMODE, S_ISREG
from subprocess import CompletedProcess, SubprocessError, TimeoutExpired
from tempfile import TemporaryDirectory
from typing import Literal, Self
from uuid import uuid4

from relay._git_fs import (
    clean_tree,
    extended_path,
    first_link,
    is_directory_reparse,
    is_link,
    remove_tree,
    walk_directories,
)
from relay.config import WorktreeConfig, validate_branch_name
from relay.proc import run_command
from relay.state.io import atomic_write_bytes
from relay.tools.paths import (
    PathPolicy,
    compile_glob,
    is_test_argument_path,
    normalize_glob,
    normalize_path,
)

_RUN_ID = re.compile(r"[0-9a-f]{6}")
_ATTEMPT_BRANCH = re.compile(r"relay/[0-9a-f]{6}/[^/]+-a[0-9]+")
_GIT_SELECTORS = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_QUARANTINE_PATH",
    "GIT_WORK_TREE",
)
_CLEANUP_ERRORS = (OSError, ValueError, RuntimeError, SubprocessError)


class GitError(ValueError):
    """Git could not complete an operation."""


class SetupError(ValueError):
    """A worktree bootstrap or sync command failed."""

    def __init__(
        self,
        stage: Literal["bootstrap", "sync"],
        reason: Literal["command_not_found", "setup_failed"],
        argv: tuple[str, ...],
        output: str,
        returncode: int | None = None,
    ) -> None:
        self.stage = stage
        self.reason = reason
        self.argv = argv
        self.output = output
        self.returncode = returncode
        target = argv[0] if argv else "worktree input files"
        super().__init__(f"Worktree {stage} failed ({reason}): {target}")


def git(
    cwd: Path, *args: str, api_key_envs: Iterable[str] = ()
) -> CompletedProcess[bytes]:
    """Run Git with split streams, preserving raw paths and structured output."""
    return run_command(
        ["git", "-c", "core.longpaths=true", *args],
        cwd=cwd,
        api_key_envs=(*api_key_envs, *_GIT_SELECTORS),
        merge_stderr=False,
        binary=True,
    )


def _checked(result: CompletedProcess[bytes]) -> bytes:
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise GitError(detail or f"Git exited with status {result.returncode}")
    return result.stdout


def git_checked(cwd: Path, *args: str, api_key_envs: Iterable[str] = ()) -> bytes:
    return _checked(git(cwd, *args, api_key_envs=api_key_envs))


def _nul_paths(output: bytes) -> list[str]:
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def registered_worktrees(
    cwd: Path, *, api_key_envs: Iterable[str] = ()
) -> dict[Path, str | None]:
    """Return Git's registered paths and short branch names, including detached entries."""
    output = git_checked(
        cwd, "worktree", "list", "--porcelain", "-z", api_key_envs=api_key_envs
    )
    worktrees: dict[Path, str | None] = {}
    for record in output.split(b"\0\0"):
        if not record:
            continue
        first, *fields = _nul_paths(record)
        path = first.removeprefix("worktree ")
        branch = next(
            (
                field.removeprefix("branch refs/heads/")
                for field in fields
                if field.startswith("branch refs/heads/")
            ),
            None,
        )
        worktrees[Path(path)] = branch
    return worktrees


def main_checkout(cwd: Path) -> Path:
    """Find the main checkout, or use cwd when initializing outside Git."""
    for checkout in (cwd, *cwd.parents):
        marker = checkout / ".git"
        if marker.is_dir():
            return checkout
        if marker.is_file():
            result = git(checkout, "worktree", "list", "--porcelain", "-z")
            first_record, _, _ = result.stdout.partition(b"\0\0")
            primary, *attributes = first_record.split(b"\0")
            if result.returncode == 0 and primary.startswith(b"worktree "):
                if b"bare" in attributes:
                    raise ValueError(
                        "This bare repository has no main checkout for Relay state"
                    )
                return Path(os.fsdecode(primary.removeprefix(b"worktree "))).resolve(
                    strict=True
                )
            detail = result.stderr.decode(errors="replace").strip()
            raise ValueError(
                f"Git could not locate the main checkout for {checkout}: {detail}"
            )
    return cwd


def tracked_head_paths(root: Path, *, api_key_envs: Iterable[str] = ()) -> list[str]:
    """List committed files and gitlinks on HEAD, with an empty list for unborn HEAD."""
    keys = tuple(api_key_envs)
    head = git(
        root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", api_key_envs=keys
    )
    if head.returncode == 1:
        branch = git(root, "symbolic-ref", "--quiet", "HEAD", api_key_envs=keys)
        if branch.returncode == 0:
            ref = branch.stdout.rstrip(b"\n")
            refs = git(
                root,
                "for-each-ref",
                "--format=%(refname)",
                os.fsdecode(ref),
                api_key_envs=keys,
            )
            if (
                refs.returncode == 0
                and not refs.stderr
                and ref not in refs.stdout.splitlines()
            ):
                return []
    if head.returncode != 0:
        detail = head.stderr.decode(errors="replace").strip()
        raise ValueError(
            f"Git could not resolve HEAD in {root}: {detail or 'invalid HEAD'}"
        )

    commit = head.stdout.decode("ascii").strip()
    result = git(
        root, "ls-tree", "-rz", "--full-tree", "--name-only", commit, api_key_envs=keys
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise ValueError(f"Git could not list paths in HEAD: {detail}")
    return _nul_paths(result.stdout)


def checkout_has_source_files(
    root: Path,
    files: Literal["tracked", "untracked", "all"],
    *,
    api_key_envs: Iterable[str] = (),
) -> bool:
    """Look for indexed or non-ignored untracked paths outside the greenfield allowlist."""
    options = []
    if files != "untracked":
        options.append("--cached")
    if files != "tracked":
        options.extend(("--others", "--exclude-standard"))
    paths = git_checked(root, "ls-files", "-z", *options, api_key_envs=api_key_envs)
    for path in _nul_paths(paths):
        name = path.casefold()
        if name.startswith(".relay/") or name in {
            "relay.toml",
            ".gitignore",
            ".gitattributes",
        }:
            continue
        if "/" not in name and name.startswith(("readme", "license")):
            continue
        return True
    return False


def _pathspecs(exclude: Iterable[str]) -> list[str]:
    return [".", *(f":(exclude,glob,icase){normalize_glob(glob)}" for glob in exclude)]


class _Exclusions:
    def __init__(self, root: Path, patterns: Iterable[str]) -> None:
        self.root = root
        self.resolved_root = root.resolve(strict=True)
        self.patterns = tuple(map(compile_glob, patterns))

    def _matches(self, path: Path) -> bool:
        relative = path.relative_to(self.root).as_posix().casefold()
        return any(pattern.fullmatch(relative) for pattern in self.patterns)

    def __call__(self, path: Path) -> bool:
        if not self.patterns:
            return False
        if self._matches(path):
            return True
        with suppress(OSError, RuntimeError):
            # Check an in-worktree alias against both spellings. An outside link
            # can be unlinked safely without accessing its target.
            resolved = path.resolve(strict=True)
            if resolved.is_relative_to(self.resolved_root):
                return self._matches(
                    self.root / resolved.relative_to(self.resolved_root)
                )
        return False


def _reject_staged_junctions(
    path: Path, pathspecs: list[str], keys: tuple[str, ...]
) -> None:
    if os.name != "nt":
        return
    candidates = _nul_paths(
        git_checked(
            path,
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            *pathspecs,
            api_key_envs=keys,
        )
    )
    root = extended_path(path.absolute())
    for name in candidates:
        try:
            entry = first_link(root, root / name.rstrip("/"))
            if is_directory_reparse(entry):
                raise GitError(f"Cannot stage a path through a junction: {name}")
        except (FileNotFoundError, NotADirectoryError):
            # A tracked path may be deleted or have a file replacing an ancestor.
            continue


def stage_builder_changes(
    path: Path, exclude: Iterable[str] = (), *, api_key_envs: Iterable[str] = ()
) -> list[str]:
    """Stage builder changes respecting Git ignore rules and Relay exclusions."""
    patterns, keys = tuple(exclude), tuple(api_key_envs)
    _require_linked_worktree(path, keys)
    pathspecs = _pathspecs(patterns)
    _reject_staged_junctions(path, pathspecs, keys)
    git_checked(path, "add", "-A", "--", *pathspecs, api_key_envs=keys)
    changes = _nul_paths(
        git_checked(
            path,
            "diff",
            "--cached",
            "--ignore-submodules=none",
            "--no-renames",
            "--name-status",
            "-z",
            "--",
            api_key_envs=keys,
        )
    )
    staged: list[str] = []
    policy = PathPolicy(path, exclude=patterns)
    for status, name in zip(changes[::2], changes[1::2], strict=True):
        try:
            inspected = policy.inspect(name, deleted=status == "D")
            if inspected.lexical != name:
                raise ValueError("Expected a normalized Git path")
        except ValueError as exc:
            raise GitError(f"Invalid staged path {name!r}: {exc}") from exc
        if inspected.excluded or inspected.hidden:
            raise GitError(f"Excluded path is staged: {name}")
        staged.append(name)
    return staged


def _commit(cwd: Path, ref: str, api_key_envs: Iterable[str]) -> str:
    return (
        git_checked(
            cwd,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{ref}^{{commit}}",
            api_key_envs=api_key_envs,
        )
        .decode("ascii")
        .strip()
    )


def tracked_tree_paths(
    cwd: Path, revision: str = "HEAD", *, api_key_envs: Iterable[str] = ()
) -> list[str]:
    """List paths in a Git tree or commit, independent of the index."""
    keys = tuple(api_key_envs)
    tree = (
        git_checked(
            cwd,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{revision}^{{tree}}",
            api_key_envs=keys,
        )
        .decode("ascii")
        .strip()
    )
    return _nul_paths(
        git_checked(
            cwd,
            "ls-tree",
            "-rz",
            "--full-tree",
            "--name-only",
            tree,
            api_key_envs=keys,
        )
    )


def read_commit_blob(
    cwd: Path, revision: str, path: str, *, api_key_envs: Iterable[str] = ()
) -> bytes:
    """Read an ordinary file from a commit without looking at checkout contents."""
    keys = tuple(api_key_envs)
    name = normalize_path(path)
    commit = _commit(cwd, revision, keys)
    entries = git_checked(
        cwd,
        "--literal-pathspecs",
        "ls-tree",
        "-z",
        "--full-tree",
        commit,
        "--",
        name,
        api_key_envs=keys,
    )
    for entry in entries.split(b"\0"):
        info, _, entry_path = entry.partition(b"\t")
        if info.startswith((b"100644 blob ", b"100755 blob ")) and name == os.fsdecode(
            entry_path
        ):
            return git_checked(
                cwd,
                "show",
                "--no-textconv",
                f"{commit}:{name}",
                "--",
                api_key_envs=keys,
            )
    raise FileNotFoundError(f"No regular file {name!r} at {revision}")


def changed_paths(
    cwd: Path, before: str, after: str, *, api_key_envs: Iterable[str] = ()
) -> list[str]:
    """List paths changed between commits, including both sides of renames."""
    keys = tuple(api_key_envs)
    return _nul_paths(
        git_checked(
            cwd,
            "diff",
            "--ignore-submodules=none",
            "--no-ext-diff",
            "--no-renames",
            "--name-only",
            "-z",
            _commit(cwd, before, keys),
            _commit(cwd, after, keys),
            "--",
            api_key_envs=keys,
        )
    )


def tracked_checkout_changes(
    cwd: Path, *, api_key_envs: Iterable[str] = ()
) -> set[str]:
    """List staged and unstaged changes in a checkout with a committed HEAD."""
    keys = tuple(api_key_envs)
    changed: set[str] = set()
    for compared in (("--cached", "HEAD"), ()):
        changed.update(
            _nul_paths(
                git_checked(
                    cwd,
                    "diff",
                    "--ignore-submodules=none",
                    "--no-ext-diff",
                    "--no-renames",
                    "--name-only",
                    "-z",
                    *compared,
                    "--",
                    api_key_envs=keys,
                )
            )
        )
    return changed


def worktree_changes(
    cwd: Path, exclude: Iterable[str] = (), *, api_key_envs: Iterable[str] = ()
) -> list[str]:
    """List tracked edits and all untracked entries outside worktree exclusions."""
    patterns, keys = tuple(exclude), tuple(api_key_envs)
    changed = tracked_checkout_changes(cwd, api_key_envs=keys)
    untracked = _nul_paths(
        git_checked(
            cwd,
            "ls-files",
            "--others",
            "-z",
            "--",
            *_pathspecs(patterns),
            api_key_envs=keys,
        )
    )
    root = extended_path(cwd.absolute())
    excluded = _Exclusions(root, patterns)
    for name in untracked:
        name = name.rstrip("/")
        if not excluded(root / name):
            changed.add(name)
    return sorted(changed)


def _require_linked_worktree(path: Path, keys: tuple[str, ...]) -> None:
    root = extended_path(path.absolute())
    if root.is_dir() and not is_link(root) and (root / ".git").is_file():
        common = git_checked(
            path,
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "commondir",
            api_key_envs=keys,
        ).removesuffix(b"\n")
        if extended_path(Path(os.fsdecode(common))).is_file():
            return
    raise GitError(f"Expected the root of a linked worktree: {path}")


def commit_tree(
    cwd: Path, parent: str, tree: str, message: str, *, api_key_envs: Iterable[str] = ()
) -> str:
    """Create a commit with a generated message and no worktree commit hooks."""
    with TemporaryDirectory(prefix="relay-commit-") as directory:
        path = Path(directory) / "message"
        path.write_bytes(message.encode("utf-8"))
        return (
            git_checked(
                cwd,
                "-c",
                "i18n.commitEncoding=UTF-8",
                "commit-tree",
                tree,
                "-p",
                parent,
                "--no-gpg-sign",
                "-F",
                str(path),
                api_key_envs=api_key_envs,
            )
            .decode("ascii")
            .strip()
        )


def commit_staged_changes(
    cwd: Path, message: str, *, api_key_envs: Iterable[str] = ()
) -> str:
    """Commit the index on its Relay attempt branch, returning the current commit if clean."""
    keys = tuple(api_key_envs)
    ref = _attempt_ref(cwd, keys)
    parent = _commit(cwd, ref, keys)
    if not _index_changed(cwd, keys, parent):
        return parent
    tree = git_checked(cwd, "write-tree", api_key_envs=keys).decode("ascii").strip()
    commit = commit_tree(cwd, parent, tree, message, api_key_envs=keys)
    git_checked(cwd, "update-ref", "--no-deref", ref, commit, parent, api_key_envs=keys)
    return commit


def _attempt_ref(cwd: Path, keys: tuple[str, ...]) -> str:
    _require_linked_worktree(cwd, keys)
    branch = f"relay/{cwd.parent.name}/{cwd.name}"
    ref = f"refs/heads/{branch}"
    head = git(
        cwd, "symbolic-ref", "--quiet", "--no-recurse", "HEAD", api_key_envs=keys
    )
    if (
        not _ATTEMPT_BRANCH.fullmatch(branch)
        or head.returncode
        or os.fsdecode(head.stdout.removesuffix(b"\n")) != ref
    ):
        raise GitError(f"Expected the Relay attempt branch {branch} at {cwd}")
    return ref


def _index_changed(cwd: Path, keys: tuple[str, ...], revision: str = "HEAD") -> bool:
    result = git(
        cwd,
        "diff",
        "--cached",
        "--ignore-submodules=none",
        "--quiet",
        revision,
        "--",
        api_key_envs=keys,
    )
    if result.returncode == 1:
        return True
    _checked(result)
    return False


def stage_verified_tests(worktree: Worktree, test_bytes: Mapping[str, bytes]) -> str:
    """Stage and commit the in-memory approved test bytes on an attempt branch."""
    cwd, keys = worktree.path, worktree.api_key_envs
    _attempt_ref(cwd, keys)
    stage_test_bytes(worktree, test_bytes)
    return commit_staged_changes(cwd, "Relay: stage approved tests", api_key_envs=keys)


def stage_test_bytes(worktree: Worktree, test_bytes: Mapping[str, bytes]) -> None:
    """Stage in-memory test bytes by literal path, even when ignored by Git."""
    cwd, keys = worktree.path, worktree.api_key_envs
    _require_linked_worktree(cwd, keys)
    if _index_changed(cwd, keys):
        raise GitError("Expected a clean index before staging approved tests")
    policy = PathPolicy(cwd)
    root = extended_path(policy.root)
    for name, data in test_bytes.items():
        inspected = policy.inspect(name)
        if (
            inspected.hidden
            or inspected.lexical != name
            or not is_test_argument_path(name)
        ):
            raise GitError(f"Unsafe approved test path: {name!r}")
        target = root / name
        mode = None
        try:
            link = first_link(root, target)
        except FileNotFoundError:
            pass
        else:
            if link != target or is_link(target):
                raise GitError(f"Approved test path uses a link: {name!r}")
            info = target.stat()
            if not S_ISREG(info.st_mode):
                raise GitError(f"Approved test path is not a file: {name!r}")
            mode = S_IMODE(info.st_mode)
        atomic_write_bytes(target, data, mode=mode)
        git_checked(
            cwd, "--literal-pathspecs", "add", "-f", "--", name, api_key_envs=keys
        )


def _remove_checkout_obstructions(
    path: Path, commits: Iterable[str], keys: tuple[str, ...]
) -> None:
    root = extended_path(path.absolute())
    names = set(
        _nul_paths(git_checked(path, "ls-files", "--cached", "-z", api_key_envs=keys))
    )
    for commit in commits:
        names.update(
            _nul_paths(
                git_checked(
                    path,
                    "ls-tree",
                    "-rz",
                    "--full-tree",
                    "--name-only",
                    commit,
                    api_key_envs=keys,
                )
            )
        )
    for name in sorted(names):
        candidate = root / name
        try:
            entry = first_link(root, candidate)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if entry != candidate or is_directory_reparse(entry):
            remove_tree(entry)


def prepare_worktree_checkout(
    path: Path, *target_refs: str, api_key_envs: Iterable[str] = ()
) -> None:
    """Remove links obstructing tracked paths before Git writes a candidate tree."""
    keys = tuple(api_key_envs)
    _require_linked_worktree(path, keys)
    _remove_checkout_obstructions(
        path, (_commit(path, ref, keys) for ref in target_refs), keys
    )


def reset_worktree(
    path: Path,
    target_ref: str,
    exclude: Iterable[str] = (),
    *,
    detach: bool = False,
    api_key_envs: Iterable[str] = (),
) -> None:
    """Reset tracked state and remove untracked files outside configured exclusions."""
    patterns, keys = tuple(exclude), tuple(api_key_envs)
    _require_linked_worktree(path, keys)
    target = _commit(path, target_ref, keys)
    _remove_checkout_obstructions(path, (target,), keys)
    if detach:
        git_checked(path, "update-ref", "--no-deref", "HEAD", target, api_key_envs=keys)
    git_checked(path, "reset", "--hard", target, api_key_envs=keys)
    untracked = _nul_paths(
        git_checked(
            path,
            "ls-files",
            "--others",
            "-z",
            "--",
            *_pathspecs(patterns),
            api_key_envs=keys,
        )
    )
    root = extended_path(path.absolute())
    excluded = _Exclusions(root, patterns)
    for name in untracked:
        candidate = root / name.rstrip("/")
        if excluded(candidate):
            continue
        try:
            entry = first_link(root, candidate)
        except FileNotFoundError:
            continue
        if excluded(entry):
            continue
        if entry.is_dir() and not is_link(entry):
            clean_tree(entry, excluded, remove_contents=True)
        else:
            remove_tree(entry)

    clean_tree(
        root,
        lambda entry: entry.name.casefold() == ".git" or excluded(entry),
        remove_junctions=True,
    )


def _validate_external_root(repo: Path, root: Path) -> None:
    if root != root.resolve() or root.is_relative_to(repo) or repo.is_relative_to(root):
        raise ValueError(
            f"Worktree root must be a resolved path outside {repo}: {root}"
        )


def _validate_owned_path(repo: Path, root: Path, path: Path) -> None:
    _validate_external_root(repo, root)
    if (
        path.parent.parent != root
        or not _RUN_ID.fullmatch(path.parent.name)
        or path.parent.resolve() != path.parent
    ):
        raise ValueError(f"Worktree path is outside its managed run directory: {path}")


def _sync_hash(path: Path, patterns: Iterable[str]) -> bytes:
    compiled = tuple(map(compile_glob, patterns))
    digest = hashlib.sha256()
    if not compiled:
        return digest.digest()
    root = extended_path(path)
    resolved_root = root.resolve(strict=True)
    selected: list[tuple[str, Path]] = []
    for directory, dirs, files in walk_directories(root):
        dirs[:] = [name for name in dirs if name.casefold() != ".git"]
        for filename in files:
            candidate = directory / filename
            name = candidate.relative_to(root).as_posix()
            if filename.casefold() == ".git" or not any(
                pattern.fullmatch(name.casefold()) for pattern in compiled
            ):
                continue
            if is_link(candidate):
                try:
                    candidate = candidate.resolve(strict=True)
                    parts = candidate.relative_to(resolved_root).parts
                except (FileNotFoundError, RuntimeError, ValueError):
                    continue
                if any(part.casefold() == ".git" for part in parts):
                    continue
            if candidate.is_file():
                selected.append((name, candidate))
    for name, candidate in sorted(selected):
        encoded = os.fsencode(name)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        with candidate.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.digest()


@dataclass(slots=True)
class Worktree:
    """A Relay worktree and its successful sync fingerprint for this session."""

    repo: Path
    root: Path
    path: Path
    branch: str | None
    config: WorktreeConfig
    api_key_envs: tuple[str, ...] = ()
    _synced_hash: bytes | None = field(init=False, default=None, repr=False)
    _identity: tuple[int, int] | None = field(init=False, default=None, repr=False)

    @classmethod
    def create(
        cls,
        repo: Path,
        config: WorktreeConfig,
        run_id: str,
        name: str,
        start_ref: str,
        *,
        attempt: bool = False,
        api_key_envs: Iterable[str] = (),
        log_path: Path | None = None,
    ) -> Self:
        repo = repo.resolve(strict=True)
        root = config.resolved_root(repo)
        if not _RUN_ID.fullmatch(run_id) or normalize_path(name) != name or "/" in name:
            raise ValueError(f"Invalid Relay worktree name: {run_id}/{name}")
        path = root / run_id / name
        _validate_owned_path(repo, root, path)
        if extended_path(path).exists(follow_symlinks=False):
            raise GitError(f"Worktree path already exists: {path}")
        keys = tuple(api_key_envs)
        branch = None
        flags = ["--detach"]
        if attempt:
            branch = validate_branch_name(f"relay/{run_id}/{name}")
            if not _ATTEMPT_BRANCH.fullmatch(branch):
                raise ValueError(f"Invalid Relay attempt branch: {branch}")
            flags = ["-b", branch]
        commit = _commit(repo, start_ref, keys)
        extended_path(path.parent).mkdir(parents=True, exist_ok=True)
        worktree = cls(repo, root, path, branch, config, keys)
        # Materialize via reset so only the configured bootstrap runs setup.
        git_checked(
            repo,
            "worktree",
            "add",
            "--no-checkout",
            *flags,
            "--",
            str(path),
            commit,
            api_key_envs=keys,
        )
        try:
            worktree._identity = _directory_identity(extended_path(path))
            git_checked(path, "reset", "--hard", commit, api_key_envs=keys)
            try:
                worktree._run_setup("bootstrap", log_path)
            except OSError as exc:
                raise SetupError("bootstrap", "setup_failed", (), str(exc)) from exc
        except BaseException as exc:
            for warning in worktree.teardown():
                exc.add_note(warning.detail)
            raise
        return worktree

    def _run_setup(
        self, stage: Literal["bootstrap", "sync"], log_path: Path | None
    ) -> None:
        commands = self.config.bootstrap if stage == "bootstrap" else self.config.sync
        if not commands:
            return
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") if log_path is not None else nullcontext() as log:
            for command in commands:
                argv = tuple(command)
                try:
                    result = run_command(
                        argv,
                        cwd=self.path,
                        timeout_seconds=self.config.setup_timeout_seconds,
                        path_prepend=self.config.path_prepend
                        if stage == "sync"
                        else (),
                        api_key_envs=self.api_key_envs,
                        binary=True,
                    )
                except FileNotFoundError as exc:
                    raise SetupError(
                        stage, "command_not_found", argv, str(exc)
                    ) from exc
                except TimeoutExpired as exc:
                    output = exc.output or b""
                    if log is not None:
                        log.write(output)
                    detail = output.decode(errors="replace")
                    raise SetupError(
                        stage, "setup_failed", argv, f"{exc}\n{detail}"
                    ) from exc
                except (OSError, ValueError) as exc:
                    raise SetupError(stage, "setup_failed", argv, str(exc)) from exc
                if log is not None:
                    log.write(result.stdout)
                if result.returncode:
                    raise SetupError(
                        stage,
                        "setup_failed",
                        argv,
                        result.stdout.decode(errors="replace"),
                        result.returncode,
                    )

    def sync(self, log_path: Path | None = None) -> bool:
        """Run due sync commands, keeping the last fingerprint only after success."""
        if not self.config.sync:
            return False
        try:
            current = _sync_hash(self.path, self.config.resync_on)
            if self._synced_hash == current:
                return False
            self._synced_hash = None
            self._run_setup("sync", log_path)
            self._synced_hash = _sync_hash(self.path, self.config.resync_on)
        except OSError as exc:
            raise SetupError("sync", "setup_failed", (), str(exc)) from exc
        return True

    def stage(self) -> list[str]:
        return stage_builder_changes(
            self.path, self.config.exclude, api_key_envs=self.api_key_envs
        )

    def reset(self, target_ref: str) -> None:
        reset_worktree(
            self.path, target_ref, self.config.exclude, api_key_envs=self.api_key_envs
        )

    def teardown(self) -> list[CleanupWarning]:
        return _teardown_worktree(
            self.repo,
            self.root,
            self.path,
            self.branch,
            self.api_key_envs,
            self._identity,
        )


@dataclass(frozen=True, slots=True)
class CleanupWarning:
    detail: str
    code: Literal["worktree_leak"] = "worktree_leak"


def _delete_branch(repo: Path, branch: str, keys: tuple[str, ...]) -> None:
    existing = git(
        repo,
        "show-ref",
        "--verify",
        "--quiet",
        f"refs/heads/{branch}",
        api_key_envs=keys,
    )
    if existing.returncode != 1:
        _checked(existing)
        git_checked(repo, "branch", "-D", "--", branch, api_key_envs=keys)


def _trash_directory(root: Path) -> Path:
    trash = extended_path(root / "_trash")
    if trash.exists(follow_symlinks=False) and (is_link(trash) or not trash.is_dir()):
        raise ValueError(f"Invalid Relay trash directory: {trash}")
    return trash


def _directory_identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    return info.st_dev, info.st_ino


def _remove_worktree(repo: Path, root: Path, path: Path, keys: tuple[str, ...]) -> None:
    entry = extended_path(path)
    for retry in range(6):
        if not entry.exists(follow_symlinks=False) or is_link(entry):
            break
        try:
            result = git(
                repo,
                "worktree",
                "remove",
                "--force",
                "--",
                str(path),
                api_key_envs=keys,
            )
        except _CLEANUP_ERRORS:
            break
        if result.returncode == 0:
            return
        if retry < 5:
            time.sleep(0.2 * 2**retry)
    try:
        remove_tree(entry)
    except OSError:
        trash = _trash_directory(root)
        trash.mkdir(parents=True, exist_ok=True)
        entry.rename(trash / f"{path.name}-{uuid4().hex}")
    # A lock on this owned worktree can prevent pruning an absent directory.
    with suppress(*_CLEANUP_ERRORS):
        git(repo, "worktree", "unlock", "--", str(path), api_key_envs=keys)
    git_checked(repo, "worktree", "prune", "--expire", "now", api_key_envs=keys)


def teardown_worktree(
    repo: Path,
    root: Path,
    path: Path,
    *,
    branch: str | None = None,
    api_key_envs: Iterable[str] = (),
) -> list[CleanupWarning]:
    """Remove a managed worktree or relocate it to trash for a later sweep."""
    return _teardown_worktree(repo, root, path, branch, api_key_envs, None)


def _teardown_worktree(
    repo: Path,
    root: Path,
    path: Path,
    branch: str | None,
    api_key_envs: Iterable[str],
    identity: tuple[int, int] | None,
) -> list[CleanupWarning]:
    try:
        keys = tuple(api_key_envs)
        _validate_owned_path(repo.resolve(), root, path)
        if branch is not None and (
            not _ATTEMPT_BRANCH.fullmatch(branch)
            or branch != f"relay/{path.parent.name}/{path.name}"
        ):
            raise ValueError(f"Branch does not own this attempt worktree: {branch}")
        entry = extended_path(path)
        if entry.exists(follow_symlinks=False) and (
            (identity is None or _directory_identity(entry) != identity)
            and path not in registered_worktrees(repo, api_key_envs=keys)
        ):
            raise ValueError(f"No Git worktree is registered at {path}")
        _remove_worktree(repo, root, path, keys)
        if branch is not None:
            _delete_branch(repo, branch, keys)
    except _CLEANUP_ERRORS as exc:
        return [CleanupWarning(f"Could not tear down worktree {path}: {exc}")]
    return []


def sweep_worktrees(
    repo: Path,
    root: Path,
    *,
    owned_branches: Iterable[str] = (),
    integration_branch: str = "relay/integration",
    current_integration_branch: str | None = None,
    api_key_envs: Iterable[str] = (),
) -> list[CleanupWarning]:
    """Sweep trash and remove only abandoned branches in Relay's attempt namespace."""
    warnings: list[CleanupWarning] = []
    keys = tuple(api_key_envs)
    try:
        _validate_external_root(repo.resolve(), root)
        trash = _trash_directory(root)
        if trash.is_dir():
            for entry in trash.iterdir():
                try:
                    remove_tree(entry)
                except OSError as exc:
                    warnings.append(
                        CleanupWarning(f"Could not empty trash entry {entry}: {exc}")
                    )
    except _CLEANUP_ERRORS as exc:
        warnings.append(
            CleanupWarning(f"Could not sweep worktree trash in {root}: {exc}")
        )
    try:
        git_checked(repo, "worktree", "prune", "--expire", "now", api_key_envs=keys)
        protected = set(owned_branches) | {integration_branch}
        if current_integration_branch is not None:
            protected.add(current_integration_branch)
        protected.update(
            branch
            for branch in registered_worktrees(repo, api_key_envs=keys).values()
            if branch is not None
        )
        branches = git_checked(
            repo,
            "for-each-ref",
            "--format=%(refname:strip=2)",
            "refs/heads/relay/",
            api_key_envs=keys,
        )
        if os.name == "nt":
            protected = {branch.casefold() for branch in protected}
        for branch in map(os.fsdecode, branches.splitlines()):
            comparison = branch.casefold() if os.name == "nt" else branch
            if _ATTEMPT_BRANCH.fullmatch(branch) and comparison not in protected:
                try:
                    _delete_branch(repo, branch, keys)
                except _CLEANUP_ERRORS as exc:
                    warnings.append(
                        CleanupWarning(
                            f"Could not delete attempt branch {branch}: {exc}"
                        )
                    )
    except _CLEANUP_ERRORS as exc:
        warnings.append(
            CleanupWarning(f"Could not sweep attempt branches in {repo}: {exc}")
        )
    return warnings
