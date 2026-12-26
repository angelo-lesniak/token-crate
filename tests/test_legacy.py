"""The stack of an older version, found by Compose's label, on the fake engine."""

from __future__ import annotations

import contextlib
import io
import unittest

from tests.fake_engine import FakeEngine
from tests.support import Scratch
from tokencrate import TokenCrateError, legacy
from tokencrate.engine import Engine


class LegacyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.fake = FakeEngine(self.scratch)

    def add(self, name: str, service: str, project: str = "tokencrate", **options) -> None:
        self.fake.add_container(name, {legacy.PROJECT_LABEL: project, legacy.SERVICE_LABEL: service}, **options)

    def engine(self, **overrides: str) -> Engine:
        return self.fake.engine("podman", **overrides)

    def test_nothing_older_is_no_problem(self) -> None:
        self.add("other-llama-1", "llama", project="other", port="4207")
        engine = self.engine()
        self.assertEqual(legacy.problem(engine), "")
        legacy.refuse(engine)
        legacy.require_no_session(engine)
        self.assertFalse(legacy.holds_port(engine, "4207"))
        legacy.remove(engine)
        self.assertEqual(set(self.fake.containers()), {"other-llama-1"})

    def test_a_start_is_refused_with_the_command_that_applies(self) -> None:
        self.add("tokencrate_llama_1", "llama", state="exited")
        for server, command in (("true", "up"), ("false", "down")):
            with self.subTest(server=server), self.assertRaisesRegex(TokenCrateError, f"present; run: .* {command}$"):
                legacy.refuse(self.engine(LLM_MODEL_SERVER=server))

    def test_up_replaces_every_service_and_spares_a_running_session(self) -> None:
        for service in ("llama", "judge", "llama-exporter", "victoriametrics", "gpu-exporter", "hindsight"):
            self.add(f"tokencrate_{service}_1", service, port="4207" if service == "llama" else "")
        self.add("tokencrate_grafana_1", "grafana", port="4211")
        self.add("tokencrate-agent-0123456789ab", "agent-pi", state="exited")
        engine = self.engine()
        legacy.require_no_session(engine)
        self.assertEqual([legacy.holds_port(engine, port) for port in ("4207", "4208")], [True, False])
        self.add("tokencrate-ui-forward-pi-web", "ui-forward")
        legacy.require_no_session(engine)
        self.add("tokencrate-ui-pi-web", "agent-ui")
        for refusal in (legacy.require_no_session, legacy.refuse):
            with self.assertRaisesRegex(TokenCrateError, "are running: tokencrate-ui-pi-web; exit .* down$"):
                refusal(engine)

    def test_the_whole_stack_goes_with_its_pods_and_networks(self) -> None:
        self.add("tokencrate_llama_1", "llama", Pod="pod1")
        self.add("tokencrate_exporter_1", "llama-exporter", Pod="pod1", Dependencies=["id-tokencrate_llama_1"])
        self.fake.add_network("tokencrate_agents", {legacy.PROJECT_LABEL: "tokencrate"})
        self.fake.add_network("other_agents", {legacy.PROJECT_LABEL: "other"})
        self.fake.add_role("llama")
        legacy.remove(self.engine())
        self.assertEqual(set(self.fake.containers()), {"tokencrate-llama"})
        self.assertEqual(set(self.fake.networks()), {"other_agents"})
        # The container that requires another goes before it.
        removed = [call[-1] for call in self.fake.calls("rm")]
        self.assertEqual(removed, ["id-tokencrate_exporter_1", "id-tokencrate_llama_1"])
        self.assertEqual(self.fake.calls("pod"), [["pod", "rm", "pod1"]])

    def test_the_data_nothing_reads_any_more_is_named_once_and_kept(self) -> None:
        engine = self.engine()
        victoria = engine.settings.root / "data" / "dashboard" / "victoria"
        hindsight, omp = (engine.settings.agents_dir / name for name in ("hindsight", "omp"))
        for directory in (victoria, hindsight, omp):
            directory.mkdir(parents=True)

        def removed() -> str:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                legacy.remove(engine)
            return output.getvalue()

        self.add("tokencrate_llama_1", "llama")
        self.assertEqual(removed(), "")
        (victoria / "data").mkdir()
        (omp / "project-0123456789ab").mkdir()
        self.add("tokencrate_llama_1", "llama")
        lines = removed().splitlines()
        self.assertEqual([line.partition(": ")[0].strip() for line in lines[1:]], [str(victoria), str(omp)])
        self.assertTrue((victoria / "data").is_dir() and (omp / "project-0123456789ab").is_dir())
        self.assertEqual(removed(), "")


if __name__ == "__main__":
    unittest.main()
