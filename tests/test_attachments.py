"""Non-image message attachments are saved to the workspace and reported to the model."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

from bot.gateway import build_message_payload, _save_attachment


def fake_att(filename="report.pdf", size=100, data=b"%PDF-1.4 fake", image=False, ctype=None):
    async def read():
        return data
    return SimpleNamespace(filename=filename, size=size, read=read,
                           content_type=ctype or ("image/png" if image else "application/pdf"))


def test_non_image_saved_and_note_has_path(tmp_path):
    out = tmp_path / "uploads"
    payload = asyncio.run(build_message_payload(
        "summarize this", [fake_att()], 8, 3, save_dir=out))
    files = list(out.glob("*_report.pdf"))
    assert len(files) == 1 and files[0].read_bytes().startswith(b"%PDF")
    assert str(files[0]) in payload
    assert "read_file" in payload and "summarize this" in payload


def test_small_image_still_inline_not_saved(tmp_path):
    out = tmp_path / "uploads"
    payload = asyncio.run(build_message_payload(
        "look", [fake_att("pic.png", image=True, ctype="image/png")], 8, 3,
        save_dir=out))
    assert isinstance(payload, list)  # multimodal parts, image inline as base64
    assert not out.exists() or not list(out.glob("*"))


def test_oversized_image_falls_back_to_save(tmp_path):
    out = tmp_path / "uploads"
    big = fake_att("huge.png", size=9 * 1024 * 1024, image=True)
    payload = asyncio.run(build_message_payload("look", [big], 8, 3, save_dir=out))
    saved = list(out.glob("*_huge.png"))
    assert saved and str(saved[0]) in payload


def test_filename_sanitized_and_extension_kept(tmp_path):
    att = fake_att("../../etc/passwd report (final).pdf")
    saved = asyncio.run(_save_attachment(att, tmp_path))
    name = Path(saved).name
    assert "/" not in name and name.endswith(".pdf") and "_" in name


def test_save_failure_returns_none_note(tmp_path):
    class Boom:
        filename = "x.pdf"
        size = 10
        async def read(self):
            raise OSError("disk full")
    payload = asyncio.run(build_message_payload("hi", [Boom()], 8, 3,
                                                save_dir=tmp_path))
    assert "(could not be saved)" in payload


def test_no_save_dir_keeps_legacy_note(tmp_path):
    payload = asyncio.run(build_message_payload("hi", [fake_att()], 8, 3))
    assert payload.strip().endswith("[attachment: report.pdf]")


def test_too_large_file_refused(tmp_path):
    att = fake_att("big.bin", size=200 * 1024 * 1024)
    assert asyncio.run(_save_attachment(att, tmp_path)) is None
    assert not list(tmp_path.iterdir())
