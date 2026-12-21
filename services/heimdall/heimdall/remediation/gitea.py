"""Client for the Gitea API, as the heimdall-bot user.

The bot can write branches and open pull requests on the GitOps repository, and
nothing else: main is protected, only a human can push to it or merge into it.
Its token is scoped to repositories and issues (pull request comments).
"""

import base64
from urllib.parse import quote

import httpx


class GiteaError(Exception):
    pass


class GiteaClient:
    def __init__(self, client: httpx.AsyncClient, repo: str, base_branch: str = "main", public_url: str = ""):
        self._client = client
        self.repo = repo  # owner/name
        self.base_branch = base_branch
        self.public_url = public_url.rstrip("/")

    def pull_request_url(self, pr: dict) -> str:
        """The link a human can open. Gitea's own html_url uses the address it was called on."""
        if self.public_url:
            return f"{self.public_url}/{self.repo}/pulls/{pr['number']}"
        return pr.get("html_url", "")

    async def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = await self._client.request(method, f"/api/v1{path}", **kwargs)
        except httpx.HTTPError as err:
            raise GiteaError(f"{type(err).__name__} calling Gitea") from err
        if response.status_code >= 400:
            try:
                message = response.json().get("message", "")
            except ValueError:
                message = ""
            raise GiteaError(f"HTTP {response.status_code} on {method} {path}: {message}".rstrip(": "))
        return response

    def _repo(self, path: str = "") -> str:
        return f"/repos/{self.repo}{path}"

    async def whoami(self) -> dict:
        return (await self._call("GET", "/user")).json()

    async def repo_permissions(self) -> dict:
        return (await self._call("GET", self._repo())).json().get("permissions", {})

    async def read_file(self, path: str, ref: str | None = None) -> tuple[str, str]:
        """(text, blob sha) of a file on a branch or at a commit."""
        body = (
            await self._call(
                "GET", self._repo(f"/contents/{quote(path)}"), params={"ref": ref or self.base_branch}
            )
        ).json()
        return base64.b64decode(body["content"]).decode(), body["sha"]

    async def file_history(self, path: str, limit: int = 10) -> list[str]:
        """Commit shas that touched the file on the base branch, newest first."""
        commits = (
            await self._call(
                "GET",
                self._repo("/commits"),
                params={"sha": self.base_branch, "path": path, "limit": limit, "stat": "false"},
            )
        ).json()
        return [c["sha"] for c in commits]

    async def commit_on_new_branch(
        self, path: str, text: str, blob_sha: str, branch: str, message: str
    ) -> str:
        """Writes the file on a new branch made from the base branch. Returns the commit sha."""
        body = {
            "content": base64.b64encode(text.encode()).decode(),
            "sha": blob_sha,
            "branch": self.base_branch,
            "new_branch": branch,
            "message": message,
        }
        result = (await self._call("PUT", self._repo(f"/contents/{quote(path)}"), json=body)).json()
        return result.get("commit", {}).get("sha", "")

    async def open_pull_request(self, branch: str, title: str, body: str) -> dict:
        payload = {"head": branch, "base": self.base_branch, "title": title, "body": body}
        return (await self._call("POST", self._repo("/pulls"), json=payload)).json()

    async def pull_request(self, number: int) -> dict:
        return (await self._call("GET", self._repo(f"/pulls/{number}"))).json()

    async def comment(self, number: int, body: str) -> None:
        await self._call("POST", self._repo(f"/issues/{number}/comments"), json={"body": body})
