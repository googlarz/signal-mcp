"""Every argument a tool handler reads must be declared in its inputSchema.

Undeclared arguments are refused, so a key the handler honors but the schema omits would make a valid call fail."""
import ast
import inspect
import textwrap

import pytest

import signal_mcp.server as server

# Helpers that read keys of `arguments` without spelling them in the handler. _send_options reads only
# what the tool declares (checked below), so it adds nothing here.
_HELPER_KEYS = {"_send_options": set()}

# Read by a shared helper but deliberately not declared: the handler throws it away, so it stays rejected.
_DISCARDED = {"get_unread": {"offset"}}


def _function_ast(name: str) -> ast.FunctionDef:
    return ast.parse(textwrap.dedent(inspect.getsource(getattr(server, name)))).body[0]


def _keys_read(nodes, seen=frozenset()) -> set[str]:
    """String keys looked up on a variable called `arguments`, following helpers it is passed to."""
    keys: set[str] = set()
    for root in nodes:
        for node in ast.walk(root):
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) \
                    and node.value.id == "arguments" and isinstance(node.slice, ast.Constant):
                keys.add(node.slice.value)
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                        and func.value.id == "arguments" and func.attr == "get" and node.args \
                        and isinstance(node.args[0], ast.Constant):
                    keys.add(node.args[0].value)
                elif isinstance(func, ast.Name) and any(
                        isinstance(a, ast.Name) and a.id == "arguments" for a in node.args):
                    if func.id in _HELPER_KEYS:
                        keys |= _HELPER_KEYS[func.id]
                    elif func.id not in seen and hasattr(server, func.id) and inspect.isfunction(getattr(server, func.id)):
                        keys |= _keys_read([_function_ast(func.id)], seen | {func.id})
    return keys


def _handler_keys() -> dict[str, set[str]]:
    """Per tool name: every argument the branches of call_tool for that tool read."""
    found: dict[str, set[str]] = {}
    for node in ast.walk(_function_ast("call_tool")):
        test = node.test if isinstance(node, ast.If) else None
        if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "name" \
                and isinstance(test.ops[0], ast.Eq) and isinstance(test.comparators[0], ast.Constant):
            found.setdefault(test.comparators[0].value, set()).update(_keys_read(node.body))
    return found


_READ = _handler_keys()
_REQUIRED_KEYS = {  # `_REQUIRED` is a local of call_tool: read it from its source dict literal
    tool: set(keys) for tool, keys in next(
        ast.literal_eval(n.value) for n in ast.walk(_function_ast("call_tool"))
        if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") == "_REQUIRED"
    ).items()
}


def test_the_walk_finds_something():
    assert "recipient" in _READ["send_message"] and "view_once" in _READ["send_attachment"]
    assert "offset" in _READ["get_conversation"]


@pytest.mark.parametrize("tool", server.TOOLS, ids=lambda t: t.name)
def test_every_argument_a_handler_reads_is_declared(tool):
    declared = set(tool.input_schema.get("properties", {}))
    read = _READ.get(tool.name, set()) | _REQUIRED_KEYS.get(tool.name, set())
    read -= _DISCARDED.get(tool.name, set())
    assert read <= declared, f"{tool.name} reads {sorted(read - declared)} but does not declare it"


@pytest.mark.parametrize("tool", server.TOOLS, ids=lambda t: t.name)
def test_send_options_never_reads_what_the_tool_does_not_declare(tool):
    everything = {key: 1 for key in server._SEND_OPTION_KEYS}
    assert set(server._send_options(everything, tool.name)) <= set(tool.input_schema["properties"])


def test_a_discarded_argument_is_still_refused():
    tool = next(t for t in server.TOOLS if t.name == "get_unread")
    assert "offset" not in tool.input_schema["properties"]
    assert "unknown argument" in server._bad_arguments("get_unread", {"offset": 5})


_QUOTE = {"quote_author", "quote_timestamp", "quote_message", "quote_mentions", "quote_text_styles",
          "quote_attachments"}
_PREVIEW = {"preview_url", "preview_title", "preview_description", "preview_image"}
_STORY = {"story_author", "story_timestamp"}
_DELIVERY = {"no_urgent", "notify_self"}
_FILES = {"voice_note", "attachment_dimensions", "attachment_blurhash"}

# The send options each tool is meant to accept, spelled out so that dropping one from a schema fails.
_EXPECTED_OPTIONS = {
    "send_message": _QUOTE | _PREVIEW | _STORY | _DELIVERY,
    "send_group_message": _QUOTE | _PREVIEW | _STORY | _DELIVERY,
    "send_note_to_self": _QUOTE | _PREVIEW | _DELIVERY | _FILES,
    "send_attachment": _QUOTE | _PREVIEW | _STORY | _DELIVERY | _FILES,
    "send_group_attachment": _QUOTE | _PREVIEW | _STORY | _DELIVERY | _FILES,
}


@pytest.mark.parametrize("name", sorted(_EXPECTED_OPTIONS))
def test_each_send_tool_declares_exactly_its_expected_options(name):
    tool = next(t for t in server.TOOLS if t.name == name)
    declared = set(tool.input_schema["properties"]) & set(server._SEND_OPTION_KEYS)
    assert declared == _EXPECTED_OPTIONS[name]


@pytest.mark.parametrize("name", sorted(_EXPECTED_OPTIONS))
def test_each_send_tool_honors_exactly_its_expected_options(name):
    given = {key: 1 for key in server._SEND_OPTION_KEYS}
    assert set(server._send_options(given, name)) == _EXPECTED_OPTIONS[name]


def test_every_send_option_belongs_to_some_tool_in_the_table():
    assert set(server._SEND_OPTION_KEYS) == set().union(*_EXPECTED_OPTIONS.values())
