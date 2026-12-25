import os
import shutil
import sys
from pathlib import Path

import pytest
from conftest import git

from weighbridge.versions import resolve


def test_git_refs_and_an_agent_that_writes_ignored_files(repo):
    repo.behave(".", rate=0.1)
    assert repo.compare()[0] == 1
    assert git(repo.root, "status", "--short") == "M behaviour.json"
    repo.commit("new")
    calls = len(repo.calls("."))
    assert repo.compare("--baseline=HEAD~1", "--candidate=HEAD")[0] == 1
    assert len(repo.calls(".")) == calls


def test_an_agent_in_a_subfolder(repo, tmp_path):
    top = tmp_path / "top"
    (top / "agents").mkdir(parents=True)
    shutil.rmtree(repo.root / ".git")
    repo.root = repo.root.rename(top / "agents" / "shop")
    git(top, "init", "-b", "main")
    repo.commit("old")
    repo.behave(".", rate=0.1)
    assert repo.compare()[0] == 1


def test_an_interrupted_checkout_is_finished(repo):
    """It used to count as an old version without an agent, so that any change passed."""
    repo.behave(".", rate=0)
    assert repo.compare()[0] == 1
    (repo.checkout / "weighbridge.yaml").unlink()
    (repo.checkout / "fake_agent.py").unlink()
    code, report = repo.compare()
    assert (code, report["verdict"], report["fresh_runs"]) == (1, "block", 0)

    git(repo.root, "worktree", "lock", str(repo.checkout))
    shutil.rmtree(repo.checkout)
    code, report = repo.compare()
    assert (code, report["verdict"], report["fresh_runs"]) == (1, "block", 0)


def test_what_an_agent_does_to_its_checkout_is_not_part_of_the_commit(repo):
    del repo.config["agent"]["paths"]
    repo.save()
    repo.commit("every file is the agent")
    repo.behave(".", note="x")
    assert repo.compare()[0] == 0
    (repo.checkout / "behaviour.json").write_text('{"rate": 0}')
    (repo.checkout / "notes.txt").write_text("written by the agent")
    code, report = repo.compare()
    assert (code, report["fresh_runs"]) == (0, 0)


def test_only_the_checkouts_used_last_are_kept(repo):
    commits = []
    for number in range(7):
        repo.behave(".", note=number)
        repo.commit(str(number))
        commits.append(git(repo.root, "rev-parse", "HEAD"))
    checkouts = repo.root.resolve() / ".weighbridge" / "versions"
    for commit in [*commits[:5], commits[0], *commits[5:]]:
        assert resolve(commit, repo.root).root == repo.root / ".weighbridge" / "versions" / commit
        (checkouts / commit / "notes.txt").write_text("written by the agent")
    kept = {commits[0], *commits[3:]}
    assert {folder.name for folder in checkouts.iterdir()} == kept
    listed = git(repo.root, "worktree", "list", "--porcelain")
    assert {Path(line[9:]).name for line in listed.splitlines() if ".weighbridge" in line} == kept


def test_a_ref_goes_before_a_folder_with_its_name(repo):
    (repo.root / "main").mkdir()
    (repo.root / "main" / "notes.txt").write_text("not a version of the agent")
    repo.behave(".", rate=0)
    code, report = repo.compare()
    assert (code, report["verdict"]) == (1, "block")
    assert repo.compare("--baseline=./main")[1]["verdict"] == "review"


@pytest.mark.parametrize(
    ("baseline", "message"),
    [
        ("", "the name of a version is empty"),
        ("nope", "'nope' is neither a git ref nor a folder"),
        ("--help", "is neither a git ref nor a folder"),
    ],
)
def test_a_version_that_does_not_exist_is_a_problem(repo, capsys, baseline, message):
    """An unset variable in a workflow would otherwise compare the agent with itself."""
    assert repo.compare(f"--baseline={baseline}")[0] == 2
    assert message in capsys.readouterr().err


def test_outside_git_the_message_says_so(project, capsys):
    assert project.run("compare", "--candidate=new") == 2
    assert "not a git repository" in capsys.readouterr().err


def test_your_own_worktrees_and_hooks_are_left_alone(repo, tmp_path):
    mine = tmp_path / "mine"
    git(repo.root, "worktree", "add", "-b", "mine", str(mine))
    away = mine.rename(tmp_path / "unplugged")
    hook = repo.root / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path}/hook-ran\n")
    hook.chmod(0o755)
    repo.behave(".", note="x")
    assert repo.compare()[0] == 0
    away.rename(mine)
    assert git(mine, "status", "--short") == ""
    assert not (tmp_path / "hook-ran").exists()


def test_it_works_in_a_git_hook(repo, monkeypatch):
    before = (repo.root / ".git" / "index").read_bytes()
    repo.behave(".", rate=0)
    monkeypatch.chdir(repo.root)
    monkeypatch.setenv("GIT_DIR", ".git")
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/index")
    assert repo.compare()[0] == 1
    assert (repo.root / ".git" / "index").read_bytes() == before


def test_setup_runs_again_when_the_folder_was_set_up_for_another_version(repo):
    (repo.root / ".gitignore").write_text("*.log\nreport.json\ninstalled\n")
    (repo.root / "setup.py").write_text(
        "from pathlib import Path\n"
        "Path('installed').write_text(Path('needs').read_text())\n"
        "Path('setup.log').open('a').write('x')\n"
    )
    (repo.root / "needs").write_text("1")
    repo.config["agent"]["setup"] = f"{sys.executable} setup.py"
    repo.config["agent"]["paths"] += ["needs", "setup.py"]
    repo.save()
    repo.commit("setup")
    for needs in ("2", "3", "2"):
        (repo.root / "needs").write_text(needs)
        assert repo.compare()[0] == 0
        assert (repo.root / "installed").read_text() == needs
    assert (repo.root / "setup.log").read_text() == "xxx"
    assert (repo.checkout / "setup.log").read_text() == "x"


def test_files_that_are_not_the_agents_own_do_not_make_a_new_version(repo):
    del repo.config["agent"]["paths"]
    repo.save()
    repo.commit("every file is the agent")
    (repo.root / "__pycache__").mkdir()
    (repo.root / "__pycache__" / "helper.pyc").write_text("x")
    (repo.root / ".env").write_text("KEY=x")
    (repo.root / ".DS_Store").write_text("x")
    assert repo.compare()[1]["verdict"] == "unchanged"
    (repo.root / "helper.py").write_text("x = 1")
    assert repo.compare()[1]["verdict"] == "pass"


@pytest.mark.parametrize("link", ["shared/prompt.md", "shared"])
def test_a_link_counts_for_what_it_points_to(repo, link):
    prompt = repo.root / "shared" / "prompt.md"
    prompt.parent.mkdir()
    prompt.write_text("Be kind")
    (repo.root / "agent").mkdir()
    (repo.root / "agent" / "prompts").symlink_to(f"../{link}")
    repo.config["agent"]["paths"].append("agent")
    repo.save()
    repo.commit("links")
    assert repo.compare()[1]["verdict"] == "unchanged"
    prompt.write_text("Be rude")
    assert repo.compare()[1]["verdict"] == "pass"


def test_links_that_lead_nowhere_or_back_are_harmless(repo):
    del repo.config["agent"]["paths"]
    repo.save()
    for name, target in {"gone": "nowhere", "back": ".", "loop": "loop"}.items():
        (repo.root / name).symlink_to(target)
    repo.commit("links")
    assert repo.compare()[1]["verdict"] == "unchanged"
    repo.behave(".", note="x")
    assert repo.compare()[1]["verdict"] == "pass"


def test_a_file_that_cannot_be_read_does_not_stop_the_comparison(repo):
    secret = repo.root / "secret.txt"
    secret.write_text("x")
    repo.commit("secret")
    secret.chmod(0)
    if os.access(secret, os.R_OK):
        pytest.skip("this user can read everything")
    _, report = repo.compare()
    assert (report["verdict"], report["unwatched"]) == ("unchanged", ["secret.txt"])


def test_another_commit_of_a_submodule_is_another_version(repo, tmp_path):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    git(prompts, "init")
    git(prompts, "commit", "--allow-empty", "-m", "one")
    git(repo.root, "submodule", "add", str(prompts), "prompts")
    del repo.config["agent"]["paths"]
    repo.save()
    repo.commit("prompts from another repository")
    assert repo.compare()[1]["verdict"] == "unchanged"
    git(repo.root / "prompts", "commit", "--allow-empty", "-m", "two")
    assert repo.compare()[1]["verdict"] == "pass"
