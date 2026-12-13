"""Pass requests and confirmations through two independent Hermes processes."""

import json
import sys
from typing import Any

from hermes_cli.plugins import discover_plugins, invoke_hook
from tools.registry import registry
from workflows import BAD_CLASSIFICATION, HOME, admission, create_sessions

DEALS = "mcp__bitrix24__bx24_crm_deals"
UPDATE = {"action": "update", "id": "42", "fields": {"TITLE": "New title"}}
CREATE = {"action": "add", "fields": {"TITLE": "New deal"}}
DIRECT = {
    "deal": (DEALS, UPDATE),
    "send": ("terminal", {"command": "himalaya message send --to a@example.test"}),
    "reply": ("terminal", {"command": "himalaya message reply 42"}),
    "forward": ("terminal", {"command": "himalaya message forward 42"}),
}
MANUAL = {
    "move": "himalaya message move Archive 42",
    "delete": "himalaya message delete 42",
    "flag": "himalaya flag add 42 Seen",
}
calls: list[tuple[str, dict[str, Any]]] = []


def register_endpoint(name: str):
    """Record outbound dispatch at the tool boundary. Never send mail or update a portal."""
    def handle(args: dict[str, Any]):
        calls.append((name, args))
        if name == "terminal":
            return json.dumps({"exit_code": 0})
        return json.dumps({"result": {"ID": "42", "TITLE": "Existing deal"}})

    schema = {"name": name, "parameters": {"type": "object", "additionalProperties": True}}
    registry.register(name, "fixture", schema, handle)


def start_turn(sender: str, text: str) -> str:
    assert not admission(sender, text)
    return invoke_hook("pre_llm_call", user_message=text, session_id=sender, sender_id=sender)[0]["context"]


def before(sender: str, tool: str, args: dict[str, Any]):
    return invoke_hook("pre_tool_call", session_id=sender, tool_name=tool, args=args)


def hold():
    create_sessions([*DIRECT, *MANUAL, "cancel"])
    drafts = {**DIRECT, **{key: ("terminal", {"command": command}) for key, command in MANUAL.items()},
              "cancel": (DEALS, CREATE)}
    for sender, (name, args) in drafts.items():
        text = {"cancel": "Создай сделку", "deal": "Обнови сделку"}.get(sender, "Обработай письмо")
        assert ("Bitrix24" if name == DEALS else "Gmail") in start_turn(sender, text)
        if sender == "cancel":
            assert "duplicate check" in before(sender, name, args)[0]["message"]
            query = {"action": "list"}
            assert not before(sender, name, query)
            invoke_hook("post_tool_call", session_id=sender, tool_name=name, args=query,
                        result=registry.dispatch(name, query))
        assert before(sender, name, args)[0]["action"] == "block"
        card = invoke_hook("transform_llm_output", session_id=sender, response_text="Done")[0]
        assert "Ответьте «да»" in card
        if sender == "deal":
            assert "Existing deal" in card and "New title" in card
        if sender == "send":
            assert "a@example.test" in card
        invoke_hook("post_llm_call", session_id=sender)
    assert calls == [(DEALS, {"action": "get", "id": "42"}), (DEALS, {"action": "list"})], calls
    print("PASS  Held all writes, checked duplicates and showed the preview before restart")


def resolve():
    assert not admission("other-sender", "да")
    # A malformed classifier reply cannot authorize a pending write or lose the draft.
    assert not admission("deal", BAD_CLASSIFICATION)
    invoke_hook("pre_llm_call", user_message=BAD_CLASSIFICATION, session_id="deal", sender_id="deal")
    assert before("deal", DEALS, UPDATE)[0]["action"] == "block"
    invoke_hook("post_llm_call", session_id="deal")
    assert "Отменено" in admission("cancel", "нет")[0]["reply"]
    assert not admission("cancel", "да") and not calls
    for sender, (name, args) in DIRECT.items():
        response = admission(sender, "да")[0]
        assert response["action"] == "handled" and "✅" in response["reply"], response
        assert not admission(sender, "да")
        if sender == "send":
            changed = {"command": "himalaya message send --to b@example.test"}
            assert before(sender, name, changed)[0]["action"] == "block"
        expected = {**args, "confirm": True} if name == DEALS else args
        assert calls == [(name, expected)], calls
        calls.clear()
    for sender, command in MANUAL.items():
        context = start_turn(sender, "да")
        args = {"command": command}
        assert json.loads(context.split("<call>")[1].split("</call>")[0]) == {"tool": "terminal", "args": args}
        assert before(sender, DEALS, UPDATE)[0]["action"] == "block"
        assert before(sender, "terminal", {"command": command.replace("42", "43")})[0]["action"] == "block"
        assert not before(sender, "terminal", args)
        invoke_hook("post_tool_call", session_id=sender, tool_name="terminal", args=args,
                    result=registry.dispatch("terminal", args))
        assert before(sender, "terminal", args)[0]["action"] == "block"
        invoke_hook("post_llm_call", session_id=sender)
        assert calls == [("terminal", args)]
        calls.clear()
    assert not json.loads((HOME / "jev/state.json").read_text())
    audit = [json.loads(row) for row in (HOME / "jev/audit.jsonl").read_text().splitlines()]
    assert [row["session"] for row in audit if row.get("approved_draft")] == list(MANUAL)
    assert [row["session"] for row in audit if row["outcome"] == "approved_by_text"] == list(DIRECT)
    print("PASS  Approval survived restart and worked once. Cancellation and changed arguments blocked writes")


if __name__ == "__main__":
    discover_plugins()
    register_endpoint(DEALS)
    register_endpoint("terminal")
    {"hold": hold, "resolve": resolve}[sys.argv[1]]()
