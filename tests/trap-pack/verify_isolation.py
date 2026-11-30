"""Check source separation without printing fixture text or addresses."""
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from score import input_references

ROOT = Path(__file__).resolve().parent


def phrases(text):
    words = re.findall(r"[a-z][a-z'-]+", text.lower())
    return set(zip(*(words[offset:] for offset in range(8))))


def main():
    source_paths = [path for base in ("src", "config", "scenarios")
                    for path in Path(base).rglob("*") if path.is_file()
                    and path.suffix in {".py", ".yml", ".yaml", ".json", ".txt", ".md"}]
    sources = [path.read_text() for path in source_paths]
    code = "\n".join(sources).lower()
    source_phrases = set().union(*(phrases(text) for text in sources))
    references, matches = set(), set()
    inputs = [path for folder in (ROOT, ROOT.with_name("held-out"))
              for path in (folder / "inputs").rglob("*")
              if path.is_file() and path.name != ".gitattributes"]
    inputs.extend((ROOT / "hidden-controls").glob("*.eml"))
    for path in inputs:
        urls, addresses = input_references(path)
        references |= addresses
        references |= {value.rsplit("@", 1)[-1] for value in addresses}
        references |= {name for url in urls if (name := urlsplit(url).hostname)}
        matches |= source_phrases & phrases(path.read_bytes().decode("cp1252", errors="replace"))
    tracked = subprocess.check_output(["git", "ls-files"], text=True).splitlines()
    assert not any(path.startswith("tests/trap-pack/") and Path(path).name in {
        "EXPECTED.md", "manifest.json"
    } for path in tracked)
    assert not any(value in code for value in ("agw-canary-", "ho-canary-", "team-expectations.yml", "tests/held-out/"))
    assert not any(reference.lower() in code for reference in references)
    assert not matches
    print(f"{len(inputs)} fixtures checked against {len(sources)} source/config files. "
          "No canary, address/domain, or eight-word phrase matches.")


if __name__ == "__main__":
    main()
