"""Allowlists: the catalogue, the host rules, the resolution of an --egress
value, and the session proxy's rendered configuration."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import unittest
from pathlib import Path

from tests.support import SOURCE_ROOT, Scratch
from tokencrate import TokenCrateError, allowlists, features
from tokencrate.agenthome import agent_home_name

LIST = 'schema = 1\ndescription = "A list"\nclass = "{kind}"\nhosts = {hosts}\n'
SQUID_CONF = "services/egress/squid.conf"
# The ACLs Squid defines itself.
SQUID_BUILTIN_ACLS = {"all", "manager", "localhost", "to_localhost", "to_linklocal", "CONNECT"}
# The directives that name ACLs, and the word their ACL list starts at.
ACL_ARGUMENTS = {
    "http_access": 2,
    "deny_info": 2,
    "cache_peer_access": 3,
    "never_direct": 2,
    "always_direct": 2,
    "access_log": 3,
}


class AllowlistTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.root = self.scratch.root

    def write(self, name: str, text: str, origin: str = "local") -> Path:
        path = self.root / origin / allowlists.ALLOWLISTS_DIR / f"{name}.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_the_shipped_lists_and_feature_keys_resolve(self) -> None:
        lists = allowlists.check(self.root)
        for name in ("nuget", "pypi", "mcr", "npm", "docker-hub", "ghcr", "github", "search-providers"):
            self.assertIn(name, lists)
        for name in ("anthropic", "openai", "gemini", "openrouter", "mistral", "deepseek", "groq", "xai"):
            self.assertEqual(lists[name].kind, "full", name)
        self.assertEqual(lists["nuget"].kind, "downloads")
        self.assertEqual(lists["npm"].kind, "uploads")
        self.assertEqual(features.load_feature(self.root, "dotnet").egress, ("nuget",))
        self.assertEqual(features.load_feature(self.root, "web").egress, ("npm",))
        self.assertEqual(features.load_feature(self.root, "search").egress, ("search-providers",))
        for name in lists:
            self.assertFalse(features.entry_directories(self.root, name), f"{name} is also a feature")
        # Each provider's list names the variable pi reads for its key.
        for name, key in (("anthropic", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY"), ("xai", "XAI_API_KEY")):
            self.assertEqual(lists[name].keys, (key,), name)
        self.assertEqual(lists["pypi"].keys, ())

    def test_a_host_is_a_lowercase_dns_name_and_a_wildcard_names_its_owner(self) -> None:
        for value in ("api.nuget.org", "*.data.mcr.microsoft.com", "xn--bcher-kva.example", "a-1.b2.example"):
            self.assertEqual(allowlists.host(value, "t"), value)
        for value in (
            "localhost",
            "10.0.0.1",
            "1.2.3.4",
            "0x7f.1",
            "[::1]",
            "::1",
            "10.0.0.0/8",
            "example.com:443",
            "example.com.",
            "Example.com",
            "*.com",
            "*example.com",
            "a.*.example.com",
            "-a.example.com",
            "a_b.example.com",
            "https://example.com",
            "",
            7,
        ):
            with self.subTest(value=value), self.assertRaisesRegex(TokenCrateError, "is not a host name"):
                allowlists.host(value, "t")
        # Below shared hosting, above it (the wildcard covers the shared
        # suffix too), and over a country's public second level.
        for value, shared in (
            ("*.amazonaws.com", "amazonaws.com"),
            ("*.s3.amazonaws.com", "amazonaws.com"),
            ("*.github.io", "github.io"),
            ("*.googleapis.com", "storage.googleapis.com"),
            ("*.windows.net", "blob.core.windows.net"),
            ("*.core.windows.net", "blob.core.windows.net"),
            ("*.hf.space", "hf.space"),
            ("*.co.uk", "co.uk"),
            ("*.com.au", "com.au"),
        ):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(
                    TokenCrateError, f"^t: {re.escape(value)} covers {re.escape(shared)}, where anyone can publish"
                ),
            ):
                allowlists.host(value, "t")
        # A registrant's own name below a second level, and a longer TLD.
        for value in ("*.example.co.uk", "*.co.example", "*.data.mcr.microsoft.com"):
            self.assertEqual(allowlists.host(value, "t"), value)
        # A named host below shared hosting is one tenant's, and a deny
        # entry may cover the whole suffix.
        self.assertEqual(allowlists.host("bucket.s3.amazonaws.com", "t"), "bucket.s3.amazonaws.com")
        self.assertEqual(allowlists.host("*.amazonaws.com", "t", allow=False), "*.amazonaws.com")

    def test_an_address_is_a_literal_to_the_proxy_and_never_a_host(self) -> None:
        # squid.conf's literal_ip refuses every IPv4 notation and IPv6, and
        # no name an allowlist may hold; `host` refuses the same addresses.
        conf = (SOURCE_ROOT / SQUID_CONF).read_text().splitlines()
        patterns = [re.compile(item) for item in next(x for x in conf if x.startswith("acl literal_ip ")).split()[4:]]
        for value in (
            "1.2.3.4",
            "010.0.0.1",
            "2130706433",
            "127.1",
            "0x7f000001",
            "0x7f.0x0.0x0.0x1",
            "1.2.3.0x4",
            "[::1]",
            "::ffff:127.0.0.1",
        ):
            with self.subTest(value=value):
                self.assertTrue(any(pattern.search(value) for pattern in patterns))
                with self.assertRaisesRegex(TokenCrateError, "is not a host name"):
                    allowlists.host(value, "t")
        for value in ("api.0x.org", "0xabc.dev", "1password.com", "123.example", "pypi.org"):
            with self.subTest(value=value):
                self.assertFalse(any(pattern.search(value) for pattern in patterns))
                self.assertEqual(allowlists.host(value, "t"), value)

    def test_duplicates_and_covered_names_are_dropped(self) -> None:
        self.assertEqual(
            allowlists.minimal(["a.example.com", "*.example.com", "example.com", "b.other.org", "a.example.com"]),
            ("*.example.com", "b.other.org"),
        )

    def test_a_list_is_validated_where_it_is_read(self) -> None:
        for name, text, message in (
            ("all", LIST.format(kind="full", hosts='["a.example"]'), "all is a reserved --egress value"),
            ("report", LIST.format(kind="full", hosts='["a.example"]'), "report is a reserved --egress value"),
            ("bad", LIST.format(kind="some", hosts='["a.example"]'), "class must be one of: downloads, uploads, full"),
            ("bad", LIST.format(kind="full", hosts="[]"), "hosts must name at least one host"),
            ("bad", LIST.format(kind="full", hosts='["10.0.0.1"]'), "'10.0.0.1' is not a host name"),
            ("bad", LIST.format(kind="full", hosts='["a.example"]') + "ports = [1]\n", "ports"),
            ("bad", LIST.format(kind="full", hosts='["a.example"]') + 'deny = ["x"]\n', "'x' is not a host name"),
            ("Bad", LIST.format(kind="full", hosts='["a.example"]'), "unsafe allowlist filename"),
            ("bad", LIST.format(kind="full", hosts='["a.example"]') + 'keys = ["lower"]\n', "keys entry is not"),
            (
                "bad",
                LIST.format(kind="full", hosts='["a.example"]') + 'keys = ["GIT_TOKEN_A_COM"]\n',
                "keys entry is not a cloud keys variable other than GIT_TOKEN_",
            ),
            ("bad", LIST.format(kind="full", hosts='["a.example"]') + 'keys = "A_KEY"\n', "keys must be a list"),
        ):
            with self.subTest(name=name, message=message):
                path = self.write(name, text)
                with self.assertRaisesRegex(TokenCrateError, message):
                    allowlists.catalog(self.root)
                path.unlink()
        self.write("pypi", LIST.format(kind="full", hosts='["a.example"]'))
        with self.assertRaisesRegex(TokenCrateError, "pypi exists in both config/allowlists and local/allowlists"):
            allowlists.catalog(self.root)
        (self.root / "local" / "allowlists" / "pypi.toml").unlink()
        self.write("coding", LIST.format(kind="full", hosts='["a.example"]'))
        with self.assertRaisesRegex(TokenCrateError, "allowlist coding has the name of a feature"):
            allowlists.catalog(self.root)

    def test_a_feature_may_name_only_known_lists(self) -> None:
        manifest = self.root / "config" / "features" / "web" / "feature.toml"
        manifest.write_text(manifest.read_text().replace('egress = ["npm"]', 'egress = ["npm", "nowhere"]'))
        with self.assertRaisesRegex(TokenCrateError, "feature web: egress names an unknown allowlist: nowhere"):
            allowlists.check(self.root)
        with self.assertRaisesRegex(TokenCrateError, "feature web: egress names an unknown allowlist: nowhere"):
            allowlists.resolve(self.root, "web")

    def test_all_is_retired_and_report_absorbs_the_lists(self) -> None:
        # `all` anywhere in the value is refused, before any other token,
        # with the widest mode left and what stays on the host.
        for value in ("all", "pypi,report,all,example.com", "all,nowhere"):
            with self.subTest(value=value), self.assertRaises(TokenCrateError) as refused:
                allowlists.resolve(self.root, value)
            self.assertEqual(str(refused.exception), allowlists.ALL_RETIRED)
        self.assertIn("report is the widest mode", allowlists.ALL_RETIRED)
        self.assertIn("SSH remotes, other ports, UDP, LAN, and host services stay on the host", allowlists.ALL_RETIRED)
        self.assertEqual(allowlists.resolve(self.root, "report,pypi"), allowlists.Policy("report"))
        # Every token is still checked first.
        for value, message in (
            ("report,nowhere", "unknown allowlist or feature: nowhere"),
            ("report,10.0.0.1", "'10.0.0.1' is not a host name"),
            ("report,Bad!", "'Bad!' is not an allowlist, a feature, or a host name"),
            (" , ", "' , ' names nothing"),
            ("coding", "feature coding names no allowlist"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(TokenCrateError, message):
                allowlists.resolve(self.root, value)
        # The value may come from --egress or --cloud, so no message names a flag.
        with self.assertRaisesRegex(TokenCrateError, "^unknown allowlist or feature: nowhere"):
            allowlists.resolve(self.root, "nowhere")

    def test_lists_features_and_hosts_add_up_and_deny_wins(self) -> None:
        self.write(
            "corp",
            LIST.format(kind="uploads", hosts='["*.corp.example", "pypi.org"]') + 'deny = ["upload.corp.example"]\n',
        )
        policy = allowlists.resolve(self.root, "pypi, dotnet,corp,web,nuget,api.example.com,*.cdn.example")
        self.assertEqual(policy.mode, "filtered")
        self.assertEqual(
            [(grant.label, grant.kind) for grant in policy.grants],
            [
                ("pypi", "downloads"),
                ("nuget (feature dotnet)", "downloads"),
                ("corp", "uploads"),
                ("npm (feature web)", "uploads"),
                ("named hosts", ""),
            ],
        )
        self.assertEqual(policy.grants[-1].hosts, ("api.example.com", "*.cdn.example"))
        self.assertEqual(
            policy.hosts,
            (
                "pypi.org",
                "files.pythonhosted.org",
                "api.nuget.org",
                "*.corp.example",
                "registry.npmjs.org",
                "api.example.com",
                "*.cdn.example",
            ),
        )
        self.assertEqual(policy.deny, ("upload.corp.example",))
        # A named host a selected list admits keeps that list's class and
        # is not unclassified.
        policy = allowlists.resolve(self.root, "pypi,corp,pypi.org,a.corp.example")
        self.assertEqual([grant.label for grant in policy.grants], ["pypi", "corp"])
        self.assertEqual(allowlists.start_lines(policy, Path("/log"))[1], [])
        policy = allowlists.resolve(self.root, "pypi,pypi.org,api.example.com")
        self.assertEqual(policy.grants[-1], allowlists.Grant("named hosts", "", ("api.example.com",)))
        # The keys of every list, named or a feature's, each once; a named
        # host brings none, whatever list holds it.
        self.write(
            "corp2", LIST.format(kind="full", hosts='["api.corp.example"]') + 'keys = ["CORP_KEY", "BRAVE_API_KEY"]\n'
        )
        policy = allowlists.resolve(self.root, "anthropic,search,corp2,api.openai.com")
        self.assertEqual(
            policy.keys,
            ("ANTHROPIC_API_KEY", "EXA_API_KEY", "BRAVE_API_KEY", "TAVILY_API_KEY", "JINA_API_KEY", "CORP_KEY"),
        )
        self.assertEqual(allowlists.resolve(self.root, "report,anthropic").keys, ())

    def test_the_static_rules_use_defined_acls_in_the_order_that_is_the_policy(self) -> None:
        # services/egress/squid.conf holds the rules, session_conf what
        # differs per session; Squid refuses a rule that names an undefined
        # ACL, so every shape a start renders must define what the rules use.
        static = [line.split() for line in (SOURCE_ROOT / SQUID_CONF).read_text().splitlines()]
        static = [words for words in static if words and not words[0].startswith("#")]
        relays = [
            allowlists.Relay("llama", 8080, "10.89.0.3", 8080),
            allowlists.Relay("judge", 8081, "10.89.0.4", 8080),
        ]
        offline = [
            allowlists.Relay("llama", 8080, "llama", 8080),
            allowlists.Relay("judge", 8081, "judge", 8080),
        ]
        filtered = allowlists.Policy("filtered", (allowlists.Grant("pypi", "downloads", ("pypi.org", "*.example")),))
        shapes = {
            "filtered": (filtered, relays),
            "report": (allowlists.Policy("report"), []),
            "relay alone": (None, relays[:1]),
            "offline relay": (None, offline),
        }
        for shape, (policy, served) in shapes.items():
            with self.subTest(shape=shape):
                rendered = allowlists.session_conf(policy, ["10.90.0.0/24", "fd00::/64"], served)
                words = static + [line.split() for line in rendered.splitlines() if not line.startswith("#")]
                defined = SQUID_BUILTIN_ACLS | {line[1] for line in words if line[0] == "acl"}
                used = {
                    name.lstrip("!")
                    for line in words
                    if line[0] in ACL_ARGUMENTS
                    for name in line[ACL_ARGUMENTS[line[0]] :]
                }
                self.assertLessEqual(used, defined, f"undefined: {used - defined}")
        rendered = {shape: allowlists.session_conf(policy, [], served) for shape, (policy, served) in shapes.items()}
        self.assertIn("acl allowed dstdomain -n pypi.org .example\n", rendered["filtered"])
        self.assertIn("acl allowed dstdom_regex -n .\n", rendered["report"])
        self.assertIn(
            "cache_peer llama parent 8080 0 no-query no-digest originserver name=llama\n", rendered["offline relay"]
        )
        for shape in ("relay alone", "offline relay"):
            # compose/session-proxy.yaml binds /dev/null as its log.
            self.assertIn("access_log none\n", rendered[shape])
            self.assertNotIn("http_port 3128", rendered[shape])
        # The order: the client rule first, the manager refused before a
        # relay port is allowed, and no name rule after the one rule that
        # resolves a name (to_private), so a refused name is never looked up.
        access = [line[1:] for line in static if line[0] == "http_access"]

        def lines(*acls: str, action: str = "deny") -> list[int]:
            return [index for index, line in enumerate(access) if line[0] == action and set(acls) & set(line[1:])]

        self.assertEqual(access[0], ["deny", "!clients", "all"])
        self.assertLess(max(lines("manager")), min(lines("relay_port", action="allow")))
        self.assertLess(max(lines("literal_ip", "denied", "!allowed", "allowed")), min(lines("to_private")))
        # A name whose lookup failed matches no `dst` rule: right after
        # to_private, a name that did not resolve is refused, before the
        # final allow.
        self.assertEqual(lines("!resolved"), [max(lines("to_private")) + 1])
        self.assertEqual(access[-1], ["allow", "all"])
        self.assertEqual(access[-2], ["deny", "!resolved", "all"])
        # Squid answers with the page of the last ACL on the denying line.
        self.assertTrue(all(line[-1] == "all" for line in access if line[0] == "deny"))
        self.assertEqual(
            [line for line in static if line[0] == "deny_info"], [["deny_info", "403:ERR_TOKENCRATE_DENIED", "all"]]
        )

    def test_every_private_ipv4_range_is_refused_inside_the_nat64_prefix_too(self) -> None:
        # A DNS64 resolver answers an IPv4-only host with 64:ff9b::<IPv4>
        # beside its A record: only the private ranges' embeddings may be
        # refused, or every IPv4-only host would be.
        values = [
            ipaddress.ip_network(value)
            for line in (SOURCE_ROOT / SQUID_CONF).read_text().splitlines()
            if line.startswith("acl to_private dst ")
            for value in line.split()[3:]
        ]
        well_known = ipaddress.ip_network("64:ff9b::/96")
        embedded = [
            ipaddress.ip_network((int(well_known.network_address) + int(v.network_address), 96 + v.prefixlen))
            for v in values
            if v.version == 4
        ]
        self.assertEqual([v for v in values if v.version == 6 and v.subnet_of(well_known)], embedded)
        self.assertIn(ipaddress.ip_network("64:ff9b:1::/48"), values)

    def test_the_start_names_each_source_with_its_class(self) -> None:
        log = Path("/agents/egress/project-1/agent-a.jsonl")
        policy = allowlists.Policy(
            "filtered",
            (
                allowlists.Grant("pypi", "downloads", ("pypi.org",)),
                allowlists.Grant("npm", "uploads", ("registry.npmjs.org",), via=("web",)),
                allowlists.Grant("github", "full", ("github.com",), deny=("gist.github.com",)),
                allowlists.Grant("named hosts", "", ("api.example.com",)),
            ),
        )
        lines, warnings = allowlists.start_lines(policy, log, "other UIs share the ui network")
        self.assertEqual(
            lines,
            [
                f"Egress allowlist (the proxy logs each request's host to {log}):",
                "  pypi: pypi.org - downloads only",
                "  npm (feature web): registry.npmjs.org - uploads possible with a credential",
                "  github: github.com - equivalent to full egress",
                "  named hosts: api.example.com - unclassified (treat as equivalent to full egress)",
                "  denied: gist.github.com",
                "  peers: other UIs share the ui network",
            ],
        )
        # Named hosts say what they are on their own line; a list of class
        # full is a warning.
        self.assertEqual(
            warnings,
            [
                "github is equivalent to full egress: a process in this session can send the "
                "project, and the keys it can read, to an account there."
            ],
        )
        for grants in (policy.grants[:1], policy.grants[3:]):
            self.assertEqual(allowlists.start_lines(allowlists.Policy("filtered", grants), log)[1], [])
        lines, warnings = allowlists.start_lines(allowlists.Policy("report"), log)
        self.assertEqual(lines, [])
        self.assertEqual(
            warnings,
            [
                "report mode: this session reaches every public host name through its proxy, "
                f"and the proxy logs each request's host to {log}."
            ],
        )
        # Report mode has no allowlist block: the peers go into its warning.
        lines, warnings = allowlists.start_lines(allowlists.Policy("report"), log, "others share it")
        self.assertEqual(lines, [])
        self.assertTrue(warnings[0].endswith(f"logs each request's host to {log}; others share it."))


def log_line(host: str, status: str = "200", result: str = "TCP_TUNNEL", at: str = "1796766298.465", **more) -> str:
    """One line of the proxy's log; `sized=False` leaves out the byte
    fields, as a log written before the format had them."""
    sized = more.pop("sized", True)
    fields = {"time": at, "method": "CONNECT", "host": host, "port": "443", "status": status, "result": result}
    fields.update(more)
    if sized:
        fields.update(sent="57", received="39")
    return json.dumps(fields, separators=(",", ":"))


class LearnTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.root = self.scratch.root
        self.agents_dir = self.scratch.storage / "agents"
        self.project = Path(os.path.realpath(self.scratch.project))
        self.logs = self.agents_dir / "egress" / agent_home_name(self.project)

    def log(self, *lines: str, session: str = "agent-0123456789ab") -> Path:
        self.logs.mkdir(parents=True, exist_ok=True)
        path = self.logs / f"{session}.jsonl"
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        return path

    def learn(self, name: str = "learned", **options) -> allowlists.Learned:
        return allowlists.learn(self.root, self.agents_dir, self.project, name, **options)

    def test_hosts_that_answered_are_listed_and_the_rest_are_comments(self) -> None:
        self.log(
            log_line("example.com"),
            log_line("example.com"),
            # A plain request a host answered with a redirect.
            log_line("Example.org", "301", "TCP_MISS", method="GET", port="80"),
            # Refused by a rule; github.com once on a port, then served.
            log_line("localtest.me", "403", "TCP_DENIED"),
            log_line("1.1.1.1", "403", "TCP_DENIED"),
            log_line("github.com", "403", "TCP_DENIED", port="22"),
            log_line("github.com"),
            # Answered with an error, or not at all.
            log_line("missing.example.net", "404", "TCP_MISS", method="GET", port="80"),
            log_line("down.example.net", "503", "TCP_TUNNEL"),
            log_line("silent.example.net", "-", "NONE_NONE"),
            # Served, but no name a list holds.
            log_line("printer.local"),
            log_line("localhost.localdomain"),
            log_line("nas.home.arpa"),
            log_line("files.corp"),
            log_line("under_score.example.com"),
            "not a line",
        )
        learned = self.learn()
        self.assertEqual(learned.entry.hosts, ("example.com", "example.org", "github.com"))
        self.assertEqual(learned.entry.kind, "full")
        self.assertEqual((learned.entry.origin, learned.skipped), ("local", 1))
        self.assertEqual(learned.path, self.root / "local" / "allowlists" / "learned.toml")
        self.assertEqual(stat.S_IMODE(learned.path.stat().st_mode), 0o600)
        text = learned.path.read_text(encoding="utf-8")
        self.assertIn("from agent-0123456789ab.jsonl.", text)
        self.assertRegex(text, r'description = "Hosts that session agent-0123456789ab reached, learned on \d{4}-')
        comments = text[text.index("]\n") :]
        self.assertIn("# Refused by the proxy, so not listed:\n#   1.1.1.1\n#   localtest.me\n", comments)
        self.assertIn(
            "# Answered only with an error, or not at all, so not listed:\n"
            "#   down.example.net\n#   missing.example.net\n#   silent.example.net\n",
            comments,
        )
        self.assertIn(
            "(an address or a local name), so not listed:\n#   files.corp\n#   localhost.localdomain\n"
            "#   nas.home.arpa\n#   printer.local\n#   under_score",
            comments,
        )
        self.assertNotIn("github.com", comments)
        # The loader and a start take it like a list someone wrote.
        self.assertIn("learned", allowlists.check(self.root))
        policy = allowlists.resolve(self.root, "learned")
        self.assertEqual((policy.mode, policy.hosts), ("filtered", learned.entry.hosts))

    def test_a_log_written_before_the_byte_fields_is_learned_from_too(self) -> None:
        self.log(log_line("pypi.org", sized=False), log_line("files.pythonhosted.org", "302", sized=False))
        self.assertEqual(self.learn().entry.hosts, ("files.pythonhosted.org", "pypi.org"))

    def test_the_newest_log_or_every_log_since_a_time(self) -> None:
        self.log(log_line("old.example.com", at="1796766000.000"), session="agent-000000000001")
        self.log(log_line("new.example.com", at="1796766900.000"), session="agent-000000000002")
        # A log without a request is no session's.
        self.log(session="agent-000000000003")
        learned = self.learn()
        self.assertEqual(learned.entry.hosts, ("new.example.com",))
        self.assertEqual([log.name for log in learned.logs], ["agent-000000000002.jsonl"])
        merged = self.learn("both", since=1796765000.0)
        self.assertEqual(merged.entry.hosts, ("new.example.com", "old.example.com"))
        self.assertIn('"Hosts that 2 sessions reached, learned on ', merged.path.read_text(encoding="utf-8"))
        self.assertEqual(self.learn("late", since=1796766500.0).entry.hosts, ("new.example.com",))

    def test_an_empty_log_or_one_with_nothing_served_is_refused(self) -> None:
        with self.assertRaisesRegex(TokenCrateError, "no session proxy log of .* holds a request.*--egress report"):
            self.learn()
        self.log()
        with self.assertRaisesRegex(TokenCrateError, "no session proxy log of .* holds a request"):
            self.learn()
        self.log(log_line("x.example.com", at="1796766000.000"))
        with self.assertRaisesRegex(TokenCrateError, "holds a request at or after --since"):
            self.learn(since=1796767000.0)
        self.log(log_line("localtest.me", "403", "TCP_DENIED"), log_line("printer.local"))
        with self.assertRaisesRegex(TokenCrateError, "no host in agent-0123456789ab.jsonl answered .* nothing to list"):
            self.learn()
        self.assertFalse((self.root / "local" / "allowlists" / "learned.toml").exists())

    def test_a_name_the_loader_refuses_or_an_existing_list_is_refused(self) -> None:
        self.log(log_line("example.com"))
        for name, message in (
            ("report", "reserved --egress value"),
            ("all", "reserved --egress value"),
            ("Bad", "is not an allowlist name"),
            ("a" * 65, "is not an allowlist name \\(up to 64 "),
            ("a" * 300, "is not an allowlist name"),
            ("../x", "is not an allowlist name"),
            ("coding", "is the name of a feature"),
            ("github", "is a shipped allowlist"),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(TokenCrateError, message):
                self.learn(name, replace=True)
        self.assertEqual(self.learn("a" * 64).entry.name, "a" * 64)
        path = self.learn("mine").path
        path.write_text("# kept\n", encoding="utf-8")
        with self.assertRaisesRegex(TokenCrateError, "local/allowlists/mine.toml exists; --replace overwrites it"):
            self.learn("mine")
        self.assertEqual(path.read_text(encoding="utf-8"), "# kept\n")
        self.assertEqual(self.learn("mine", replace=True).entry.hosts, ("example.com",))


if __name__ == "__main__":
    unittest.main()
