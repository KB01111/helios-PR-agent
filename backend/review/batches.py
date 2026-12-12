"""Bounded review prompts and reusable outputs for large diffs."""
from __future__ import annotations

import hashlib
import json

from .diff import DiffFile


def plan_batches(files: list[tuple[DiffFile, str]], budget: int) -> tuple[list[str], int]:
    """Keep numbered lines intact, repeating the file header at each split."""
    batches: list[str] = []
    current = ""
    omitted = 0
    for file, text in files:
        header, separator, body = text.partition("\n@@") if file.hunks else text.partition("\n")
        header += "\n"
        if file.hunks and separator:
            body = "@@" + body
        leading = header
        hunk = ""
        for line in body.splitlines(keepends=True):
            if line.startswith("@@"):
                hunk = line
            prefix = header + (hunk if not line.startswith("@@") else "")
            if len(prefix) + len(line) > budget:
                omitted += 1
                continue
            if len(current) + len(leading) + len(line) > budget:
                if current:
                    batches.append(current)
                current = ""
                leading = prefix
            current += leading + line
            leading = ""
        if leading == header and not body:
            if len(header) > budget:
                omitted += 1
                continue
            if current and len(current) + len(header) > budget:
                batches.append(current)
                current = ""
            current += header
    if current:
        batches.append(current)
    return batches, omitted


def batch_cache_key(*inputs: object) -> str:
    payload = json.dumps(inputs, sort_keys=True, default=str)
    return "review-batch:v1:" + hashlib.sha256(payload.encode()).hexdigest()


def stage_cache_key(stage: str, *inputs: object) -> str:
    """Checkpoint key for one pipeline stage. Callers include the run id so a replayed run reuses its own
    paid LLM output while a fresh run on the same head is analysed again."""
    payload = json.dumps(inputs, sort_keys=True, default=str)
    return f"review-stage:v1:{stage}:" + hashlib.sha256(payload.encode()).hexdigest()
