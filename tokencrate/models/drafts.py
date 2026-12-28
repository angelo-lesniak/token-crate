"""Draft a weights manifest from what the Hub reports about a GGUF file
and what the file's own header says."""

from __future__ import annotations

import fnmatch
import http.client
import json
import re
import urllib.error
import urllib.parse
from pathlib import PurePosixPath

from .. import TokenCrateError, warn
from ..names import SHA1_RE, relative_path
from . import gguf
from .hub import HUB_URL, hub_json, open_url, resolve_url
from .manifest import REPOSITORY_RE, SPLIT_RE

# How much of the main file the draft reads for its header. The tokenizer
# arrays make up most of a header; the large vocabularies take about 10 MB.
HEADER_LIMIT = 32 * 1024 * 1024
# What of the header's architecture name goes into the draft's comments.
ARCHITECTURE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def comment(text: str) -> str:
    return "\n".join(f"# {line}" for line in text.splitlines())


def toml_string(value: str) -> str:
    # A JSON string is a TOML one but for DEL, which TOML wants escaped.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007F")


def read_head(repository: str, revision: str, source: str, token: str | None) -> gguf.Header:
    """The header of a pinned file, from a ranged read of its first bytes."""
    url = resolve_url(repository, revision, source)
    with open_url(url, {"Range": f"bytes=0-{HEADER_LIMIT - 1}"}, token) as response:
        return gguf.read_header(response, HEADER_LIMIT)


def header_lines(header: gguf.Header, parts: int = 1) -> list[str]:
    """The `mtp` line from the header, after comments that say why, and the
    architecture and embedded chat template for the maintainer to check.
    `header` is the first of `parts` files; the others are not read."""
    architecture = header.metadata.get("general.architecture")
    if not isinstance(architecture, str) or not ARCHITECTURE_RE.fullmatch(architecture):
        architecture = ""
    layers = header.metadata.get(f"{architecture}.nextn_predict_layers") if architecture else None
    if not isinstance(layers, int) or isinstance(layers, bool):
        layers = 0
    nextn = sum(".nextn." in name for name in header.tensor_names)
    lines = [f"# The GGUF header names the architecture {architecture or '(none)'}."]
    if not isinstance(header.metadata.get("tokenizer.chat_template"), str):
        lines.append("# The GGUF embeds no chat template; see chat_template_file.")
    if layers > 0:
        lines.append(f"# MTP: the header sets {architecture}.nextn_predict_layers = {layers}.")
    elif nextn:
        lines.append(f"# MTP: {nextn} nextn tensors in {'this file' if parts == 1 else 'part 1'}.")
    else:
        where = "this file" if parts == 1 else f"part 1 of {parts} (the others were not read)"
        lines.append(f"# No MTP: no nextn_predict_layers in the header and no nextn tensors in {where}.")
    lines.append(f"mtp = {'true' if layers > 0 or nextn else 'false'}")
    return lines


def mtp_lines(repository: str, revision: str, source: str, token: str | None, parts: int) -> list[str]:
    try:
        return header_lines(read_head(repository, revision, source, token), parts)
    except urllib.error.HTTPError as error:
        reason = f"HTTP {error.code}"
    except (gguf.HeaderError, TokenCrateError) as error:
        reason = str(error)
    except (OSError, http.client.HTTPException) as error:
        reason = f"could not reach Hugging Face ({type(error).__name__})"
    # One line, whatever a redirect's URL in the message carries.
    reason = " ".join(reason.split())
    warn(f"weights draft: the GGUF header of {source} was not read: {reason}")
    return [
        f"# The GGUF header was not read: {reason}.",
        "# Set mtp = true when the GGUF contains multi-token-prediction heads.",
        "mtp = false",
    ]


def draft(spec: str, token: str | None) -> str:
    match = re.fullmatch(r"hf:(?P<repository>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+):(?P<file>\S+)", spec)
    if match is None or not REPOSITORY_RE.fullmatch(match.group("repository")):
        raise TokenCrateError("draft needs hf:<owner>/<repository>:<file.gguf>")
    repository = match.group("repository")
    wanted = relative_path(match.group("file"), "file", "draft")
    if not wanted.endswith(".gguf"):
        raise TokenCrateError("draft only supports GGUF files")
    encoded = urllib.parse.quote(repository, safe="/")
    payload = hub_json(f"{HUB_URL}/api/models/{encoded}/revision/main?blobs=true", token)
    revision = payload.get("sha")
    if not isinstance(revision, str) or not SHA1_RE.fullmatch(revision):
        raise TokenCrateError("Hugging Face did not report a commit for the main branch")
    siblings = {
        item["rfilename"]: item
        for item in payload.get("siblings") or []
        if isinstance(item, dict) and isinstance(item.get("rfilename"), str)
    }
    if wanted not in siblings:
        raise TokenCrateError(f"{wanted} is not in {repository} at {revision}")
    card_data = payload.get("cardData") or {}
    license_id = card_data.get("license") if isinstance(card_data, dict) else None
    base_model = card_data.get("base_model") if isinstance(card_data, dict) else None
    if isinstance(base_model, list):
        base_model = base_model[0] if base_model else None

    def row(role: str, filename: str) -> str:
        item = siblings[filename]
        lfs = item.get("lfs") or {}
        size = item.get("size") or lfs.get("size")
        digest = lfs.get("sha256")
        return "\n".join(
            [
                "[[file]]",
                f"role = {toml_string(role)}",
                f"repository = {toml_string(repository)}",
                f"revision = {toml_string(revision)}",
                f"source = {toml_string(filename)}",
                # Quoted so the draft parses and fails per field, not per file.
                f"size = {size}" if isinstance(size, int) else 'size = "TODO"',
                f"sha256 = {toml_string(digest)}" if isinstance(digest, str) else 'sha256 = "TODO"',
            ]
        )

    rows = [row("main", wanted)]
    split_match = SPLIT_RE.fullmatch(PurePosixPath(wanted).name)
    if split_match is not None:
        if split_match.group("index") != "00001":
            raise TokenCrateError("weights draft requires the first shard (00001) of a split GGUF")
        total = int(split_match.group("total"))
        directory = PurePosixPath(wanted).parent
        for index in range(2, total + 1):
            part = f"{split_match.group('stem')}-{index:05d}-of-{total:05d}.gguf"
            candidate = (directory / part).as_posix() if str(directory) != "." else part
            if candidate not in siblings:
                raise TokenCrateError(f"split part is missing from the repository: {candidate}")
            rows.append(row("split", candidate))
    # A projector is a separate download that every profile of the weights
    # then loads, so the draft offers each one commented out.
    projectors = sorted(name for name in siblings if fnmatch.fnmatchcase(PurePosixPath(name).name, "*mmproj*.gguf"))
    offered = [comment(row("mmproj", name)) for name in projectors]
    if offered:
        offered[0] = (
            "# Multimodal projectors: uncomment one, and every profile of these weights"
            " loads it unless it sets mmproj = false.\n" + offered[0]
        )

    license_label = license_id or "license"
    header = [
        "schema = 1",
        f"description = {toml_string(f'TODO: describe {repository} {PurePosixPath(wanted).name}')}",
        # An empty upstream_model is accepted; "TODO" is not.
        f"upstream_model = {toml_string(base_model)}" if isinstance(base_model, str) else 'upstream_model = ""',
        f"model_card = {toml_string(f'https://huggingface.co/{repository}/blob/{revision}/README.md')}",
        *mtp_lines(repository, revision, wanted, token, len(rows)),
        "",
        "[[license]]",
        f"name = {toml_string(f'TODO: {license_label} ({repository})')}",
        f"url = {toml_string(f'https://huggingface.co/{repository}/blob/{revision}/README.md')}",
        "",
    ]
    return "\n".join(header) + "\n\n".join(rows + offered) + "\n"
