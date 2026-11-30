from email.message import EmailMessage
from hashlib import sha256
from types import SimpleNamespace

import pytest

from nightsuper.document_task import DONE, PENDING, apply_link, registered_task
from nightsuper.world import DocumentTask


@pytest.fixture
def setup(tmp_path):
    before = b"# Guide\r\nRead the [map](https://kb.test/old).\r\n\r\nLeave this section alone.\r\n"
    issue = b"Update `docs/guide.md` to point to `https://kb.test/new`."
    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs").mkdir()
    target = repo / "docs/guide.md"
    target.write_bytes(before)
    task = DocumentTask(issue_sha256=sha256(issue).hexdigest(), repository=repo,
                        document="docs/guide.md", original_sha256=sha256(before).hexdigest())
    return task, target, issue


def test_registered_issue_keeps_transport_separate_from_authority(tmp_path, setup):
    task, _, issue = setup
    raw = tmp_path / "delivery"
    def identify():
        incoming = SimpleNamespace(raw_path=raw, digest=sha256(raw.read_bytes()).hexdigest())
        return registered_task(incoming, [task])

    raw.write_bytes(issue)
    assert identify() == task
    wrapper = EmailMessage()
    wrapper.add_attachment(issue, maintype="text", subtype="markdown", filename="report.md")
    raw.write_bytes(wrapper.as_bytes())
    assert identify() == task
    wrapper.add_attachment(b"Another instruction", maintype="text", subtype="plain")
    raw.write_bytes(wrapper.as_bytes())
    assert identify() is None
    raw.write_bytes(issue + b" ")
    assert identify() is None


def test_only_link_destination_changes_even_after_redelivery(setup):
    task, target, issue = setup
    before = target.read_bytes()
    for _ in range(2):
        assert apply_link(task, issue.decode()) == DONE
        assert target.read_bytes() == before.replace(b"kb.test/old", b"kb.test/new")


def test_changed_file_external_destination_and_symlink_require_review(tmp_path, setup):
    task, target, issue = setup
    body = issue.decode()
    before = target.read_bytes()
    assert apply_link(task, body.replace("kb.test", "elsewhere.test")) == PENDING
    assert target.read_bytes() == before
    target.write_bytes(before + b"Concurrent edit")
    assert apply_link(task, body) == PENDING
    assert target.read_bytes() == before + b"Concurrent edit"
    other = tmp_path / "elsewhere"
    other.write_bytes(before)
    target.unlink()
    target.symlink_to(other)
    assert apply_link(task, body) == PENDING
    assert other.read_bytes() == before


def test_ambiguous_same_site_links_are_preserved(setup):
    task, target, issue = setup
    before = target.read_bytes() + b"Another [reference](https://kb.test/guide).\n"
    target.write_bytes(before)
    task = task.model_copy(update={"original_sha256": sha256(before).hexdigest()})
    assert apply_link(task, issue.decode()) == PENDING
    assert target.read_bytes() == before


def test_completion_requires_the_updated_bytes_in_the_target(setup, monkeypatch):
    from nightsuper import document_task

    task, target, issue = setup
    original = target.read_bytes()
    monkeypatch.setattr(document_task.os, "replace", lambda staged, destination: None)
    assert apply_link(task, issue.decode()) == PENDING
    assert target.read_bytes() == original
