"""How pi spells a model list.

pi reads `models.json`, which names the router, the context, and the
thinking levels with pi's own `compat` flags. The renderer builds one
plain model list (`profiles.agent_models`) and this module turns it into
pi's file, so a change to pi's dialect stays here.
"""

from __future__ import annotations

# The router as an agent container reaches it: services.MODEL_PORT of its own
# loopback, which its hosts file calls `llama`.
LLAMA_URL_FOR_AGENTS = "http://llama:4201"
# The thinking levels pi knows, in order; profiles declare their efforts
# with these names so pi can map levels onto them, and
# profiles.py validates a profile's declared efforts against them.
AGENT_THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def thinking_level_map(model: dict) -> dict:
    """Map pi's thinking levels onto the template's efforts: a level the
    template does not know maps to null, which removes it from pi's
    picker."""
    efforts = list(model["efforts"])
    if not efforts:
        return {}
    mapping: dict = {}
    for level in AGENT_THINKING_LEVELS:
        if level == "off":
            if not model["thinking_toggle"]:
                mapping["off"] = None
        elif level not in efforts:
            mapping[level] = None
        elif level in ("xhigh", "max"):
            # pi lists xhigh and max only when the map names them explicitly.
            mapping[level] = level
    return mapping


def pi_models_json(models_list: list[dict]) -> dict:
    return {
        "providers": {
            "tokencrate": {
                "baseUrl": f"{LLAMA_URL_FOR_AGENTS}/v1",
                "api": "openai-completions",
                "apiKey": "tokencrate",
                "models": [pi_model_entry(model) for model in models_list],
                "compat": {
                    "supportsDeveloperRole": False,
                    "supportsReasoningEffort": False,
                    "maxTokensField": "max_tokens",
                },
            }
        }
    }


def pi_model_entry(model: dict) -> dict:
    entry = {
        "id": model["id"],
        "name": model["name"],
        "reasoning": model["reasoning"],
        "input": model["input"],
        "contextWindow": model["context"],
        "maxTokens": model["max_tokens"],
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    }
    if model["reasoning"] and (model["efforts"] or model["thinking_toggle"]):
        # pi's chat-template thinking format sends the selected level as
        # chat_template_kwargs.reasoning_effort (omitted when thinking is
        # off) and, for templates with a switch, enable_thinking.
        kwargs: dict = {}
        if model["thinking_toggle"]:
            kwargs["enable_thinking"] = {"$var": "thinking.enabled"}
        if model["efforts"]:
            kwargs["reasoning_effort"] = {"$var": "thinking.effort", "omitWhenOff": True}
        # llama-server ends the reasoning after the budget pi sends per level
        # (16,384 tokens at xhigh), which pi caps to leave at least 1,024
        # tokens of the turn for the answer: without it a turn near the end
        # of the slot, or a compaction summary, can end in `length` with no
        # answer.
        entry["compat"] = {
            "thinkingFormat": "chat-template",
            "chatTemplateKwargs": kwargs,
            "thinkingTokenBudgetField": "thinking_budget_tokens",
        }
        entry["thinkingLevelMap"] = thinking_level_map(model)
    return entry
