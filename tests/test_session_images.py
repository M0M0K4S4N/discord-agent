"""Session image hygiene: base64 never persists in history — bytes stay on disk
and the prompt re-attaches only the most recent image message. The token
estimate counts image bytes so screenshot-heavy sessions still compact."""
import asyncio
import base64
import json
from pathlib import Path

from bot.agent import Agent
from bot.config import CompressionCfg
from bot.llm import LLMResult, ToolCall
from bot.tools import Tool

from tests.test_agent import FakeLLM, make_setup


def _png(directory: Path, size: int, name: str) -> Path:
    p = directory / name
    p.write_bytes(b"\x89PNG" + b"0" * size)
    return p


def test_user_attachment_transient(tmp_path):
    """A multimodal user message: bytes saved to workspace/uploads, the session
    keeps only the path, and the model still sees the image on that turn."""
    registry, skills, cfg = make_setup(tmp_path)
    llm = FakeLLM([LLMResult(content="nice photo")])
    agent = Agent(cfg.agent, llm, skills, registry)
    b64 = base64.b64encode(b"\x89PNG-fake-bytes").decode()
    parts = [{"type": "text", "text": "what is this?"},
             {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]

    reply = asyncio.run(agent.run("s1", parts))

    assert reply == "nice photo"
    msgs = agent.sessions["s1"]
    um = msgs[1]
    assert um["role"] == "user"
    assert um["content"] == "what is this?"
    saved = um["image_paths"]
    assert len(saved) == 1 and Path(saved[0]).is_file()
    assert Path(saved[0]).read_bytes() == b"\x89PNG-fake-bytes"
    assert saved[0].startswith(str(cfg.workspace / "uploads"))
    assert "base64" not in json.dumps(msgs)
    # the prompt carried a hydrated image part for the model
    im = [m for m in llm.seen[0][0] if isinstance(m.get("content"), list)]
    assert im and im[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_only_latest_images_hydrated(tmp_path):
    """Across turns only the newest image message is re-attached; older ones
    age into their text note instead of riding along in every prompt."""
    registry, skills, cfg = make_setup(tmp_path)
    shots = cfg.workspace / "mcp_images"
    shots.mkdir(parents=True)
    a = _png(shots, 10, "a.png")
    b = _png(shots, 10, "b.png")

    async def shot_a(ctx, **kw):
        return f"ok [image saved: {a} (14 bytes)]"

    async def shot_b(ctx, **kw):
        return f"ok [image saved: {b} (14 bytes)]"

    registry.tools.append(Tool("shot_a", "old screenshot", {}, shot_a))
    registry.tools.append(Tool("shot_b", "new screenshot", {}, shot_b))
    llm = FakeLLM([
        LLMResult(content="", tool_calls=[ToolCall(id="t1", name="shot_a", arguments={})]),
        LLMResult(content="r1"),
        LLMResult(content="", tool_calls=[ToolCall(id="t2", name="shot_b", arguments={})]),
        LLMResult(content="r2"),
        LLMResult(content="r3"),
    ])
    agent = Agent(cfg.agent, llm, skills, registry)
    asyncio.run(agent.run("s1", "take shot a"))
    asyncio.run(agent.run("s1", "take shot b"))
    asyncio.run(agent.run("s1", "summarize"))

    # third run: exactly one hydrated image part, and it is shot_b's
    payload = llm.seen[4][0]
    im = [m for m in payload if isinstance(m.get("content"), list)]
    assert len(im) == 1
    assert "shot_b" in im[0]["content"][0]["text"]
    # and the session itself never carries base64
    assert "base64" not in json.dumps(agent.sessions["s1"])


def test_legacy_base64_session_migrated(tmp_path):
    """Sessions saved by older builds embed base64 image_url parts — strip them
    on restore so the file and prompt slim down without losing the transcript."""
    registry, skills, cfg = make_setup(tmp_path)
    legacy = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hey"},
        {"role": "user", "content": [
            {"type": "text", "text": "[images returned by tool]"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]},
    ]
    f = cfg.state_dir / "s1.json"
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps(legacy), encoding="utf-8")

    llm = FakeLLM([LLMResult(content="ok")])
    agent = Agent(cfg.agent, llm, skills, registry, state_dir=cfg.state_dir)
    asyncio.run(agent.run("s1", "again"))

    msgs = agent.sessions["s1"]
    assert "base64" not in json.dumps(msgs)
    note = [m for m in msgs if isinstance(m["content"], str) and "removed from history" in m["content"]]
    assert note and "[images returned by tool]" in note[0]["content"]
    assert "AAAA" not in f.read_text(encoding="utf-8")  # migration is persisted too


def test_estimate_counts_image_bytes(tmp_path):
    """chars/4 alone would look tiny next to a screenshot-heavy prompt."""
    big = _png(tmp_path, 300_000, "big.png")
    msgs = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "hello world " * 10},
            {"role": "user", "content": "note", "image_paths": [str(big)]}]
    est = Agent._estimate_tokens(msgs)
    text_only = Agent._estimate_tokens(msgs[:2])
    assert est >= text_only + 300_000 // 4


def test_compaction_uses_image_estimate(tmp_path):
    """Endpoints often undercount image bytes in prompt_tokens — the estimate
    must act as a floor, or screenshot sessions dodge compaction forever."""
    registry, skills, cfg = make_setup(tmp_path)
    agent = Agent(cfg.agent, FakeLLM([LLMResult(content="x")]), skills, registry,
                  compression=CompressionCfg(context_length=1000))  # line = 500 tokens
    fired = []

    async def fake_compact(key, msgs):
        fired.append(key)

    agent._compact = fake_compact
    big = _png(tmp_path, 300_000, "big.png")
    msgs = [{"role": "system", "content": "sys"}]
    for _ in range(3):
        msgs += [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]
    msgs.append({"role": "user", "content": "note", "image_paths": [str(big)]})
    agent._last_usage["s1"] = 1  # simulated endpoint undercount

    asyncio.run(agent._maybe_compact("s1", msgs))
    assert fired == ["s1"]

    plain = [m for m in msgs if "image_paths" not in m]
    asyncio.run(agent._maybe_compact("s2", plain))
    assert fired == ["s1"]  # text-only session stays far under the line
