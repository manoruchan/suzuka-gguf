from __future__ import annotations

from pathlib import Path

from suzuka_gguf.components.path_resolver import PathResolver
from suzuka_gguf.components.utils import (
    is_gguf_filename,
    model_filename_candidates,
)


def get_cached_repositories(cache_dir: Path) -> list[tuple[str, Path]]:
    if not cache_dir.is_dir():
        return []

    repos = []

    for path in cache_dir.iterdir():
        if path.is_dir():
            repo = PathResolver.repo_from_dir(path)

            if repo:
                repos.append((repo, path))

    return sorted(repos)


def find_cached_file(cache_dir: Path, filename: str) -> Path:
    candidates = model_filename_candidates(filename)

    matches = []

    for _, repo_dir in get_cached_repositories(cache_dir):
        found = None

        for _, snapshot in repo_snapshots(repo_dir):
            for file in snapshot_files(snapshot):
                if file.name in candidates or str(
                    file.relative_to(snapshot)
                ) in candidates:
                    found = file
                    break

            if found is not None:
                break

        if found is not None:
            matches.append(found)

    if not matches:
        raise FileNotFoundError(f"file is not cached: {filename}")

    if len(matches) > 1:
        raise RuntimeError(
            f"multiple cached files found for {filename}; "
            "use --repo <user>/<model>"
        )

    return matches[0]


def repo_snapshots(repo_dir: Path) -> list[tuple[str, Path]]:
    """Cached snapshots in preference order: refs/main first, then newest.

    llama.cpp writes one partial snapshot per download (holding only the
    files of that pull) and points refs/main at the revision of the latest
    one, so a file pulled earlier lives in a different snapshot.  Lookups
    must therefore search every snapshot, not only refs/main.
    """
    snapshots_dir = repo_dir / "snapshots"

    if not snapshots_dir.is_dir():
        return []

    ordered: list[tuple[str, Path]] = []
    seen: set[str] = set()
    main = repo_dir / "refs" / "main"

    if main.is_file():
        try:
            commit = main.read_text(encoding="utf-8").strip()
        except OSError:
            commit = ""

        snapshot = snapshots_dir / commit

        if commit and snapshot.is_dir():
            ordered.append((commit, snapshot))
            seen.add(commit)

    rest = [
        path
        for path in snapshots_dir.iterdir()
        if path.is_dir() and path.name not in seen
    ]
    rest.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    ordered.extend((path.name, path) for path in rest)

    return ordered


def latest_snapshot(repo_dir: Path) -> tuple[str, Path] | None:
    snapshots = repo_snapshots(repo_dir)
    return snapshots[0] if snapshots else None


def cached_files(repo_dir: Path) -> list[tuple[str, Path]]:
    """Files of every snapshot, deduplicated by relative path.

    The first snapshot in preference order wins (refs/main, then newest).
    """
    files: list[tuple[str, Path]] = []
    seen: set[str] = set()

    for _, snapshot in repo_snapshots(repo_dir):
        for file in snapshot_files(snapshot):
            relative = str(file.relative_to(snapshot))

            if relative in seen:
                continue

            seen.add(relative)
            files.append((relative, file))

    return files


def snapshot_files(snapshot: Path) -> list[Path]:
    return sorted(
        (p for p in snapshot.rglob("*") if p.is_file()),
        key=lambda p: str(p.relative_to(snapshot)),
    )


def validate_gguf_filename(filename: str) -> Path:
    path = Path(filename)

    if (
        not filename
        or "\x00" in filename
        or path.is_absolute()
        or ".." in path.parts
    ):
        raise ValueError(f"invalid GGUF file path: {filename!r}")

    return path


def remove_cached_gguf(repo_dir: Path, filename: str) -> str | None:
    """Remove a GGUF file from every snapshot and collect unused blobs.

    Returns the name of the removed file, or None when nothing matched.
    """
    relative_path = validate_gguf_filename(filename)
    candidates = model_filename_candidates(str(relative_path))
    snapshots_dir = repo_dir / "snapshots"

    if repo_dir.is_symlink() or snapshots_dir.is_symlink():
        raise ValueError(
            f"refusing to remove a GGUF through a symbolic-link directory: {repo_dir}"
        )

    if not snapshots_dir.is_dir():
        return None

    snapshots = [
        path
        for path in snapshots_dir.iterdir()
        if path.is_dir() and not path.is_symlink()
    ]
    matches = []
    removed_name = None

    for snapshot in snapshots:
        found = [
            path
            for path in (
                _snapshot_gguf(snapshot, Path(candidate), filename)
                for candidate in candidates
            )
            if path is not None
        ]

        if len(found) > 1:
            raise ValueError(
                f"ambiguous GGUF file name {filename!r}; use one of: "
                + ", ".join(sorted(str(p.relative_to(snapshot)) for p in found))
            )

        for path in found:
            if removed_name is None:
                removed_name = str(path.relative_to(snapshot))

        matches.extend(found)

    if not matches:
        return None

    blobs_dir = repo_dir / "blobs"
    blob_targets = set()

    if not blobs_dir.is_symlink():
        blobs_root = blobs_dir.resolve(strict=False)

        for path in matches:
            if not path.is_symlink():
                continue

            try:
                target = path.resolve(strict=False)
            except (OSError, RuntimeError):
                continue

            if target.is_relative_to(blobs_root):
                blob_targets.add(target)

    for path in matches:
        path.unlink()

    for blob in blob_targets:
        if blob.is_file() and not _snapshot_references_blob(snapshots, blob):
            blob.unlink()

    return removed_name


def _snapshot_gguf(
    snapshot: Path,
    relative_path: Path,
    filename: str,
) -> Path | None:
    parent = snapshot

    for part in relative_path.parts[:-1]:
        parent = parent / part
        if parent.is_symlink():
            raise ValueError(
                "GGUF path cannot traverse a symbolic-link directory: "
                f"{filename!r}"
            )

    candidate = snapshot / relative_path

    if candidate.is_symlink() or candidate.is_file():
        return candidate

    return None


def _snapshot_references_blob(snapshots: list[Path], blob: Path) -> bool:
    for snapshot in snapshots:
        for path in snapshot.rglob("*"):
            if not path.is_symlink():
                continue

            try:
                if path.resolve(strict=False) == blob:
                    return True
            except (OSError, RuntimeError):
                continue

    return False


def cached_model_file(
    cache_dir: Path,
    repo: str,
    filename: str | None,
) -> Path:
    path = PathResolver.repo_dir(repo, cache_dir)

    if not path.is_dir():
        raise FileNotFoundError(f"model is not cached: {repo}")

    if filename:
        for candidate in model_filename_candidates(filename):
            for _, snapshot in repo_snapshots(path):
                candidate_path = snapshot / candidate

                if candidate_path.is_file():
                    return candidate_path

        raise FileNotFoundError(f"file is not cached: {repo}/{filename}")

    snapshots = repo_snapshots(path)

    if not snapshots:
        raise FileNotFoundError(f"no snapshot found for: {repo}")

    files = snapshot_files(snapshots[0][1])

    ggufs = [
        p
        for p in files
        if is_gguf_filename(p.name) and "mmproj" not in p.name
    ]

    if len(ggufs) == 1:
        return ggufs[0]

    if not ggufs:
        raise FileNotFoundError(f"no GGUF model file found in: {repo}")

    raise RuntimeError(
        f"multiple GGUF files found in {repo}; "
        "specify the file explicitly"
    )
