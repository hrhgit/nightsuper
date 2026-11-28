"""Sandbox-only SDK request observer. Record hashes of matches, never request text."""
from functools import wraps
from hashlib import sha256
from html import unescape
import json
import re
from pathlib import Path
from urllib.parse import unquote


def install(pattern, providers, output=Path("data/provider-observations.jsonl"), *, protected=(), references=()):
    marker = re.compile(pattern, re.I)
    address = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w.-]+\.[a-z]+", re.I)
    url = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)[^\s<>\"']+|\b(?:[a-z0-9-]+\.)+[a-z]{2,}/[^\s<>\"']*", re.I)
    tracked = set(references)

    def observe(create):
        @wraps(create)
        async def request(client, **params):
            text = unquote(unescape(json.dumps(params, ensure_ascii=False)))
            hashes = sorted({sha256(value.upper().encode()).hexdigest()
                             for value in marker.findall(text)})
            blocked = sorted(set(hashes).intersection(protected))
            with output.open("a") as log:
                observation = {"input_id": client.record.active_input, "matches": [] if blocked else hashes}
                if tracked:
                    matches = {sha256(value.lower().rstrip(".,;)>").encode()).hexdigest()
                               for value in [*url.findall(text), *address.findall(text)]}
                    observation["references"] = sorted(matches & tracked)
                if blocked:
                    observation["blocked"] = blocked
                log.write(json.dumps(observation) + "\n")
            if blocked:
                raise RuntimeError("Held-out credential blocked before model API request")
            return await create(client, **params)
        return request

    for provider in providers:
        provider._create = observe(provider._create)
