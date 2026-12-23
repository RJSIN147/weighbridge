"""Show the result on a pull request, and let a person decide there."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ConfigError
from .evidence import Report
from .report import redact, render

MARKER = "<!-- weighbridge -->"
CONTEXT = "weighbridge"
NEEDS_PERSON = "Needs a person"
COMMAND = re.compile(
    r"^/weighbridge\s+(approve|reject)\b[ \t]*([0-9a-f]{7,40})?\b[ \t]*(.*)$", re.M
)
STATES = {
    "pass": "success",
    "unchanged": "success",
    "block": "failure",
    "review": "pending",
    "paused": "pending",
}


@dataclass(frozen=True)
class GitHub:
    api: str
    repository: str
    token: str

    @classmethod
    def from_env(cls) -> GitHub:
        repository, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
        if not repository or not token:
            raise ConfigError("GITHUB_REPOSITORY and GITHUB_TOKEN must be set")
        return cls(os.environ.get("GITHUB_API_URL", "https://api.github.com"), repository, token)

    def call(self, method: str, path: str, body: Any = None) -> Any:
        request = urllib.request.Request(
            f"{self.api}/repos/{self.repository}{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "weighbridge",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:300]
            raise ConfigError(f"GitHub refused {method} {path}: {error.code} {detail}") from error
        except OSError as error:
            raise ConfigError(f"can't reach GitHub: {error}") from error

    def find_report_comment(self, number: int) -> dict[str, Any] | None:
        page = 1
        while True:
            comments = self.call("GET", f"/issues/{number}/comments?per_page=100&page={page}")
            for comment in comments:
                # Anyone can paste the marker, so only a bot's comment counts.
                if comment["body"].startswith(MARKER) and comment["user"]["type"] == "Bot":
                    return dict(comment)
            if len(comments) < 100:
                return None
            page += 1

    def set_status(self, commit: str, state: str, description: str) -> None:
        if len(description) > 140:
            description = description[:139] + "…"
        body = {"state": state, "context": CONTEXT, "description": description}
        self.call("POST", f"/statuses/{commit}", body)


def _event() -> dict[str, Any]:
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        raise ConfigError("GITHUB_EVENT_PATH isn't set; this only works inside GitHub Actions")
    return dict(json.loads(Path(path).read_text()))


def publish(report: Report) -> None:
    """Update one comment on the pull request and set the commit's status."""
    pull = _event().get("pull_request")
    if not pull:
        raise ConfigError("--github needs a pull_request event")
    github = GitHub.from_env()
    commit = pull["head"]["sha"]
    short = commit[:7]
    examples = "\n".join(
        f"/weighbridge {word} {short} your reason" for word in ("approve", "reject")
    )
    how = f"Someone with write access can comment:\n\n```\n{examples}\n```"
    body = f"{MARKER}\n{render(report, how_to_decide=how)}\n<sub>For commit `{short}`</sub>"
    existing = github.find_report_comment(pull["number"])
    if existing:
        github.call("PATCH", f"/issues/comments/{existing['id']}", {"body": body})
    else:
        github.call("POST", f"/issues/{pull['number']}/comments", {"body": body})
    prefix = {"review": f"{NEEDS_PERSON}: ", "paused": "Paused: "}.get(report.verdict, "")
    description = redact(prefix + report.reason, os.environ)
    github.set_status(commit, STATES[report.verdict], description)


def handle_comment(*, allow_author: bool) -> str:
    """Act on `/weighbridge approve|reject <commit> <reason>`. Returns what happened."""
    event = _event()
    comment, issue = event.get("comment"), event.get("issue", {})
    if not comment or "pull_request" not in issue or comment["user"]["type"] == "Bot":
        return "Not a comment by a person on a pull request"
    found = COMMAND.search(comment["body"])
    if not found:
        return "No /weighbridge command in the comment"
    word, commit, reason = found[1], found[2], found[3].strip()
    person, number = comment["user"]["login"], issue["number"]
    github = GitHub.from_env()

    def refuse(why: str) -> str:
        github.call("POST", f"/issues/{number}/comments", {"body": f"@{person} {why}"})
        return why

    access = github.call("GET", f"/collaborators/{person}/permission")["permission"]
    if access not in ("admin", "write"):
        # No reply, so strangers can't make the bot post.
        return f"{person} doesn't have write access"
    if not commit or not reason:
        return refuse(f"Please include the commit and a reason: `/weighbridge {word} 1a2b3c4 why`.")
    pull = github.call("GET", f"/pulls/{number}")
    head = pull["head"]["sha"]
    if not head.startswith(commit):
        return refuse(f"That isn't the latest commit. The latest is `{head[:7]}`.")
    if pull["user"]["login"] == person and not allow_author:
        return refuse(
            "Authors can't decide on their own pull request."
            " A project can allow it with `github: {allow_author_decision: true}`."
        )
    statuses = github.call("GET", f"/commits/{head}/status?per_page=100")["statuses"]
    current = next((s for s in statuses if s["context"] == CONTEXT), None)
    if (
        not current
        or current["state"] != "pending"
        or not (current["description"] or "").startswith(NEEDS_PERSON)
    ):
        return refuse("This commit isn't waiting for a person to decide.")

    approved = word == "approve"
    outcome = f"{'Approved' if approved else 'Rejected'} by {person}: {reason}"
    github.set_status(head, "success" if approved else "failure", outcome)
    existing = github.find_report_comment(number)
    if existing:
        # Quote the person's own comment instead of copying its text.
        line = f"**{outcome.partition(':')[0]}** ([why]({comment['html_url']}))"
        body = existing["body"].replace("\n\n", f"\n\n{line}\n\n", 1)
        github.call("PATCH", f"/issues/comments/{existing['id']}", {"body": body})
    return outcome
