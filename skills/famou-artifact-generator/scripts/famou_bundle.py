#!/usr/bin/env python3
"""famou_bundle - fixed layer for Famou codebase (multi-file) evolution.

Standard library only. Copy this file unchanged into the experiment directory.
It is the command-line tool that prepares an experiment (run with --help) and
the library that evaluator.py imports.

Famou evolves exactly one text file. To evolve several files of a repository,
the chosen core files are packed into one "bundle", which is used as init.py.
A bundle is a valid Python file that is never run:

    FILES = {}

    FILES["src/solver.cpp"] = r'''
    <complete content of that file>
    '''

    FILES["include/solver.h"] = r'''
    <complete content of that file>
    '''

Every candidate must carry exactly the files of init.py. The evaluator writes
them into a private copy of the repository and builds and scores it there.

    famou_repo.json        repo_root, files (the core files), copy_exclude, max_chars
    .famou/backup/         copy of the repository taken once by `pack`: the baseline
    .famou/work/<slot>/    copy of the backup in which candidates are built
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import difflib
import errno
import fnmatch
import io
import json
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import tokenize
import uuid
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

MANIFEST_NAME = "famou_repo.json"
# Characters of file content that init.py may hold: the one rule about which files can be chosen.
# Every candidate rewrites all of it, so the default is sized for a model that can output about
# 64k tokens and leaves room for candidates to grow. A 128k model can take 200000.
DEFAULT_MAX_CHARS = 100000
DEFAULT_COPY_EXCLUDE = [".git"]


class BundleError(Exception):
    """A candidate or setup problem. The message is safe to return as error_info."""


# --------------------------------------------------------------------------- text


def _canon(text: str) -> str:
    """Canonical file text: LF newlines, no trailing blank lines, one final newline."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n" if lines else ""


def _count_lines(text: str) -> int:
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- bundle

_SYNTAX_HINT = (
    "Either the output was cut off before a closing triple quote, or the content of a file contains the "
    "triple quote that closes its own string."
)


@dataclass
class Bundle:
    files: Dict[str, str] = field(default_factory=dict)  # path -> canonical text, in bundle order
    duplicates: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)  # why the text is not a well-formed bundle

    @property
    def lines(self) -> int:
        return sum(_count_lines(text) for text in self.files.values())


def _escapes_interpreted(literal: str) -> bool:
    """True if a string literal is not raw yet has backslashes, so Python would rewrite its content."""
    try:
        for token in tokenize.generate_tokens(io.StringIO(literal).readline):
            if token.type == tokenize.STRING:
                prefix = re.match(r"[A-Za-z]*", token.string).group(0).lower()
                if "r" not in prefix and "\\" in token.string:
                    return True
    except (tokenize.TokenError, SyntaxError):
        return True
    return False


def parse(text: str) -> Bundle:
    """Read bundle text with Python's own parser. Nothing in it is executed. Never raises.

    A bundle is a Python file made of `FILES = {}` and one
    `FILES["path"] = r'''<content>'''` assignment per file. The dict-literal
    form `FILES = {"path": r'''...'''}` is read too. Any other statement is an
    error: it usually means a file's content closed its string early, and
    accepting it would silently shorten that file. validate() judges the result.
    """
    bundle = Bundle()
    source = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except SyntaxError as exc:
        bundle.errors.append("not valid Python (line %s: %s). %s" % (exc.lineno, exc.msg, _SYNTAX_HINT))
        return bundle
    except (ValueError, RecursionError, MemoryError) as exc:
        bundle.errors.append("not valid Python (%s)" % exc)
        return bundle

    def entry(key, value) -> None:
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            bundle.errors.append("line %d: a FILES key must be a path written as a string literal" % value.lineno)
            return
        rel = key.value
        if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
            bundle.errors.append('FILES["%s"]: the value must be one string literal holding the whole file' % rel)
            return
        if _escapes_interpreted(ast.get_source_segment(source, value) or ""):
            bundle.errors.append(
                "FILES[\"%s\"]: must be a raw string, r''' ... ''', because its content contains backslashes" % rel
            )
            return
        if rel in bundle.files:
            bundle.duplicates.append(rel)
        content = value.value
        # The content starts on the line after the opening quotes.
        bundle.files[rel] = _canon(content[1:] if content.startswith("\n") else content)

    for index, node in enumerate(tree.body):
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        whole_dict = isinstance(target, ast.Name) and target.id == "FILES"
        if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id == "FILES":
            key = target.slice
            entry(key.value if type(key).__name__ == "Index" else key, value)  # Index: Python 3.8
        elif whole_dict and isinstance(value, ast.Dict):
            for key, item in zip(value.keys, value.values):
                entry(key, item)
        elif whole_dict and isinstance(value, ast.Call) and getattr(value.func, "id", "") == "dict" and not (
            value.args or value.keywords
        ):
            pass
        elif isinstance(node, ast.Pass):
            pass
        elif index == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            pass  # a module docstring
        else:
            bundle.errors.append(
                "line %d: only FILES[\"<path>\"] = r''' ... ''' assignments may appear outside the strings"
                % node.lineno
            )
    return bundle


def _quote_for(body: str) -> Optional[str]:
    return next((quote for quote in ("'''", '"""') if quote not in body), None)


def render_bundle(files: Dict[str, str]) -> str:
    """Bundle text for the given {path: content}: one raw triple-quoted string per file."""
    out = ["FILES = {}\n"]
    for rel, text in files.items():
        body = _canon(text)
        quote = _quote_for(body)
        if quote is None:
            raise BundleError("%s: contains both ''' and \"\"\", so it cannot be carried as one raw string" % rel)
        out.append("FILES[%s] = r%s\n%s%s\n" % (json.dumps(rel, ensure_ascii=False), quote, body, quote))
    return "\n".join(out)


# --------------------------------------------------------------------------- manifest


def _bad_path(rel) -> Optional[str]:
    if not isinstance(rel, str) or not rel or rel != rel.strip():
        return "empty or padded path"
    if "\\" in rel or any(ord(c) < 32 for c in rel):
        return "use forward slashes and no control characters"
    if rel.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", rel):
        return "must be relative to the repository root"
    if posixpath.normpath(rel) != rel or ".." in rel.split("/"):
        return "must be a plain path without '.', '..', doubled or trailing slashes"
    return None


def _excluded(rel: str, patterns: Sequence[str]) -> bool:
    """gitignore-like: a pattern without '/' matches a name at any depth, otherwise a path from the root."""
    name = rel.rsplit("/", 1)[-1]
    for pattern in patterns:
        p = pattern.strip().strip("/")
        if fnmatch.fnmatchcase(rel, p) or ("/" not in p and fnmatch.fnmatchcase(name, p)):
            return True
    return False


@dataclass
class Manifest:
    exp_dir: Path
    repo_root: Path
    files: List[str]
    copy_exclude: List[str]
    copy_paths: List[str]
    max_chars: int
    raw: dict

    @property
    def backup_dir(self) -> Path:
        return self.exp_dir / ".famou" / "backup"

    @property
    def work_root(self) -> Path:
        return self.exp_dir / ".famou" / "work"

    def save(self) -> None:
        text = json.dumps(self.raw, indent=2, ensure_ascii=False) + "\n"
        (self.exp_dir / MANIFEST_NAME).write_text(text, encoding="utf-8")


def load_manifest(exp_dir=None) -> Manifest:
    """Load famou_repo.json from the experiment directory (default: next to this file)."""
    exp = Path(exp_dir or Path(__file__).resolve().parent).resolve()
    path = exp / MANIFEST_NAME

    def bad(message: str) -> BundleError:
        return BundleError("%s: %s" % (path, message))

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise BundleError("%s not found in %s" % (MANIFEST_NAME, exp))
    except ValueError as exc:
        raise bad("not valid JSON: %s" % exc)
    if not isinstance(raw, dict):
        raise bad("must contain a JSON object")

    repo = raw.get("repo_root")
    if not isinstance(repo, str) or not os.path.isabs(repo):
        raise bad("'repo_root' must be an absolute path")
    exclude = raw.get("copy_exclude", DEFAULT_COPY_EXCLUDE)
    if not isinstance(exclude, list) or not all(isinstance(p, str) and p.strip("/ ") for p in exclude):
        raise bad("'copy_exclude' must be a list of names or paths")
    copy_paths = raw.get("copy_paths", [])
    if not isinstance(copy_paths, list) or not all(isinstance(p, str) and p.strip("/ ") for p in copy_paths):
        raise bad("'copy_paths' must be a list of names or paths")
    files = raw.get("files")
    if not isinstance(files, list) or not files:
        raise bad("'files' must list the core files to evolve")
    for rel in files:
        problem = _bad_path(rel)
        if problem:
            raise bad("'files' entry '%s': %s" % (rel, problem))
        if files.count(rel) > 1:
            raise bad("'files' lists %s more than once" % rel)
        parts = rel.split("/")
        if any(_excluded("/".join(parts[: i + 1]), exclude) for i in range(len(parts))):
            raise bad("%s is excluded from the backup by copy_exclude" % rel)
    max_chars = raw.get("max_chars", DEFAULT_MAX_CHARS)
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
        raise bad("'max_chars' must be a positive whole number")
    return Manifest(exp, Path(repo), list(files), list(exclude), list(copy_paths), max_chars, raw)


# --------------------------------------------------------------------------- files


def read_files(root: Path, files: Sequence[str]) -> Dict[str, bytes]:
    """Read the listed files under root, refusing anything that is not a plain file inside it."""
    real_root = os.path.realpath(str(root))
    out: Dict[str, bytes] = {}
    for rel in files:
        path = root / rel
        if not path.is_file():
            raise BundleError("%s: not a file in %s" % (rel, root))
        if os.path.realpath(str(path)) != os.path.join(real_root, *rel.split("/")):
            raise BundleError("%s: is, or is reached through, a symbolic link" % rel)
        out[rel] = path.read_bytes()
    return out


def check_files(files: Dict[str, bytes], max_chars: int = DEFAULT_MAX_CHARS) -> List[str]:
    """Everything that stops these files from being packed into one bundle.

    Size is the only rule about which files may be chosen: together they must
    fit in max_chars. The other problems are content the format cannot carry.
    """
    problems: List[str] = []
    total = 0
    for rel, data in files.items():
        if b"\x00" in data:
            problems.append("%s: binary content" % rel)
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            problems.append("%s: not valid UTF-8" % rel)
            continue
        total += len(text)
        if text.startswith("﻿"):
            problems.append("%s: starts with a UTF-8 BOM" % rel)
        if "\r" in text:
            problems.append("%s: has CR or CRLF line endings; convert to LF" % rel)
        if "```" in text:
            problems.append("%s: contains three consecutive backticks, which cut a candidate short" % rel)
        if _quote_for(text) is None:
            problems.append("%s: contains both ''' and \"\"\", so it cannot be carried as one raw string" % rel)
        if "EVOLVE-BLOCK-START" in text or "EVOLVE-BLOCK-END" in text:
            problems.append("%s: contains EVOLVE-BLOCK markers, which the platform treats specially" % rel)
    if not files:
        problems.append("no files chosen")
    if total > max_chars:
        problems.append(
            "%d characters in total, more than max_chars=%d: every candidate rewrites all files, so choose "
            "fewer or smaller files" % (total, max_chars)
        )
    return problems


def _size_table(files: Dict[str, bytes], max_chars: int) -> str:
    texts = {rel: _decode(data) for rel, data in files.items()}
    total = sum(len(text) for text in texts.values())
    out = [
        "Core files: %d files, %d characters (limit %d; about %d tokens per candidate)"
        % (len(texts), total, max_chars, (total + 2) // 3)
    ]
    width = max([len(rel) for rel in texts] + [4])
    out.extend("  %-*s %7d characters %6d lines" % (width, rel, len(text), _count_lines(text)) for rel, text in texts.items())
    return "\n".join(out)


def _rmtree(path: Path) -> None:
    def retry(func, target, _exc):
        with contextlib.suppress(OSError):
            os.chmod(os.path.dirname(target), stat.S_IRWXU)
            os.chmod(target, stat.S_IRWXU)
            func(target)

    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(str(path), onexc=retry)
        else:
            shutil.rmtree(str(path), onerror=retry)
    if path.exists():
        raise BundleError("could not remove %s" % path)


def _copy_tree(src: Path, dst: Path, exclude: Sequence[str] = (), skip: Optional[Path] = None) -> None:
    top = str(src)
    skip_real = os.path.realpath(str(skip)) if skip else None

    def ignore(directory: str, names: List[str]) -> set:
        rel_dir = os.path.relpath(directory, top).replace(os.sep, "/")
        prefix = "" if rel_dir == "." else rel_dir + "/"
        return {
            name
            for name in names
            if _excluded(prefix + name, exclude)
            or (skip_real and os.path.realpath(os.path.join(directory, name)) == skip_real)
        }

    def copy(source: str, target: str) -> None:
        if stat.S_ISREG(os.lstat(source).st_mode):  # skip sockets, fifos, devices
            shutil.copy2(source, target)

    try:
        shutil.copytree(top, str(dst), symlinks=True, ignore=ignore, copy_function=copy)
    except shutil.Error as exc:
        raise BundleError("could not copy %s: %s" % (src, str(exc)[:500]))


# --------------------------------------------------------------------------- backup and baseline


def _git_state(repo: Path) -> dict:
    def git(*args: str) -> Optional[str]:
        try:
            env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")  # read-only: do not refresh .git/index
            done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60, env=env)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    commit = git("rev-parse", "HEAD")
    dirty = None if commit is None else bool(git("status", "--porcelain", "--untracked-files=no"))
    return {"commit": commit, "dirty": dirty, "taken_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def _set_readonly_tree(root: Path) -> None:
    """Strip write bits from regular files in backup_dir so hardlinks cannot mutate the baseline."""
    for dirpath, _dirnames, names in os.walk(str(root)):
        for name in names:
            target = os.path.join(dirpath, name)
            try:
                st = os.lstat(target)
                if stat.S_ISREG(st.st_mode):
                    os.chmod(target, stat.S_IMODE(st.st_mode) & ~0o222)
            except OSError:
                pass


def backup(manifest: Manifest, refresh: bool = False) -> bool:
    """Copy the repository to .famou/backup, once. Returns True if a copy was made.

    This is the only time the repository is read. It is never written.
    """
    if manifest.backup_dir.is_dir() and not refresh:
        return False
    if not manifest.repo_root.is_dir():
        raise BundleError("repo_root is not a directory: %s" % manifest.repo_root)
    manifest.backup_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = manifest.backup_dir.with_name("backup.tmp")
    _rmtree(staging)
    _copy_tree(manifest.repo_root, staging, manifest.copy_exclude, skip=manifest.exp_dir)
    _set_readonly_tree(staging)
    _rmtree(manifest.backup_dir)
    os.replace(str(staging), str(manifest.backup_dir))
    manifest.raw["baseline"] = _git_state(manifest.repo_root)
    manifest.save()
    return True


def load_baseline(manifest: Manifest) -> Dict[str, bytes]:
    """Baseline content of the core files, read from the backup."""
    if not manifest.backup_dir.is_dir():
        raise BundleError("no backup of the repository in %s; run: python3 famou_bundle.py pack" % manifest.exp_dir)
    return read_files(manifest.backup_dir, manifest.files)


def pack(manifest: Manifest, refresh: bool = False) -> str:
    """Back up the repository if needed and return the baseline bundle (the text of init.py)."""
    fresh = refresh or not manifest.backup_dir.is_dir()
    source = manifest.repo_root if fresh else manifest.backup_dir
    problems = check_files(read_files(source, manifest.files), manifest.max_chars)
    if problems:
        raise BundleError("cannot pack:\n  " + "\n  ".join(problems))
    backup(manifest, refresh)
    _rmtree(manifest.work_root)  # working copies may hold an older baseline or file list
    baseline = load_baseline(manifest)
    text = render_bundle({rel: _decode(baseline[rel]) for rel in manifest.files})
    bundle = parse(text)
    validate(bundle, manifest)
    if changed_files(bundle, baseline):
        raise BundleError("internal error: the baseline does not survive a pack/parse round trip")
    return text


# --------------------------------------------------------------------------- check


def validate(bundle: Bundle, manifest: Manifest) -> None:
    """Raise BundleError unless the bundle is well formed and carries exactly the files of init.py.

    Messages are written for the LLM, which sees them as error_info. A
    candidate's size is not limited here: max_chars governs which files are
    chosen, and a candidate too long for the model arrives cut off, which the
    parser reports.
    """
    errors = list(bundle.errors[:5])
    errors.extend("%s: assigned more than once" % rel for rel in bundle.duplicates)
    if not bundle.errors:  # after a parse error the file list is incomplete anyway
        missing = [rel for rel in manifest.files if rel not in bundle.files]
        if missing:
            errors.append("missing: %s" % ", ".join(missing))
    extra = [rel for rel in bundle.files if rel not in manifest.files]
    if extra:
        errors.append("not part of init.py: %s" % ", ".join(extra[:8]))
    if not errors and manifest.backup_dir.is_dir():
        absent = [rel for rel in manifest.files if not (manifest.backup_dir / rel).is_file()]
        if absent:
            errors.append("missing from repository backup: %s" % ", ".join(absent[:8]))
    if errors:
        raise BundleError(
            "invalid bundle: %s. A bundle is `FILES = {}` followed by one FILES[\"<path>\"] = r''' <complete "
            "file> ''' assignment for each of exactly these files: %s."
            % ("; ".join(error.rstrip(".") for error in errors), ", ".join(manifest.files))
        )


def changed_files(bundle: Bundle, baseline: Dict[str, bytes]) -> Dict[str, str]:
    """Files whose content differs from the baseline, as {path: "+added/-removed"}."""
    out: Dict[str, str] = {}
    for rel, data in baseline.items():
        old, new = _canon(_decode(data)), bundle.files[rel]
        if old == new:
            continue
        plus = minus = 0
        matcher = difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(), autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag in ("replace", "delete"):
                minus += i2 - i1
            if tag in ("replace", "insert"):
                plus += j2 - j1
        out[rel] = "+%d/-%d" % (plus, minus)
    return out


def format_changes(changes: Dict[str, str]) -> str:
    """One-line summary for the metric dict, so the LLM sees which files a program touched."""
    if not changes:
        return "none (identical to baseline)"
    return "; ".join("%s (%s)" % item for item in changes.items())


def make_patch(bundle: Bundle, baseline: Dict[str, bytes]) -> str:
    """Unified diff of the candidate against the baseline, for `git apply` or `patch -p1`."""
    out: List[str] = []
    for rel, data in baseline.items():
        old, new = _decode(data), bundle.files[rel]
        if _canon(old) == new:
            continue
        for line in difflib.unified_diff(old.splitlines(True), new.splitlines(True), "a/" + rel, "b/" + rel):
            out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


# --------------------------------------------------------------------------- working copy


def _kill_group(pid: int) -> None:
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
    else:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)


def _hardlink_or_copy(src: str, dst: str, *, force_copy: bool = False) -> None:
    if not force_copy:
        try:
            os.link(src, dst)
            return
        except OSError as exc:
            if exc.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EACCES, errno.EMLINK):
                raise
    shutil.copy2(src, dst)
    if force_copy:
        with contextlib.suppress(OSError):
            st = os.lstat(dst)
            os.chmod(dst, stat.S_IMODE(st.st_mode) | stat.S_IWUSR)


def _hardlink_tree(
    backup_dir: Path,
    dst_dir: Path,
    core_files: Set[str],
    copy_paths: Sequence[str] = (),
) -> None:
    """Create an ephemeral workspace mirroring backup_dir.

    - Non-core regular files are hardlinked to backup_dir (or copied if matched by copy_paths).
    - Core files in `core_files` are skipped (only their parent directories are created) so that
      apply() writes fresh independent files without touching the read-only backup.
    - Symlinks are preserved as symlinks.
    """
    top = str(backup_dir)
    for dirpath, dirnames, names in os.walk(top, followlinks=False):
        rel_dir = os.path.relpath(dirpath, top)
        rel_dir_posix = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        prefix = "" if not rel_dir_posix else rel_dir_posix + "/"
        dst_subdir = dst_dir if rel_dir == "." else dst_dir / rel_dir
        dst_subdir.mkdir(parents=True, exist_ok=True)

        # Preserve directory symlinks without descending into them
        kept_dirs = []
        for dname in dirnames:
            src_d = os.path.join(dirpath, dname)
            if os.path.islink(src_d):
                os.symlink(os.readlink(src_d), str(dst_subdir / dname))
            else:
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for name in names:
            rel_posix = prefix + name
            src_f = os.path.join(dirpath, name)
            dst_f = os.path.join(str(dst_subdir), name)
            if os.path.islink(src_f):
                os.symlink(os.readlink(src_f), dst_f)
                continue
            if rel_posix in core_files:
                continue
            st = os.lstat(src_f)
            if not stat.S_ISREG(st.st_mode):
                continue
            parts = rel_posix.split("/")
            force_copy = bool(copy_paths) and any(
                _excluded("/".join(parts[: i + 1]), copy_paths) for i in range(len(parts))
            )
            _hardlink_or_copy(src_f, dst_f, force_copy=force_copy)


@dataclass
class RunResult:
    returncode: Optional[int]
    timed_out: bool
    seconds: float
    output: str  # merged stdout and stderr, at most the last 64 KiB

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def tail(self, lines: int = 40, chars: int = 4000) -> str:
        return "\n".join(self.output.splitlines()[-lines:])[-chars:]


class Workspace:
    """An ephemeral, lock-free working copy of the backup for one evaluation.

        with Workspace(manifest) as ws:
            changes = ws.apply(bundle)                   # hardlink non-core + write core files
            result = ws.run("make -j4", timeout=120)     # runs inside the temporary copy

    Each evaluation gets its own unique directory under .famou/work/ using hardlinks
    for unchanged files, enabling true concurrent evaluations without duplicating the
    repository on disk. The temporary directory is always removed on exit.
    """

    def __init__(self, manifest: Manifest, slot: Optional[str] = None):
        self.m = manifest
        run_id = "run_%d_%s" % (os.getpid(), uuid.uuid4().hex[:8])
        if slot:
            if not re.match(r"^[A-Za-z0-9_-]+$", slot):
                raise BundleError("bad workspace slot name: %r" % slot)
            run_id = "%s_%s" % (slot, run_id)
        self.run_id = run_id
        self.path = manifest.work_root / run_id
        self.log_path = manifest.work_root / ("%s.log" % run_id)
        self._active_pids: Set[int] = set()

    def __enter__(self) -> "Workspace":
        if not self.m.backup_dir.is_dir():
            raise BundleError("no backup of the repository in %s; run: python3 famou_bundle.py pack" % self.m.exp_dir)
        self.m.work_root.mkdir(parents=True, exist_ok=True)
        _rmtree(self.path)
        _hardlink_tree(self.m.backup_dir, self.path, set(self.m.files), self.m.copy_paths)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for pid in list(self._active_pids):
            _kill_group(pid)
        self._active_pids.clear()
        with contextlib.suppress(Exception):
            _rmtree(self.path)
        with contextlib.suppress(OSError):
            self.log_path.unlink()

    @contextlib.contextmanager
    def locked(self):
        """Compatibility wrapper; Workspace is now lock-free and ephemeral."""
        with self as ws:
            yield ws

    def apply(self, bundle: Bundle) -> Dict[str, str]:
        """Write the candidate's core files into the temporary copy; return what differs from baseline."""
        validate(bundle, self.m)
        baseline = load_baseline(self.m)
        for rel in self.m.files:
            old = baseline[rel]
            same = _canon(_decode(old)) == bundle.files[rel]
            data = old if same else bundle.files[rel].encode("utf-8")
            target = self.path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not os.access(str(target), os.W_OK):
                os.chmod(str(target), stat.S_IMODE(target.stat().st_mode) | stat.S_IWUSR)
            target.write_bytes(data)
        return changed_files(bundle, baseline)

    # Compatibility alias
    sync = apply

    def log_tail(self, lines: int = 40, chars: int = 4000) -> str:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return "\n".join(text.splitlines()[-lines:])[-chars:]

    def run(self, cmd, timeout: float, cwd: Optional[str] = None, env: Optional[dict] = None) -> RunResult:
        """Run a build or test command inside the temporary copy.

        cmd is a string run through the shell, or an argument list. cwd is
        relative to the copy. On timeout the whole process group is killed.
        """
        shell = isinstance(cmd, str)
        shown = cmd if shell else " ".join(str(part) for part in cmd)
        started = time.time()
        timed_out = False
        with open(str(self.log_path), "ab") as log:
            log.write(("\n$ %s\n" % shown).encode("utf-8", "replace"))
            log.flush()
            offset = log.tell()
            extra = {"start_new_session": True} if os.name == "posix" else {}
            try:
                proc = subprocess.Popen(
                    cmd,
                    shell=shell,
                    cwd=str(self.path if cwd is None else self.path / cwd),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    **extra,
                )
            except OSError as exc:
                return RunResult(127, False, 0.0, "could not start '%s': %s" % (shown, exc))
            self._active_pids.add(proc.pid)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(proc.pid)
                proc.wait()
            except BaseException:
                _kill_group(proc.pid)
                raise
            finally:
                self._active_pids.discard(proc.pid)
        with open(str(self.log_path), "rb") as log:
            size = log.seek(0, os.SEEK_END)
            log.seek(max(offset, size - 65536))
            output = log.read().decode("utf-8", "replace")
        seconds = time.time() - started
        with open(str(self.log_path), "ab") as log:
            ending = "timed out after" if timed_out else "exit %s in" % proc.returncode
            log.write(("[%s %.1f s]\n" % (ending, seconds)).encode("utf-8"))
        return RunResult(proc.returncode, timed_out, seconds, output)


# --------------------------------------------------------------------------- prompt


def prompt_section(manifest: Manifest, baseline: Dict[str, bytes]) -> str:
    """The candidate-format section of prompt.md, generated from the rules validate() enforces."""
    out = [
        "## Candidate format: multi-file bundle",
        "",
        "The program you evolve is a Python dictionary file (`FILES = {}`), but it is never executed directly.",
        "It is a bundle carrying %d files of the repository as raw strings. For each evaluation, the evaluator" % len(baseline),
        "creates an isolated temporary copy of the repository, applies your `FILES` entries to their corresponding",
        "relative paths, builds the project, and scores it. Reply with the complete bundle in one code block.",
        "",
        "    FILES = {}",
        "",
        "    FILES[\"<relative_path_of_first_file>\"] = r'''",
        "    <complete content of that file>",
        "    '''",
        "",
        "    FILES[\"<relative_path_of_next_file>\"] = r'''",
        "    <complete content of that file>",
        "    '''",
        "",
        "Rules:",
        "",
        "1. Relative paths only: Every key in `FILES` MUST be a repository-relative path using forward slashes",
        "   (`/`, e.g. `src/solver.cpp`). Never use absolute paths, leading `/` or `~`, `..` segments, or backslashes.",
        "2. Exact file set: The bundle MUST carry every file listed in the table below (whether modified or not),",
        "   with exact matching keys and no extras. Files cannot be added, removed, or renamed.",
        "3. Complete file contents: Each string MUST be the complete content of the file. Never write a diff,",
        "   an excerpt, or a placeholder such as \"rest unchanged\".",
        "4. Raw triple-quoted strings: Keep every assignment as a raw string (`r'''...'''` or `r\"\"\"...\"\"\"`) so",
        "   backslashes are preserved literally, with the file content starting on the line after the opening quotes.",
        "5. Avoid closing-quote & fence collisions: Never include the closing triple quote inside a file's content",
        "   (in Python files, use the other triple quote for docstrings), and never write three consecutive",
        "   backticks (```) inside a file, as they truncate the markdown code block.",
        "6. Pure dictionary structure: Write nothing outside the string assignments except `FILES = {}` — no imports,",
        "   no helper functions, no dynamically constructed strings.",
        "7. Leave the `required_packages` block empty.",
        "",
        "## Files in the bundle",
        "",
        "| Path (relative to repo root) | Lines | Role |",
        "|---|---:|---|",
    ]
    out.extend("| `%s` | %d | |" % (rel, _count_lines(_decode(data))) for rel, data in baseline.items())
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- cli


def _checked(args) -> Tuple[Manifest, Dict[str, bytes], Bundle]:
    manifest = load_manifest(args.exp)
    try:
        with open(args.bundle, encoding="utf-8", errors="replace") as handle:
            bundle = parse(handle.read())
    except OSError as exc:
        raise BundleError("cannot read %s: %s" % (args.bundle, exc))
    validate(bundle, manifest)
    return manifest, load_baseline(manifest), bundle


def _cmd_size(args) -> int:
    for rel in args.files:
        problem = _bad_path(rel)
        if problem:
            raise BundleError("%s: %s" % (rel, problem))
    max_chars = args.max_chars or DEFAULT_MAX_CHARS
    files = read_files(Path(os.path.abspath(args.repo)), args.files)
    problems = check_files(files, max_chars)
    print(_size_table(files, max_chars))
    for problem in problems:
        print("PROBLEM: " + problem)
    return 1 if problems else 0


def _cmd_pack(args) -> int:
    manifest = load_manifest(args.exp)
    reused = manifest.backup_dir.is_dir() and not args.refresh
    text = pack(manifest, refresh=args.refresh)
    out = Path(args.output) if args.output else manifest.exp_dir / "init.py"
    out.write_text(text, encoding="utf-8")
    baseline = load_baseline(manifest)
    state = manifest.raw.get("baseline") or {}
    print(_size_table(baseline, manifest.max_chars))
    if reused:
        print("Backup: %s (taken %s, reused)" % (manifest.backup_dir, state.get("taken_at", "earlier")))
        moved = [rel for rel in manifest.files if _read_or_none(manifest.repo_root / rel) != baseline[rel]]
        if moved:
            print("NOTE: the repository has changed since the backup: %s" % ", ".join(moved))
            print("      init.py holds the backup's content. Use --refresh to copy the repository again.")
    else:
        print("Backup: %s (copied from %s)" % (manifest.backup_dir, manifest.repo_root))
    if state.get("commit"):
        print("Baseline commit: %s%s" % (state["commit"], " plus uncommitted changes" if state.get("dirty") else ""))
    else:
        print("Baseline: not a git repository")
    print("Wrote %s" % out)
    return 0


def _read_or_none(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _cmd_check(args) -> int:
    _manifest, baseline, bundle = _checked(args)
    print("OK: %d files, %d lines. Changed: %s" % (len(bundle.files), bundle.lines, format_changes(changed_files(bundle, baseline))))
    return 0


def _cmd_unpack(args) -> int:
    manifest, baseline, bundle = _checked(args)
    out = Path(args.output).resolve()
    for rel in manifest.files:
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        same = _canon(_decode(baseline[rel])) == bundle.files[rel]
        target.write_bytes(baseline[rel] if same else bundle.files[rel].encode("utf-8"))
    print("Wrote %d files to %s. Changed: %s" % (len(manifest.files), out, format_changes(changed_files(bundle, baseline))))
    return 0


def _cmd_diff(args) -> int:
    _manifest, baseline, bundle = _checked(args)
    patch = make_patch(bundle, baseline)
    if args.output:
        Path(args.output).write_text(patch, encoding="utf-8")
        print("Wrote %s. Changed: %s" % (args.output, format_changes(changed_files(bundle, baseline))))
    else:
        sys.stdout.write(patch)
    return 0


def _cmd_prompt(args) -> int:
    manifest = load_manifest(args.exp)
    sys.stdout.write(prompt_section(manifest, load_baseline(manifest)))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="famou_bundle.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, func, summary: str) -> argparse.ArgumentParser:
        item = sub.add_parser(name, help=summary, description=summary)
        item.add_argument("--exp", help="experiment directory (default: the directory holding this script)")
        item.set_defaults(func=func)
        return item

    item = command("size", _cmd_size, "Measure candidate core files in a repository, before an experiment exists.")
    item.add_argument("--repo", required=True, help="repository root")
    item.add_argument("files", nargs="+", metavar="FILE", help="repository-relative paths")
    item.add_argument("--max-chars", type=int, help="character limit (default %d)" % DEFAULT_MAX_CHARS)

    item = command("pack", _cmd_pack, "Back up the repository (once) and write the core files as a bundle: init.py.")
    item.add_argument("--refresh", action="store_true", help="copy the repository again; redefines the baseline")
    item.add_argument("-o", "--output", help="output file (default: <exp>/init.py)")

    item = command("check", _cmd_check, "Check that a bundle carries exactly the files of init.py.")
    item.add_argument("bundle")

    item = command("unpack", _cmd_unpack, "Write the files of a bundle into a directory.")
    item.add_argument("bundle")
    item.add_argument("-o", "--output", required=True, help="directory to write into")

    item = command("diff", _cmd_diff, "Print a bundle as a unified diff against the baseline.")
    item.add_argument("bundle")
    item.add_argument("-o", "--output", help="write the patch to a file instead of stdout")

    command("prompt", _cmd_prompt, "Print the candidate-format section for prompt.md.")

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BundleError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
