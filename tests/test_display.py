"""`display view`'s choice of container."""

from __future__ import annotations

import unittest

from tokencrate import TokenCrateError, display
from tokencrate.containers import ROLE_LABEL


def container(name: str, role: str) -> dict:
    return {"Name": f"/{name}", "Config": {"Labels": {ROLE_LABEL: role}}}


class FakeEngine:
    def __init__(self, *items: dict) -> None:
        self.items = list(items)

    def containers(self, *, all_states: bool = True) -> list[dict]:
        assert not all_states
        return self.items


class DisplayViewTests(unittest.TestCase):
    def test_only_agent_sessions_and_ui_containers_are_candidates(self) -> None:
        engine = FakeEngine(
            container("tokencrate-ui-pi-web", "ui"),
            container("tokencrate-ui-forward-pi-web", "ui-forward"),
            container("tokencrate-llama", "llama"),
            container("tokencrate-agent-0a1b2c3d4e5f", "agent"),
            container("tokencrate-proxy-agent-0a1b2c3d4e5f", "proxy"),
        )
        self.assertEqual(display.agent_containers(engine), ["tokencrate-agent-0a1b2c3d4e5f", "tokencrate-ui-pi-web"])

    def test_one_candidate_is_chosen_and_several_need_a_name(self) -> None:
        self.assertEqual(display.choose_container(["tokencrate-agent-a"], ""), "tokencrate-agent-a")
        names = ["tokencrate-agent-a", "tokencrate-ui-pi-web"]
        self.assertEqual(display.choose_container(names, "tokencrate-ui-pi-web"), "tokencrate-ui-pi-web")
        with self.assertRaises(TokenCrateError) as refused:
            display.choose_container(names, "")
        self.assertEqual(
            str(refused.exception),
            "several agent containers run; name one with --container: tokencrate-agent-a, tokencrate-ui-pi-web",
        )


if __name__ == "__main__":
    unittest.main()
