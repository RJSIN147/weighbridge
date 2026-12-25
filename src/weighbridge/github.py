"""Show the result on a pull request, and let a person decide there."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ConfigError
from .evidence import Report
from .report import (
    DECIDE_END,
    DECIDE_START,
    DECISIONS,
    Advice,
    code_block,
    headline,
    notes,
    render,
)

CONTEXT = "weighbridge"
NEEDS_PERSON = "Needs a person"
WAITING = re.compile(rf"{NEEDS_PERSON} \(([0-9a-f]{{10}})\)")
DECIDED = re.compile(r"(?:Approved|Rejected) by \S+ \(([0-9a-f]{10})\)")
COMMAND = re.compile(
    r"^/weighbridge[ \t]+(approve|reject)\b[ \t]*([0-9a-f]{10})?\b[ \t]*(.*)$", re.M
)
CODE_BLOCK = re.compile(r"^ {0,3}(`{3,}(?=[^`\n]*$)|~{3,}).*?(?:^ {0,3}\1|\Z)", re.M | re.S)
PLACEHOLDER = "your reason"
MAX_COMMENT = 65_000  # GitHub refuses comments over 65,536 characters
MAX_SUMMARY = 1_000_000  # and shows no summary over 1 MiB
STATES = {
    "pass": "success",
    "unchanged": "success",
    "first": "success",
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

    def find_report_comment(self, number: int, project: str) -> dict[str, Any] | None:
        page = 1
        while True:
            comments = self.call("GET", f"/issues/{number}/comments?per_page=100&page={page}")
            for comment in comments:
                # Anyone can paste the marker, so only a bot's comment counts.
                if comment["body"].startswith(marker(project)) and comment["user"]["type"] == "Bot":
                    return dict(comment)
            if len(comments) < 100:
                return None
            page += 1

    def put_report_comment(
        self, number: int, project: str, text: str, commit: str, *, only_update: bool = False
    ) -> None:
        if len(text) > MAX_COMMENT:
            text = text[:MAX_COMMENT] + "\n\nThis was too long for a comment. See the job summary."
        body = f"{marker(project)}\n{text}\n<sub>For commit `{commit[:7]}`</sub>"
        existing = self.find_report_comment(number, project)
        if existing:
            self.call("PATCH", f"/issues/comments/{existing['id']}", {"body": body})
        elif not only_update:
            self.call("POST", f"/issues/{number}/comments", {"body": body})

    def latest_commit(self, number: int) -> str:
        return str(self.call("GET", f"/pulls/{number}")["head"]["sha"])

    def statuses(self, commit: str) -> dict[str, tuple[str, str]]:
        """The state and description of each of the gate's own statuses on a commit."""
        found = self.call("GET", f"/commits/{commit}/status?per_page=100")["statuses"]
        return {
            status["context"]: (status["state"], status["description"] or "")
            for status in found
            if status["context"].split(" ")[0] == CONTEXT
        }

    def set_status(self, commit: str, project: str, state: str, description: str) -> None:
        if len(description) > 140:
            description = description[:139] + "…"
        body = {"state": state, "context": context(project), "description": description}
        self.call("POST", f"/statuses/{commit}", body)


def context(project: str) -> str:
    """Every agent in a repository has its own status and comment, so none can hide another's."""
    return CONTEXT if project == "." else f"{CONTEXT} ({project})"


def marker(project: str) -> str:
    return f"<!-- {context(project)} -->"


def _event() -> dict[str, Any]:
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        raise ConfigError("GITHUB_EVENT_PATH isn't set; this only works inside GitHub Actions")
    return dict(json.loads(Path(path).read_text()))


def publish(path: Path, project: str) -> int:
    """Update one comment on the pull request and set the commit's status.

    Returns the exit code for the job. Review and paused hold the merge through
    the pending status, so the job itself isn't marked as failed.
    """
    pull = _event().get("pull_request")
    if not pull:
        raise ConfigError("this needs a pull_request event")
    github = GitHub.from_env()
    number, commit = pull["number"], pull["head"]["sha"]
    # An older commit's job can be run again. Its status still counts, but the
    # comment is about the latest commit.
    latest = github.latest_commit(number) == commit
    data = json.loads(path.read_text()) if path.exists() else {"problem": "See the job log."}

    def show(text: str, summary: str, *, only_update: bool = False) -> None:
        if file := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(file, "ab") as stream:
                stream.write(summary.encode()[:MAX_SUMMARY])
        if latest:
            github.put_report_comment(number, project, text, commit, only_update=only_update)

    if "problem" in data:
        text = f"## ⚠️ Couldn't compare the versions\n\n{code_block(data['problem'])}\n"
        show(text, text)
        github.set_status(commit, project, "error", "Couldn't compare the versions")
        return 2

    report = Report.model_validate(data)
    if report.verdict == "review":
        _, description = github.statuses(commit).get(context(project), ("", ""))
        decided = DECIDED.match(description)
        if decided and decided[1] == report.id:
            print("A person already decided on this comparison, and the evidence is the same.")
            return 0
    if report.baseline.label == pull["base"]["sha"][:7]:
        report.baseline.label = f"{pull['base']['ref']} ({report.baseline.label})"
    report.candidate.label = f"{pull['head']['ref']} ({commit[:7]})"
    advice = _advice(report, github)
    show(
        render(report, advice, project=project),
        render(report, advice, project=project, every_case=True),
        # In a shared repository, most pull requests don't touch the agent.
        only_update=report.verdict == "unchanged" and not notes(report),
    )
    prefix = {"review": f"{NEEDS_PERSON} ({report.id}): ", "paused": "Paused: "}
    description = prefix.get(report.verdict, "") + report.reason
    github.set_status(commit, project, STATES[report.verdict], description)
    return 1 if report.verdict == "block" else 0


def _advice(report: Report, github: GitHub) -> Advice:
    page = "page of this run"
    if run := os.environ.get("GITHUB_RUN_ID"):
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        page = f"[{page}]({server}/{github.repository}/actions/runs/{run})"
    command = f"```\n/weighbridge {{}} {report.id} {PLACEHOLDER}\n```"
    return Advice(
        decide="Look at the runs above, then comment with your reason. This takes write access."
        " Authors can't decide on their own pull request, unless the project allows it.\n\n"
        f"To let the change through:\n\n{command.format('approve')}\n\n"
        f"To stop it:\n\n{command.format('reject')}",
        resume=f"Finished runs are saved. To go on, choose **Re-run all jobs** on the {page}.",
        see_every_case=f"The {page} shows every case.",
    )


def handle_comment(allow_author: Callable[[str], bool]) -> str:
    """Act on `/weighbridge approve|reject <comparison> <reason>`. Returns what happened.

    `allow_author` says whether a project lets authors decide on their own pull requests.
    """
    event = _event()
    comment, issue = event.get("comment"), event.get("issue", {})
    if not comment or "pull_request" not in issue or comment["user"]["type"] == "Bot":
        return "Not a comment by a person on a pull request"
    # Someone who shows how to approve, in a code block, isn't approving.
    text = CODE_BLOCK.sub("", comment["body"].replace("\r\n", "\n"))
    commands = [(word, id, why.strip()) for word, id, why in COMMAND.findall(text)]
    if not commands:
        return "No /weighbridge command in the comment"
    # Someone who pasted both examples from the report has filled in only one.
    complete = [found for found in commands if found[1] and found[2] not in ("", PLACEHOLDER)]
    person, number = comment["user"]["login"], issue["number"]
    github = GitHub.from_env()

    def refuse(why: str) -> str:
        github.call("POST", f"/issues/{number}/comments", {"body": f"@{person} {why}"})
        return why

    access = github.call("GET", f"/collaborators/{person}/permission")["permission"]
    if access not in ("admin", "write"):
        # No reply, so strangers can't make the bot post.
        return f"{person} doesn't have write access"
    pull = github.call("GET", f"/pulls/{number}")
    head = pull["head"]["sha"]
    statuses = github.statuses(head)
    # Also what was decided before, because people change their minds.
    open_to_people = {
        match[1]: name
        for pattern in (WAITING, DECIDED)
        for name, (_, text) in statuses.items()
        if (match := pattern.match(text))
    }
    if not open_to_people:
        if any(state == "failure" for state, _ in statuses.values()):
            return refuse(
                "A block can't be approved. Fix the change. If a case or a limit is wrong instead,"
                " correct that first, in a pull request of its own."
            )
        return refuse(f"Nothing on the latest commit, `{head[:7]}`, is waiting for a decision.")
    if not complete:
        example = f"/weighbridge {commands[0][0]} {next(iter(open_to_people))} why"
        return refuse(f"Please include the comparison's id and your reason: `{example}`.")
    if len(complete) > 1:
        return refuse(
            "There is more than one decision in your comment, so none of them counted."
            " Please write one comment for each."
        )
    word, comparison, reason = complete[0]
    if comparison not in open_to_people:
        ids = " or ".join(f"`{id}`" for id in open_to_people)
        return refuse(f"`{comparison}` isn't waiting for a decision. The latest is {ids}.")
    name = open_to_people[comparison]
    project = "." if name == CONTEXT else name.removeprefix(f"{CONTEXT} (").removesuffix(")")
    if pull["user"]["login"] == person and not allow_author(project):
        return refuse(
            "Authors can't decide on their own pull request."
            " A project can allow it with `github: {allow_author_decision: true}`."
        )

    approved = word == "approve"
    outcome = f"{'Approved' if approved else 'Rejected'} by {person} ({comparison}): {reason}"
    github.set_status(head, project, "success" if approved else "failure", outcome)
    existing = github.find_report_comment(number, project)
    if existing:
        body = _decided(existing["body"], approved, person, comment["html_url"], project)
        github.call("PATCH", f"/issues/comments/{existing['id']}", {"body": body})
    return outcome


def _decided(body: str, approved: bool, person: str, link: str, project: str) -> str:
    """The report comment once a person has decided."""
    # The last markers are ours. Earlier ones could only be quoted agent output.
    start, end = body.rfind(DECIDE_START), body.rfind(DECIDE_END)
    if 0 <= start < end:
        body = body[:start] + body[end + len(DECIDE_END) :].lstrip("\n")
    # Link to the person's own comment instead of copying its text.
    top = headline(f"{DECISIONS[approved]} by {person}", project)
    top += f"\n\n**Why:** [{person}'s comment]({link})"
    # The second part is there if someone decided before.
    return re.sub(r"^## .*(\n\n\*\*Why:\*\* .*)?$", lambda _: top, body, count=1, flags=re.M)
