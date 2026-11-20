import asyncio
import json

from bot.agent import Agent
from bot.history import History, flatten_content
from bot.llm import LLMResult

from tests.test_agent import FakeLLM, make_setup


def test_append_search_roundtrip(tmp_path):
    h = History(tmp_path / "h.db")
    h.append("ch1", "user", "where is the deploy script")
    h.append("ch1", "assistant", "the deploy script lives in scripts/deploy.sh")
    h.append("ch2", "user", "hello world")
    assert h.count() == 3

    rs = h.search("deploy script")
    assert len(rs) == 2
    assert {r["session_key"] for r in rs} == {"ch1"}
    assert "«deploy" in rs[0]["snippet"] or "deploy" in rs[0]["snippet"]

    rs2 = h.search("hello", session_key="ch2")
    assert len(rs2) == 1 and rs2[0]["role"] == "user"

    assert h.search("nomatchanything") == []


def test_search_user_input_is_sanitized(tmp_path):
    h = History(tmp_path / "h.db")
    h.append("c", "user", "plain text here")
    # FTS operator injection / malformed queries must never raise
    assert h.search('"unclosed quote') == []
    assert h.search("   ") == []
    assert h.search("NOT NEAR/ * ^ (") == []
    assert h.search("a OR b") == []  # quoted tokens -> implicit AND -> no match
    assert h.search("plain text") != []


def test_multimodal_content_flattened(tmp_path):
    h = History(tmp_path / "h.db")
    h.append("c", "user", [
        {"type": "text", "text": "what color is this"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,xxxx"}},
    ])
    rs = h.search("what color")
    assert len(rs) == 1 and "[image]" in rs[0]["snippet"]


def test_disabled_history(tmp_path):
    h = History(None)
    h.append("c", "user", "hi")
    assert h.search("hi") == []
    assert h.count() == 0


def test_migrate_json_sessions_once(tmp_path):
    state = tmp_path / "state"
    (state / "stats").mkdir(parents=True)
    (state / "stats" / "x.json").write_text("{}", encoding="utf-8")
    (state / "chan-1.json").write_text(json.dumps([
        {"role": "system", "content": "sys prompt"},
        {"role": "user", "content": "favorite color question"},
        {"role": "assistant", "content": "blue", "tool_calls": []},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "t", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t", "content": "file body"},
    ]), encoding="utf-8")

    h = History(tmp_path / "h.db")
    n = h.migrate_json_sessions(state)
    assert n == 4  # system skipped; user + blue + tool-call msg + tool result
    assert h.search("favorite color")[0]["role"] == "user"
    assert h.search("read_file")[0]["snippet"].count("tool calls") == 1
    # second import is a no-op (tracked in history_meta)
    assert h.migrate_json_sessions(state) == 0
    assert h.count() == 4


def test_agent_logs_exchanges_to_history(tmp_path):
    registry, skills, cfg = make_setup(tmp_path)
    h = History(tmp_path / "h.db")
    llm = FakeLLM([LLMResult(content="the answer is blue")])
    agent = Agent(cfg.agent, llm, skills, registry, history=h)
    asyncio.run(agent.run("chanX", "what color is the sky"))
    assert h.count() == 2  # user + assistant
    assert [r["role"] for r in h.search("what color is the sky")] == ["user"]
    assert h.search("answer is blue")[0]["role"] == "assistant"


def test_flatten_content_str_and_parts():
    assert flatten_content("plain") == "plain"
    parts = [{"type": "text", "text": "a"}, {"type": "image_url", "image_url": {}},
             {"type": "text", "text": "b"}]
    assert flatten_content(parts) == "a\n[image]\nb"
