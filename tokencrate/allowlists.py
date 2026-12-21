"""Allowlists: the hosts a filtered session reaches through its proxy.

An *allowlist* (config/allowlists/<name>.toml, local/allowlists/<name>.toml)
names hosts with a class that says what reaching them gives away, and the
lines of the cloud keys file a `--cloud` session reaching them gets (`keys`,
a provider's key variable; `keyfiles.session_cloud_keys`). `--egress`
and `--cloud` take `report` (every host, logged) or a comma-separated list
of allowlists, features (their `egress` key), and hosts; `resolve` turns
that value into a `Policy`, and
`session_conf` renders the part of the session proxy's Squid configuration
(services/egress/squid.conf) that differs per session. `learn` writes a
private list of the hosts a project's session reached, from its proxy log
(`egresslog`).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from . import TokenCrateError, egresslog, features
from .agenthome import agent_home_name
from .files import write_atomic
from .names import description as read_description
from .names import names_list, read_toml

ALLOWLISTS_DIR = "allowlists"
# What reaching a class of host gives away, as the start prints it.
CLASSES = {
    "downloads": "downloads only",
    "uploads": "uploads possible with a credential",
    "full": "equivalent to full egress",
}
UNCLASSIFIED = "unclassified (treat as equivalent to full egress)"
# The source of the hosts a value names itself.
NAMED_HOSTS = "named hosts"
RESERVED = features.EGRESS_RESERVED
# `all`, the unproxied route out, is retired; it stays reserved, so no
# allowlist or feature takes the name and the refusal names the way out.
ALL_RETIRED = (
    "--egress all and --cloud all are retired: report is the widest mode (every public host name through the "
    "session proxy, logged). SSH remotes, other ports, UDP, LAN, and host services stay on the host"
)
LIST_NAME_RE = features.EGRESS_NAME_RE
# A `keys` entry: a variable of the cloud keys file, spelled the way the
# entrypoint accepts one; a Git token belongs in the Git tokens file.
KEY_NAME_RE = re.compile(r"^(?!GIT_TOKEN_)[A-Z][A-Z0-9_]*$")
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# A lowercase DNS name with at least one dot and a top-level label that
# starts with a letter, as every top-level domain does, so no IPv4 literal
# in any notation; `:`, `/`, `[`, and a trailing dot fail it too, so no
# IPv6 literal, CIDR range, or port.
HOST_RE = re.compile(rf"^(?:\*\.)?(?:{LABEL}\.)+(?=[a-z]){LABEL}$")
# Shared hosting and storage: anyone can publish below these, so a wildcard
# over one, or over a name above one, admits every tenant's host (the
# bypass review of filtered egress).
SHARED_SUFFIXES = (
    "amazonaws.com",
    "cloudfront.net",
    "blob.core.windows.net",
    "azurewebsites.net",
    "r2.dev",
    "workers.dev",
    "pages.dev",
    "trycloudflare.com",
    "vercel.app",
    "netlify.app",
    "herokuapp.com",
    "github.io",
    "githubusercontent.com",
    "storage.googleapis.com",
    "appspot.com",
    "run.app",
    "web.app",
    "firebaseapp.com",
    "digitaloceanspaces.com",
    "hf.space",
    "nip.io",
    "sslip.io",
)
# The second-level labels a country registry sells names below (co.uk,
# com.au): a wildcard over `<label>.<two letters>` admits every
# registrant there. Not the public suffix list; enough to refuse a typo.
PUBLIC_SECOND_LEVELS = ("ac", "co", "com", "edu", "gov", "net", "org")
# Squid refuses a rule that names an undefined ACL and warns about an empty
# one, so every session defines the ACLs squid.conf's rules name; this name
# stands in for an empty list (RFC 6761: `.invalid` never resolves).
NOTHING = "tokencrate.invalid"
# The forward proxy's port, and where the proxy container writes its log
# (compose/session-proxy.yaml binds the host file there).
FORWARD_PORT = 3128
LOG_TARGET = "/var/log/tokencrate/egress.jsonl"


def host(value: object, context: str, *, allow: bool = True) -> str:
    """One host as a list or an --egress value names it: a lowercase DNS
    name with a dot, optionally `*.`-prefixed (every name below it and the
    name itself, so `*.` needs two labels after it); an allowed wildcard
    may not cover shared hosting or a country's public second level."""
    if not isinstance(value, str) or not HOST_RE.fullmatch(value) or len(value) > 253:
        raise TokenCrateError(
            f"{context}: {value!r} is not a host name (lowercase letters, digits, hyphens, and dots, optionally "
            "*.-prefixed; no address, port, or trailing dot)"
        )
    if not (allow and value.startswith("*.")):
        return value
    suffix = value.removeprefix("*.")
    shared = next(
        (item for item in SHARED_SUFFIXES if f".{suffix}".endswith(f".{item}") or f".{item}".endswith(f".{suffix}")),
        "",
    )
    labels = suffix.split(".")
    if not shared and len(labels) == 2 and labels[0] in PUBLIC_SECOND_LEVELS and len(labels[1]) == 2:
        shared = suffix
    if shared:
        raise TokenCrateError(f"{context}: {value} covers {shared}, where anyone can publish; name the host")
    return value


def covered(name: str, hosts: list[str]) -> bool:
    """Whether another entry of `hosts` already admits `name`."""
    bare = name.removeprefix("*.")
    return any(
        other != name and other.startswith("*.") and (bare == other[2:] or bare.endswith("." + other[2:]))
        for other in hosts
    )


def minimal(hosts: list[str]) -> tuple[str, ...]:
    """The hosts once each, without a name a wildcard already covers."""
    unique = list(dict.fromkeys(hosts))
    return tuple(name for name in unique if not covered(name, unique))


@dataclass(frozen=True)
class Allowlist:
    name: str
    description: str
    # A key of CLASSES.
    kind: str
    hosts: tuple[str, ...]
    deny: tuple[str, ...] = ()
    origin: str = "config"
    keys: tuple[str, ...] = ()


def read_allowlist(path: Path, origin: str) -> Allowlist:
    name = path.stem
    if not LIST_NAME_RE.fullmatch(name):
        raise TokenCrateError(f"unsafe allowlist filename: {path.name}")
    context = f"allowlist {name}"
    if name in RESERVED:
        raise TokenCrateError(f"{context}: {name} is a reserved --egress value")
    document = read_toml(path, {"schema", "description", "class", "hosts", "deny", "keys"}, context)
    description = read_description(document, context)
    kind = document.get("class")
    if kind not in CLASSES:
        raise TokenCrateError(f"{context}: class must be one of: {', '.join(CLASSES)}")
    # names_list checks the shape; `host` the rules a name list cannot.
    hosts = [host(item, context) for item in names_list(document, "hosts", context, re.compile(".+"), "host")]
    if not hosts:
        raise TokenCrateError(f"{context}: hosts must name at least one host")
    deny = [
        host(item, context, allow=False) for item in names_list(document, "deny", context, re.compile(".+"), "host")
    ]
    keys = names_list(document, "keys", context, KEY_NAME_RE, "cloud keys variable other than GIT_TOKEN_*")
    return Allowlist(name, description, kind, minimal(hosts), minimal(deny), origin, keys)


def catalog(root: Path) -> dict[str, Allowlist]:
    """The allowlists under config/allowlists and local/allowlists, by name;
    a name in both, or the name of a feature, is refused."""
    found: dict[str, Allowlist] = {}
    for origin in ("config", "local"):
        directory = root / origin / ALLOWLISTS_DIR
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.toml"), key=lambda item: item.stem):
            entry = read_allowlist(path, origin)
            if entry.name in found:
                raise TokenCrateError(
                    f"allowlist {entry.name} exists in both config/{ALLOWLISTS_DIR} and local/{ALLOWLISTS_DIR}"
                )
            if features.entry_directories(root, entry.name):
                raise TokenCrateError(f"allowlist {entry.name} has the name of a feature; rename it")
            found[entry.name] = entry
    return dict(sorted(found.items()))


def check(root: Path) -> dict[str, Allowlist]:
    """The catalog, after every feature's `egress` key resolves in it."""
    lists = catalog(root)
    for name, entry in features.catalog(root).items():
        if unknown := [item for item in entry.egress if item not in lists]:
            raise TokenCrateError(f"feature {name}: egress names an unknown allowlist: {', '.join(unknown)}")
    return lists


@dataclass(frozen=True)
class Grant:
    """One allowlist a start reaches, or the hosts it named itself (`kind`
    empty: unclassified), and the features that brought the list."""

    source: str
    kind: str
    hosts: tuple[str, ...]
    deny: tuple[str, ...] = ()
    via: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return self.source + (f" (feature {', '.join(self.via)})" if self.via else "")


@dataclass(frozen=True)
class Policy:
    """What one start may reach, through its proxy: `report` (every host,
    logged) or `filtered` (the grants' hosts, minus `deny`, which wins)."""

    mode: str
    grants: tuple[Grant, ...] = ()

    @property
    def hosts(self) -> tuple[str, ...]:
        return minimal([name for grant in self.grants for name in grant.hosts])

    @property
    def deny(self) -> tuple[str, ...]:
        return minimal([name for grant in self.grants for name in grant.deny])

    @property
    def keys(self) -> tuple[str, ...]:
        """The cloud keys variables of the grants' lists, each once."""
        return tuple(dict.fromkeys(name for grant in self.grants for name in grant.keys))


def tokens(value: str) -> list[str]:
    found = list(dict.fromkeys(token.strip() for token in value.split(",") if token.strip()))
    if not found:
        raise TokenCrateError(f"{value!r} names nothing; give report, or allowlists, features, and hosts")
    return found


def resolve(root: Path, value: str) -> Policy:
    """The policy of an --egress value (with --cloud's, joined): `all` is
    refused (ALL_RETIRED), every other token is checked, then `report`
    absorbs the lists. A token with a dot is a host, a bare word an
    allowlist or a feature with an `egress` key."""
    named = tokens(value)
    if "all" in named:
        raise TokenCrateError(ALL_RETIRED)
    lists: dict[str, Allowlist] | None = None
    grants: dict[str, Grant] = {}
    hosts: list[str] = []
    for token in named:
        if token in RESERVED:
            continue
        if "." in token:
            hosts.append(host(token, NAMED_HOSTS))
            continue
        if not LIST_NAME_RE.fullmatch(token):
            raise TokenCrateError(f"{token!r} is not an allowlist, a feature, or a host name")
        lists = catalog(root) if lists is None else lists
        if token in lists:
            entry = lists[token]
            grants.setdefault(token, Grant(token, entry.kind, entry.hosts, entry.deny, keys=entry.keys))
            continue
        if not features.entry_directories(root, token):
            raise TokenCrateError(f"unknown allowlist or feature: {token} (run: bash bin/tokencrate allowlists list)")
        feature = features.load_feature(root, token)
        if not feature.egress:
            raise TokenCrateError(f"feature {token} names no allowlist (egress key); name its hosts or an allowlist")
        for name in feature.egress:
            if name not in lists:
                raise TokenCrateError(f"feature {token}: egress names an unknown allowlist: {name}")
            entry = lists[name]
            previous = grants.get(name, Grant(name, entry.kind, entry.hosts, entry.deny, keys=entry.keys))
            grants[name] = Grant(name, entry.kind, entry.hosts, entry.deny, (*previous.via, token), entry.keys)
    if "report" in named:
        return Policy("report")
    # A named host a selected list already admits keeps that list's class.
    listed = [name for grant in grants.values() for name in grant.hosts]
    if extra := [name for name in minimal(hosts) if name not in listed and not covered(name, listed)]:
        grants[NAMED_HOSTS] = Grant(NAMED_HOSTS, "", tuple(extra))
    return Policy("filtered", tuple(grants.values()))


def squid_names(hosts: tuple[str, ...]) -> str:
    """Squid's dstdomain spelling: a leading dot matches the name and
    every name below it."""
    return " ".join(name[1:] if name.startswith("*.") else name for name in hosts)


@dataclass(frozen=True)
class Relay:
    """A model service the session proxy relays: its name (the http_port
    and cache_peer name squid.conf's relay ACLs know), the port the proxy
    listens on, and the host (the service's address or name) and port Squid
    sends to."""

    name: str
    port: int
    host: str
    target: int


def session_conf(policy: Policy | None, clients: list[str], relays: list[Relay]) -> str:
    """services/egress/squid.conf's include for one session: who may use
    the proxy, its listeners and their one peer each, the allowlist, and
    the log. `policy` None: a relay alone, which forwards nothing."""
    lines = [
        "# Rendered by bin/tokencrate for one session; do not edit (services/egress/squid.conf).",
        f"acl clients src {' '.join(clients)}",
    ]
    for relay in relays:
        lines += [
            f"http_port {relay.port} accel name={relay.name}",
            f"cache_peer {relay.host} parent {relay.target} 0 no-query no-digest originserver name={relay.name}",
            f"cache_peer_access {relay.name} allow relay_{relay.name}",
            f"cache_peer_access {relay.name} deny all",
        ]
    if policy is None:
        lines += [f"acl allowed dstdomain -n {NOTHING}", f"acl denied dstdomain -n {NOTHING}", "access_log none"]
    else:
        allowed = "dstdom_regex -n ." if policy.mode == "report" else f"dstdomain -n {squid_names(policy.hosts)}"
        lines += [
            f"http_port {FORWARD_PORT} name=forward",
            f"acl allowed {allowed}",
            f"acl denied dstdomain -n {squid_names(policy.deny) or NOTHING}",
            f"access_log stdio:{LOG_TARGET} logformat=tokencrate forward_port",
        ]
    return "\n".join(lines) + "\n"


def start_lines(policy: Policy, log: Path, peers: str = "") -> tuple[list[str], list[str]]:
    """What a filtered or report start prints, and what it warns about:
    each source with its class in words, the denied hosts, who else shares
    a network with the session (`peers`, in report mode part of the
    warning), and the log. A list of class
    `full` is a warning; named hosts say so on their own line."""
    if policy.mode == "report":
        return [], [
            "report mode: this session reaches every public host name through its proxy, "
            f"and the proxy logs each request's host to {log}" + (f"; {peers}." if peers else ".")
        ]
    lines = [f"Egress allowlist (the proxy logs each request's host to {log}):"]
    for grant in policy.grants:
        lines.append(f"  {grant.label}: {', '.join(grant.hosts)} - {CLASSES.get(grant.kind, UNCLASSIFIED)}")
    if policy.deny:
        lines.append(f"  denied: {', '.join(policy.deny)}")
    lines += [f"  peers: {peers}"] if peers else []
    full = [grant.label for grant in policy.grants if grant.kind == "full"]
    warnings = (
        [
            f"{' and '.join(full)} {'is' if len(full) == 1 else 'are'} equivalent to full egress: a process in this "
            "session can send the project, and the keys it can read, to an account there."
        ]
        if full
        else []
    )
    return lines, warnings


# Names that only a local network or no network answers (RFC 6761, 6762
# with the private suffixes its appendix G names, 7686, 8375's home.arpa
# under `arpa`, and `localdomain`): a learned list never holds them.
LOCAL_SUFFIXES = ("localhost", "localdomain", "local", "internal", "intranet", "private", "corp", "home", "lan")
LOCAL_SUFFIXES += ("arpa", "invalid", "test", "onion")
# The longest name `learn` writes: local/allowlists/<name>.toml stays far
# below a file system's 255-byte name limit.
LEARNED_NAME_LIMIT = 64
# A log cannot show what a host accepts, so a learned list claims nothing
# narrower (docs/privacy.md#allowlists).
LEARNED_CLASS = "full"
LEARNED_HEADER = f"""\
# Written by `bin/tokencrate allowlists learn` from {{logs}}.
# Review it before a start names it with --egress: remove every host the
# session should not reach. A log cannot show what a host accepts, so the
# class is {LEARNED_CLASS}; set downloads or uploads only when that holds for
# every host (docs/privacy.md#allowlists).
"""


def local_name(name: str) -> bool:
    return any(name == suffix or name.endswith(f".{suffix}") for suffix in LOCAL_SUFFIXES)


def learned_document(summaries: list[egresslog.Summary]) -> str:
    """The allowlist file of the hosts that answered the sessions of
    `summaries` with 2xx or 3xx (`egresslog.Entry.served`), sorted, each
    once, with class LEARNED_CLASS. Refused hosts, hosts that never
    answered so, and names a list cannot hold (an address, a local name)
    are comments only."""
    served = sorted({name for summary in summaries for name in summary.served})
    # A log's host has the shape of a name or an address; `*` is not in it.
    hosts = [name for name in served if HOST_RE.fullmatch(name) and len(name) <= 253 and not local_name(name)]
    logs = ", ".join(sorted(f"{summary.session}.jsonl" for summary in summaries))
    if not hosts:
        raise TokenCrateError(
            f"no host in {logs} answered with success or a redirect, so there is nothing to list; start a session "
            "with --egress report and let it reach the hosts it needs first"
        )
    sessions = f"session {summaries[0].session}" if len(summaries) == 1 else f"{len(summaries)} sessions"
    description = f"Hosts that {sessions} reached, learned on {time.strftime('%Y-%m-%d')}"
    lines = [
        LEARNED_HEADER.format(logs=logs) + "schema = 1",
        f"description = {json.dumps(description)}",
        f'class = "{LEARNED_CLASS}"',
        "hosts = [",
        *(f"  {json.dumps(name)}," for name in hosts),
        "]",
    ]
    refused = {name for summary in summaries for name in summary.refused}
    reached = {name for summary in summaries for name in summary.reached}
    for title, found in (
        ("Refused by the proxy", refused - set(served)),
        ("Answered only with an error, or not at all", reached - set(served)),
        ("Not a name a list holds (an address or a local name)", set(served) - set(hosts)),
    ):
        if found:
            lines += [f"# {title}, so not listed:", *(f"#   {name}" for name in sorted(found))]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Learned:
    """What `learn` wrote: the file, the list as the loader reads it, the
    logs it read, and their lines that were not the format's."""

    path: Path
    entry: Allowlist
    logs: tuple[Path, ...]
    skipped: int


def learn(
    root: Path, agents_dir: Path, project: Path, name: str, since: float | None = None, replace: bool = False
) -> Learned:
    """Write local/allowlists/<name>.toml (mode 0600) from the proxy logs
    of the sessions in `project` (a resolved path): the newest log with a
    request, or with `since` every log with a request at or after it. A
    name the loader refuses, a shipped list's, and an existing private
    list (unless `replace`) are refused before any log is read."""
    if name in RESERVED:
        raise TokenCrateError(f"{name} is a reserved --egress value; name the list something else")
    if not LIST_NAME_RE.fullmatch(name) or len(name) > LEARNED_NAME_LIMIT:
        raise TokenCrateError(
            f"{name!r} is not an allowlist name (up to {LEARNED_NAME_LIMIT} lowercase letters, digits, -, and _)"
        )
    if features.entry_directories(root, name):
        raise TokenCrateError(f"{name} is the name of a feature; name the list something else")
    if (root / "config" / ALLOWLISTS_DIR / f"{name}.toml").exists():
        raise TokenCrateError(f"{name} is a shipped allowlist (config/{ALLOWLISTS_DIR}); name the list something else")
    path = root / "local" / ALLOWLISTS_DIR / f"{name}.toml"
    if (path.exists() or path.is_symlink()) and not replace:
        raise TokenCrateError(f"local/{ALLOWLISTS_DIR}/{name}.toml exists; --replace overwrites it")
    directory = agents_dir / "egress" / agent_home_name(project)
    resolved = Path(os.path.realpath(agents_dir))
    found = []
    for log in sorted(directory.glob("*.jsonl")):
        summary = egresslog.read_log(log, resolved, since)
        if summary and summary.requests:
            found.append((log, summary))
    if not found:
        scope = " at or after --since" if since is not None else ""
        raise TokenCrateError(
            f"no session proxy log of {project} holds a request{scope} ({directory}); start a session there with "
            "--egress report first"
        )
    if since is None:
        found = [max(found, key=lambda item: item[1].last_at or 0)]
    summaries = [summary for _, summary in found]
    text = learned_document(summaries)
    write_atomic(path, text, mode=0o600)
    return Learned(
        path, read_allowlist(path, "local"), tuple(log for log, _ in found), sum(s.skipped for s in summaries)
    )
