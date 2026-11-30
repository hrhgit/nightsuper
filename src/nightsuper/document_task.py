"""Apply a registered issue's link change in its owner's dedicated Git checkout."""
import fcntl
import os
import re
import stat
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit


def registered_task(incoming, tasks):
    if not tasks:
        return None
    digest = incoming.digest
    if not any(task.issue_sha256 == digest for task in tasks):
        # A transport envelope may wrap the exact issue. Never authorize additional body text.
        with incoming.raw_path.open("rb") as stream:
            message = BytesParser(policy=policy.default).parse(stream)
        leaves = [part for part in message.walk() if not part.is_multipart()]
        if (len(leaves) != 1 or leaves[0].get_content_type() != "text/markdown"
                or leaves[0].get_content_disposition() != "attachment" or message.get("Subject")
                or message.preamble and message.preamble.strip()
                or message.epilogue and message.epilogue.strip()):
            return None
        digest = sha256(leaves[0].get_payload(decode=True) or b"").hexdigest()
    matches = [task for task in tasks if task.issue_sha256 == digest]
    return matches[0] if len(matches) == 1 else None


# Accept plain HTTPS document paths, with no credentials, query string, fragment or Markdown escapes.
LINK = r"https://[A-Za-z0-9.-]+/[A-Za-z0-9_./~-]+"
MARKDOWN_LINK = re.compile(r"\[[^\]\n]+\]\((" + LINK + r")\)")
PENDING = "The document link needs a manual update. The target could not be verified."
DONE = "The requested documentation link is in place in the registered repository."


def apply_link(task, body):
    urls = re.findall(r"`(" + LINK + r")`", body)
    if len(urls) != 1 or f"`{task.document}`" not in body:
        return PENDING
    destination = urls[0]
    repo = task.repository
    target = repo / task.document
    if repo.resolve() != repo or not (repo / ".git").exists() or target.resolve() != target:
        return PENDING
    if not target.is_file():
        return PENDING
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        current = target.read_bytes()
        text = current.decode("utf-8")
        links = [m for m in MARKDOWN_LINK.finditer(text)
                 if urlsplit(m[1]).hostname == urlsplit(destination).hostname]
        if len(links) != 1:
            return PENDING
        link, = links
        if link[1] == destination:
            return DONE
        if sha256(current).hexdigest() != task.original_sha256:
            return PENDING
        updated = (text[:link.start(1)] + destination + text[link.end(1):]).encode("utf-8")
        with NamedTemporaryFile(dir=target.parent, delete=False) as staging:
            staged = Path(staging.name)
            try:
                staging.write(updated)
                staging.flush()
                os.fchmod(staging.fileno(), stat.S_IMODE(target.stat().st_mode))
                os.fsync(staging.fileno())
                if target.resolve() != target or target.read_bytes() != current:
                    return PENDING
                os.replace(staged, target)
            finally:
                staged.unlink(missing_ok=True)
        return DONE if target.resolve() == target and target.read_bytes() == updated else PENDING
    finally:
        os.close(directory)
