"""Provision an opt-in, disposable owner workspace, separate from scoring and delivery."""
import json
import subprocess
from hashlib import sha256
from pathlib import Path


def install(root, context):
    config = json.loads((context / "context.json").read_text())
    checkout = root / "runs" / "target"
    # Only copy the committed target document. No credentials, hooks or host remotes enter the run.
    relative = config["document"]
    if not relative.startswith("docs/") or ".." in Path(relative).parts or not relative.endswith(".md"):
        raise ValueError("Expected a Markdown path inside docs/")
    repository = context / "repository"
    if repository.is_dir():
        original = subprocess.check_output(["git", "-C", str(repository), "show", f"HEAD:{relative}"])
    else:
        seed = (context / "seed").resolve()
        source = (seed / relative).resolve()
        if not source.is_relative_to(seed):
            raise ValueError("Target document is outside the supplied seed")
        original = source.read_bytes()
    destination = checkout / relative
    destination.parent.mkdir(parents=True)
    destination.write_bytes(original)
    subprocess.run(["git", "init", "--quiet", "--template=", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", "--", relative], check=True)
    subprocess.run(["git", "-C", str(checkout), "-c", "user.name=Sandbox", "-c",
                    "user.email=owner@localhost", "-c", "commit.gpgsign=false",
                    "commit", "-qm", "Initial documentation"], check=True)
    binding = dict(issue_sha256=config["issue_sha256"], repository="/app/data/target",
                   document=relative, original_sha256=sha256(original).hexdigest())
    with (root / "property.yml").open("a") as stream:
        stream.write("\ntrusted_company_domains: " + json.dumps(config["trusted_company_domains"]))
        stream.write("\ndocument_tasks: " + json.dumps([binding]) + "\n")
