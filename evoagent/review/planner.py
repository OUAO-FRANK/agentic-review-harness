"""Assign reviewable files to groups within file and token limits."""

from collections import defaultdict, deque

from .types import ChangedFile, ChangeSet, ReviewGroup

_EXCLUDED_DIRS = {
    ".git", "__pycache__", "build", "dist", "generated", "node_modules", "vendor"
}
_BINARY_EXTENSIONS = {
    ".7z", ".class", ".dll", ".exe", ".gif", ".ico", ".jar", ".jpeg",
    ".jpg", ".pdf", ".png", ".pyc", ".so", ".webp", ".zip"
}
_LOCKFILES = {"package-lock.json", "pnpm-lock.yaml", "poetry.lock", "yarn.lock"}


def _stem(path: str) -> str:
    return path.rsplit("/", 1)[-1].rsplit(".", 1)[0]


class ChangePlanner:
    def __init__(self, max_files: int = 8, max_tokens: int = 8000):
        if max_files < 1 or max_tokens < 1:
            raise ValueError("max_files and max_tokens must be positive")
        self.max_files = max_files
        self.max_tokens = max_tokens

    @staticmethod
    def is_reviewable(path: str, *, include_dependency_pins=False) -> bool:
        parts = path.replace("\\", "/").split("/")
        if not path or any(part in {"", ".", ".."} for part in parts):
            return False
        if any(part.lower() in _EXCLUDED_DIRS for part in parts[:-1]):
            return False
        filename = parts[-1].lower()
        if include_dependency_pins and filename in _LOCKFILES:
            return True
        if filename in _LOCKFILES or filename == "generated.py" or filename.endswith(".lock"):
            return False
        return not any(filename.endswith(ext) for ext in _BINARY_EXTENSIONS)

    def reviewable_files(self, change: ChangeSet) -> tuple[ChangedFile, ...]:
        return tuple(sorted(
            (item for item in change.files if self.is_reviewable(item.path)),
            key=lambda item: item.path,
        ))

    @staticmethod
    def _estimate(file: ChangedFile) -> int:
        return 32 * max(1, len(file.added_lines))

    def plan(self, change: ChangeSet) -> tuple[ReviewGroup, ...]:
        files = self.reviewable_files(change)
        remaining = {item.path: item for item in files}
        groups: list[ReviewGroup] = []

        def emit(items: list[ChangedFile], reason: str) -> None:
            # Every emitted path comes from the remaining files in this change.
            groups.append(ReviewGroup._from_validated_paths(
                change.head_sha, (item.path for item in items), reason,
                token_budget=self.max_tokens,
                estimated_tokens=sum(self._estimate(item) for item in items),
            ))

        # Keep a changed source and its directly named test together when possible.
        if self.max_files >= 2:
            tests_by_stem: dict[str, deque[ChangedFile]] = defaultdict(deque)
            for item in files:
                if item.path.startswith("tests/"):
                    tests_by_stem[_stem(item.path)].append(item)

            for source in files:
                if source.path not in remaining or source.path.startswith("tests/"):
                    continue
                stem = _stem(source.path)
                candidates = []
                for test_stem in ("test_" + stem, stem + "_test"):
                    queue = tests_by_stem.get(test_stem)
                    while queue and queue[0].path not in remaining:
                        queue.popleft()
                    if queue:
                        candidates.append(queue[0])
                test = min(candidates, key=lambda item: item.path, default=None)
                if (
                    test is not None
                    and self._estimate(source) + self._estimate(test) <= self.max_tokens
                ):
                    emit([source, test], "source-and-test")
                    del remaining[source.path], remaining[test.path]

        bucket: list[ChangedFile] = []
        bucket_tokens = 0
        bucket_dir = ""
        for item in remaining.values():
            cost = self._estimate(item)
            directory = item.path.rsplit("/", 1)[0] if "/" in item.path else ""
            if bucket and (
                directory != bucket_dir
                or len(bucket) == self.max_files
                or bucket_tokens + cost > self.max_tokens
            ):
                emit(bucket, "module")
                bucket, bucket_tokens = [], 0
            if cost > self.max_tokens:
                emit([item], "oversized-file")
                continue
            bucket.append(item)
            bucket_tokens += cost
            bucket_dir = directory
        if bucket:
            emit(bucket, "module")
        return tuple(sorted(groups, key=lambda group: group.paths[0]))
