import hashlib
import hmac
import json
from http.client import HTTPException
import urllib.error
import urllib.request
import urllib.parse
import base64
import random
import threading
import time
from datetime import datetime
from typing import Dict


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    if not secret or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class GitHubClient:
    def __init__(self, token: str, timeout: int = 30, max_attempts: int = 4):
        self.token = token
        self.timeout = timeout
        self.max_attempts = max_attempts

    def _headers(self, accept: str = "application/vnd.github+json") -> Dict[str, str]:
        headers = {"Accept": accept, "User-Agent": "DiffLedger/0.3", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        return headers

    def fetch_diff(self, url: str) -> str:
        body = self._request(
            "GET", url, accept="application/vnd.github.v3.diff", raw=True
        )
        return body.decode("utf-8", errors="replace")

    def _json(self, method: str, url: str, payload=None):
        return self._request(method, url, payload)

    def _request(
        self, method: str, url: str, payload=None,
        accept: str = "application/vnd.github+json", raw: bool = False,
        *, retry: bool = True, deadline=None, max_bytes=None,
    ):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        max_attempts = self.max_attempts if retry and deadline is None else 1
        timeout = self.timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("snapshot deadline expired")
            timeout = min(timeout, remaining)
        for attempt in range(1, max_attempts + 1):
            request = urllib.request.Request(
                url, data=data,
                headers=dict(self._headers(accept), **{"Content-Type": "application/json"}),
                method=method,
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    body = response.read(max_bytes + 1) if max_bytes else response.read()
                    if max_bytes and len(body) > max_bytes:
                        raise ValueError("GitHub response too large")
                    if raw:
                        return body
                    return json.loads(body.decode("utf-8")) if body else {}
            except urllib.error.HTTPError as exc:
                retryable = exc.code in {429, 500, 502, 503, 504}
                if exc.code == 403 and exc.headers.get("X-RateLimit-Remaining") == "0":
                    retryable = True
                if not retryable or attempt >= max_attempts:
                    detail = exc.read(1000).decode("utf-8", errors="replace")
                    raise RuntimeError(
                        "GitHub API %s %s returned HTTP %d: %s"
                        % (method, url, exc.code, detail)
                    ) from exc
                retry_after = exc.headers.get("Retry-After")
                reset = exc.headers.get("X-RateLimit-Reset")
                if retry_after:
                    delay = float(retry_after)
                elif reset:
                    delay = max(0.0, float(reset) - time.time())
                else:
                    delay = min(2 ** (attempt - 1) + random.random(), 10)
                time.sleep(min(delay, 30))
            except HTTPException as exc:
                raise RuntimeError("incomplete GitHub response") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt >= max_attempts:
                    raise RuntimeError("GitHub API request failed: %s" % exc) from exc
                time.sleep(min(2 ** (attempt - 1) + random.random(), 10))

    def get_pull_request(self, repository: str, number: int) -> dict:
        return self._json("GET", "https://api.github.com/repos/%s/pulls/%d" % (repository, number))

    def compare_commits(self, repository: str, base: str, head: str, *, deadline=None) -> dict:
        return self._request("GET", self._comparison_url(repository, base, head) + "?per_page=1",
                             deadline=deadline)

    def fetch_compare_diff(self, repository: str, base: str, head: str) -> str:
        return self.fetch_diff(self._comparison_url(repository, base, head))

    @staticmethod
    def _comparison_url(repository: str, base: str, head: str) -> str:
        return "https://api.github.com/repos/%s/compare/%s...%s" % (repository, base, head)

    def create_review(self, repository: str, number: int, payload: dict) -> dict:
        # The outbox reconciles ambiguous writes before releasing the PR.
        return self._request(
            "POST", "https://api.github.com/repos/%s/pulls/%d/reviews" % (repository, number),
            payload, retry=False,
        )

    def update_review(self, repository: str, number: int, review_id: int, body: str) -> dict:
        url = f"https://api.github.com/repos/{repository}/pulls/{number}/reviews/{review_id}"
        return self._request("PUT", url, {"body": body}, retry=False)

    def reply_to_comment(self, repository, number, comment_id, body):
        url = f"https://api.github.com/repos/{repository}/pulls/{number}/comments/{comment_id}/replies"
        return self._request("POST", url, {"body": body}, retry=False)

    def create_check_run(self, repository, payload):
        return self._request("POST", f"https://api.github.com/repos/{repository}/check-runs",
                             payload, retry=False)

    def list_check_runs(self, repository, sha):
        url = f"https://api.github.com/repos/{repository}/commits/{sha}/check-runs"
        page, items = 1, []
        while True:
            result = self._json("GET", f"{url}?filter=all&per_page=100&page={page}")
            items.extend(result["check_runs"])
            if len(result["check_runs"]) < 100:
                return items
            page += 1

    def list_review_comments(self, repository: str, number: int) -> list:
        return self._list_pull_request_items(repository, number, "comments")

    def list_reviews(self, repository: str, number: int) -> list:
        return self._list_pull_request_items(repository, number, "reviews")

    def _list_pull_request_items(self, repository: str, number: int, resource: str) -> list:
        url = "https://api.github.com/repos/%s/pulls/%d/%s" % (repository, number, resource)
        comments = []
        page = 1
        while True:
            batch = self._json("GET", "%s?per_page=100&page=%d" % (url, page))
            comments.extend(batch)
            if len(batch) < 100:
                return comments
            page += 1

    def get_file(self, repository: str, path: str, ref: str, *, deadline=None) -> dict:
        quoted = urllib.parse.quote(path, safe="/")
        url = "https://api.github.com/repos/%s/contents/%s?ref=%s" % (
            repository, quoted, urllib.parse.quote(ref, safe="")
        )
        # Bound the base64 envelope before allocating the decoded source.
        result = self._request("GET", url, deadline=deadline, max_bytes=512 * 1024)
        if (not isinstance(result, dict) or result.get("encoding") != "base64"
                or not isinstance(result.get("content"), str)):
            raise ValueError("GitHub did not return a complete file")
        encoded = "".join(result["content"].split())
        result["decoded_content"] = base64.b64decode(encoded, validate=True).decode("utf-8")
        return result

    def get_repository(self, repository: str) -> dict:
        return self._json("GET", "https://api.github.com/repos/%s" % repository)

    def ensure_repository_access(self, repository: str) -> None:
        result = self.get_repository(repository)
        if str(result.get("full_name", "")).lower() != repository.lower():
            raise PermissionError("GitHub installation is not authorized for this repository")


class GitHubAppAuthenticator:
    _cache = {}
    _lock = threading.Lock()
    def __init__(self, app_id: str, private_key_path: str):
        self.app_id = app_id
        self.private_key_path = private_key_path

    def app_jwt(self) -> str:
        try:
            import jwt
        except ImportError as exc:
            raise RuntimeError("GitHub App mode requires: pip install PyJWT[crypto]") from exc
        with open(self.private_key_path, "rb") as handle:
            key = handle.read()
        now = int(time.time())
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, key, algorithm="RS256")

    def installation_token(self, installation_id: int) -> str:
        cache_key = (self.app_id, int(installation_id))
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and cached["expires_at"] > time.time() + 120:
                return cached["token"]
        request = urllib.request.Request(
            "https://api.github.com/app/installations/%d/access_tokens" % installation_id,
            data=b"{}", method="POST",
            headers={"Authorization": "Bearer " + self.app_jwt(), "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "DiffLedger/0.3",
                     "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
        expires = result.get("expires_at", "")
        try:
            expires_at = datetime.fromisoformat(expires.replace("Z", "+00:00")).timestamp()
        except ValueError:
            expires_at = time.time() + 3000
        with self._lock:
            self._cache[cache_key] = {"token": result["token"], "expires_at": expires_at}
        return result["token"]
