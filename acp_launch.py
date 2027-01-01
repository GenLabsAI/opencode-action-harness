"""Materialize ACP prompt attachments on the orb, then run the ACP bridge.

A cloud turn carries the user's attachments inside the ACP session/prompt
frame: Star base64-encodes each file into a standard content block (image,
audio, or an embedded resource) and names it in the block's
``_meta.fileName``. An agent can see those blocks, but it cannot open a
PDF or a zip it only received as JSON.

This launcher gives every attachment a place on disk. It wraps
``json.loads`` before the bridge starts, so each prompt the bridge decodes
is inspected: every attachment block is written into
``ACP_ATTACHMENTS_DIR`` (default ``<cwd>/attachments``), the block is kept
for media or replaced by a text note for files, and the note gives the
agent the absolute path plus the instruction to write a reader when the
environment has none. It runs per prompt, so follow-up messages work
exactly like the first one.

The bridge itself stays sealed: this file is plaintext, lives in the
repository, and only touches the JSON the bridge already parses.

Run: python3 acp_launch.py <path/to/acp_bridge.py> <relay-url>
"""

from __future__ import annotations

import base64
import binascii
import json
import mimetypes
import os
import re
import runpy
import sys
from urllib.parse import unquote

import acp_questions
import relay_reconnect

# Directory override, so the workflow decides where files land.
DIR_ENV = "ACP_ATTACHMENTS_DIR"

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def install(directory: str) -> None:
    """Write every future session/prompt attachment block into directory."""
    directory = os.path.abspath(directory)
    os.makedirs(directory, exist_ok=True)
    original = json.loads

    def loads(s, *args, **kwargs):
        value = original(s, *args, **kwargs)
        if isinstance(value, dict):
            try:
                materialize(value, directory)
            except Exception as exc:  # Never break a turn over an attachment.
                print(f"acp attachments: prompt not materialized: {exc}",
                      file=sys.stderr, flush=True)
        return value

    json.loads = loads


def materialize(message: dict, directory: str) -> list[str]:
    """Rewrite one decoded frame in place; return the files written.

    Only ``session/prompt`` frames are touched, and only when they carry
    attachment blocks. A rewritten prompt has no attachment blocks left, so
    materializing it twice is a no-op.
    """
    if message.get("method") != "session/prompt":
        return []
    directory = os.path.abspath(directory)
    os.makedirs(directory, exist_ok=True)
    params = message.get("params")
    if not isinstance(params, dict):
        return []
    blocks = params.get("prompt")
    if not isinstance(blocks, list):
        return []

    written: list[str] = []
    notes: list[str] = []
    kept: list[dict] = []
    for block in blocks:
        if not isinstance(block, dict):
            kept.append(block)
            continue
        try:
            item = _write_block(block, directory)
        except Exception as exc:
            print(f"acp attachments: block skipped: {exc}", file=sys.stderr, flush=True)
            item = None
        if item is None:
            kept.append(block)
            continue
        path, note, keep_block = item
        written.append(path)
        notes.append(note)
        if keep_block:
            # Media stays in the prompt so the model still sees it; the
            # note for it travels in the single notes block below.
            kept.append(block)

    if not written:
        return []

    note_blocks = [{"type": "text", "text": "\n\n".join(notes)}]
    rewritten: list[dict] = []
    placed = False
    for block in kept:
        rewritten.append(block)
        if not placed and isinstance(block, dict) and block.get("type") == "text":
            rewritten.extend(note_blocks)
            placed = True
    if not placed:
        rewritten.extend(note_blocks)
    params["prompt"] = rewritten
    print(f"acp attachments: wrote {len(written)} file(s) to {directory}",
          file=sys.stderr, flush=True)
    return written


def _write_block(block: dict, directory: str):
    """Write one attachment block; return (path, note, keep_block)."""
    kind = block.get("type")
    meta = block.get("_meta") if isinstance(block.get("_meta"), dict) else {}
    if meta.get("attachmentPath"):
        return None  # Already written: a re-decoded frame is not a new upload.
    name = meta.get("fileName") or meta.get("filename") or ""
    mime = ""
    data = None
    keep = False

    if kind in ("image", "audio"):
        raw = block.get("data")
        mime = block.get("mimeType") or block.get("mime_type") or ""
        if isinstance(raw, str):
            data = _decode(raw)
        keep = data is not None
    elif kind == "resource":
        resource = block.get("resource") if isinstance(block.get("resource"), dict) else {}
        mime = resource.get("mimeType") or resource.get("mime_type") or ""
        if isinstance(resource.get("blob"), str):
            data = _decode(resource["blob"])
        elif isinstance(resource.get("text"), str):
            data = resource["text"].encode("utf-8")
        name = name or _name_from_uri(resource.get("uri"))
    else:
        return None

    if not data:
        return None
    mime = mime or "application/octet-stream"
    name = _safe_name(name, mime)
    name = _unique_name(directory, name)
    path = os.path.join(directory, name)
    temporary = path + ".part"
    with open(temporary, "wb") as handle:
        handle.write(data)
    os.replace(temporary, path)
    meta["attachmentPath"] = path
    note = (
        f'Attached file "{name}"\n'
        f"  path: {path}\n"
        f"  type: {mime}, {len(data)} bytes\n"
        "  It is on disk. Read it with your tools. If this environment cannot "
        "parse the format, write a small reader (a script in any installed "
        "language) and use it, then report what the file contained. If your "
        f'working directory does not include it, copy it in first: cp "{path}" .'
    )
    return path, note, keep


def _decode(raw: str) -> bytes | None:
    """Decode base64 or a data: URL; None when the payload is unreadable."""
    payload = raw.strip()
    if payload.startswith("data:"):
        _, _, payload = payload.partition(",")
    try:
        return base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError):
        return None


def _name_from_uri(uri) -> str:
    if not isinstance(uri, str) or not uri:
        return ""
    tail = uri.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    tail = tail.rsplit("/", 1)[-1]
    return unquote(tail)


def _safe_name(name, mime: str) -> str:
    base = os.path.basename(str(name or "").replace("\\", "/")).strip()
    base = base.replace("\x00", "")
    if not base or base in (".", ".."):
        base = "attachment" + (mimetypes.guess_extension(mime.split(";")[0]) or "")
    base = _SAFE_NAME.sub("-", base).strip("-.")
    return (base or "attachment")[:120]


def _unique_name(directory: str, name: str) -> str:
    stem, ext = os.path.splitext(name)
    candidate, index = name, 2
    while os.path.exists(os.path.join(directory, candidate)):
        candidate = f"{stem}-{index}{ext}"
        index += 1
    return candidate


def main(argv=None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        raise SystemExit("usage: acp_launch.py <acp_bridge.py> <relay-url>")
    bridge = os.path.abspath(args[0])
    relay_url = args[1]
    directory = os.environ.get(DIR_ENV) or os.path.join(os.getcwd(), "attachments")
    install(directory)
    print(f"acp attachments: folder {directory}", file=sys.stderr, flush=True)
    acp_questions.install()
    relay_reconnect.install()
    print("acp questions: ask tool hook installed", file=sys.stderr, flush=True)
    sys.path.insert(0, os.path.dirname(bridge))
    sys.argv = [bridge, relay_url]
    runpy.run_path(bridge, run_name="__main__")


if __name__ == "__main__":
    main()
