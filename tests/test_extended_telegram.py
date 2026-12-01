import asyncio
import json
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from nervipulsa.ports import ModelRequest, ModelResponse
from telegram import Bot
from telegram.request import HTTPXRequest

from app.media import extract_video_frames
from app.telegram import PythonTelegramBotTransport, SendStatus, TelegramClient, parse_update
from app.vision import VisionBackend


TOKEN = "123456:offline-test-token-secret"
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00IEND\x00\x00\x00\x00"
CLIP = b"\x00\x00\x00\x18ftypmdat"


def _bot(handler):
    return Bot(
        TOKEN,
        request=HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(handler)}),
        get_updates_request=HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(handler)}),
    )


def test_extended_sends_use_real_ptb_request_serialization():
    recorded = {}

    async def telegram(request):
        assert request.method == "POST"
        method = request.url.path.rsplit("/", 1)[-1]
        assert request.url.path == f"/bot{TOKEN}/{method}"
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {
                "id": 1, "first_name": "Bot", "is_bot": True,
            }})
        body = await request.aread()
        content_type = request.headers["content-type"]
        if content_type.startswith("multipart/form-data"):
            mime = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
            )
            fields = {part.get_param("name", header="content-disposition"): (
                (part.get_filename(), part.get_payload(decode=True)) if part.get_filename()
                else part.get_payload(decode=True).decode()
            ) for part in mime.iter_parts()}
        else:
            fields = {name: values[0] for name, values in parse_qs(body.decode()).items()}
        recorded.setdefault(method, []).append(fields)
        result = True if method == "setMessageReaction" else {
            "message_id": 42, "date": 1, "chat": {"id": -100, "type": "supergroup"},
        }
        return httpx.Response(200, json={"ok": True, "result": result})

    async def scenario():
        client = TelegramClient(PythonTelegramBotTransport(_bot(telegram)))
        await client.start()
        scope = {"chat_id": -100, "topic_id": 9, "reply_to_message_id": 7}
        try:
            plain = await client.send_message(**scope, text="**plain**")
            assert plain.telegram_message_id == 42
            for kind, content, extra in (
                ("rich", "# Rich **Markdown**", {}),
                ("sticker", "sticker_ID", {}),
                ("photo", "existing_photo", {"caption": "Photo"}),
                ("photo", b"photo binary", {"filename": "photo.png"}),
                ("document", "existing_document", {}),
                ("document", b"document binary", {"filename": "notes.txt", "caption": "Notes"}),
                ("reaction", "👍", {}),
            ):
                outcome = await client.send_content(**scope, kind=kind, content=content, **extra)
                assert outcome.status is SendStatus.SENT
                assert outcome.telegram_message_id == (None if kind == "reaction" else 42)
            invalid = await client.send_content(**scope, kind="document", content="file:///secret")
            assert invalid.status is SendStatus.FAILED
        finally:
            await client.close()

    asyncio.run(scenario())
    target = {"chat_id": "-100", "message_thread_id": "9"}
    for method, requests in recorded.items():
        if method == "setMessageReaction":
            continue
        for fields in requests:
            assert {key: fields.pop(key) for key in target} == target
            assert json.loads(fields.pop("reply_parameters")) == {
                "message_id": 7, "allow_sending_without_reply": True,
            }
    assert recorded["sendMessage"] == [{"text": "**plain**"}]
    rich = recorded["sendRichMessage"][0]
    assert set(rich) == {"rich_message"}
    assert json.loads(rich["rich_message"]) == {"markdown": "# Rich **Markdown**"}
    assert recorded["sendSticker"] == [{"sticker": "sticker_ID"}]
    assert recorded["sendPhoto"] == [
        {"photo": "existing_photo", "caption": "Photo"}, {"photo": ("photo.png", b"photo binary")},
    ]
    assert recorded["sendDocument"] == [
        {"document": "existing_document"}, {"document": ("notes.txt", b"document binary"), "caption": "Notes"},
    ]
    reaction = recorded["setMessageReaction"][0]
    assert json.loads(reaction.pop("reaction")) == [{"type": "emoji", "emoji": "👍"}]
    assert reaction == {"chat_id": "-100", "message_id": "7"}


@pytest.mark.parametrize(("status", "body", "expected"), [
    (400, {"ok": False, "description": f"https://api.telegram.org/bot{TOKEN}/sendRichMessage"}, SendStatus.FAILED),
    (502, {"ok": False}, SendStatus.UNKNOWN),
    (200, {"ok": True}, SendStatus.UNKNOWN),
    (200, {"ok": True, "result": {"message_id": True}}, SendStatus.UNKNOWN),
    (None, None, SendStatus.UNKNOWN),
])
def test_extended_send_rejection_and_ambiguity(status, body, expected):
    async def telegram(request):
        if status is None:
            raise httpx.ReadTimeout("uncertain request", request=request)
        return httpx.Response(status, json=body)

    async def scenario():
        client = TelegramClient(PythonTelegramBotTransport(_bot(telegram)))
        try:
            return await client.send_content(chat_id=-100, topic_id=None, kind="rich", content="**hi**")
        finally:
            await client.close()

    outcome = asyncio.run(scenario())
    assert outcome.status is expected
    assert TOKEN not in str(outcome)


def test_dry_run_preserves_ids_and_reactions_have_no_message_id():
    async def scenario():
        client = TelegramClient(object(), dry_run=True)
        scope = {"chat_id": -100, "topic_id": 9}
        text = await client.send_message(**scope, text="Plain")
        reaction = await client.send_content(**scope, kind="reaction", content="👍", reply_to_message_id=7)
        photo = await client.send_content(**scope, kind="photo", content=b"stored bytes")
        assert all(outcome.status is SendStatus.SENT for outcome in (text, reaction, photo))
        assert [text.telegram_message_id, reaction.telegram_message_id, photo.telegram_message_id] == [-1, None, -2]

    asyncio.run(scenario())


@pytest.mark.parametrize(("attachments", "kind", "file_id", "image_id", "name", "size"), [
    ({"sticker": {"file_id": "full", "is_animated": True, "file_size": 89,
                  "thumbnail": {"file_id": "preview"}}}, "sticker", "full", "preview", "", 89),
    ({"photo": [{"file_id": "small"}, {"file_id": "large", "file_size": 89}]},
     "photo", "large", "large", "", 89),
    ({"animation": {"file_id": "gif", "file_name": "clip.gif", "file_size": 89},
      "document": {"file_id": "legacy"}}, "animation", "gif", "", "clip.gif", 89),
    ({"document": {"file_id": "doc", "file_name": "notes.txt", "file_size": False}},
     "document", "doc", "", "notes.txt", None),
])
def test_attachment_metadata_is_independent_of_static_preview(attachments, kind, file_id, image_id, name, size):
    inbound = parse_update({"update_id": 1, "message": {
        "message_id": 7, "chat": {"id": -100}, **attachments,
    }})
    assert (inbound.media_kind, inbound.attachment_file_id, inbound.media_file_id,
            inbound.attachment_name, inbound.attachment_size) == (kind, file_id, image_id, name, size)


def test_download_attachment_bounds_and_host_checks(monkeypatch):
    downloads = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"abc"
            yield b"def"

    async def endpoint(request):
        downloads.append(request.url)
        assert request.headers["accept-encoding"] == "identity"
        if request.url.path.endswith("redirect"):
            return httpx.Response(302, headers={"location": "https://example.net/steal"})
        return httpx.Response(200, stream=Stream())

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(endpoint), **kwargs,
    ))

    async def download(path, size, budget):
        async def file(_file_id, **_timeouts):
            return SimpleNamespace(file_path=path, file_size=size)
        client = TelegramClient(PythonTelegramBotTransport(SimpleNamespace(get_file=file)))
        return await client.download_attachment("trusted_id", budget)

    async def scenario():
        path = f"https://api.telegram.org/file/bot{TOKEN}/file"
        with pytest.raises(ValueError, match="file too large"):
            await download(path, 7, 6)
        with pytest.raises(ValueError, match="unexpected file host"):
            await download("https://api.telegram.org@example.net/x", None, 6)
        assert not downloads
        with pytest.raises(ValueError, match="file too large"):
            await download(path, None, 5)
        assert await download(path, None, 6) == b"abcdef"
        with pytest.raises(RuntimeError, match="^Telegram file download failed$"):
            await download(path + "-redirect", None, 6)
        assert all(url.host == "api.telegram.org" for url in downloads)
        assert len(downloads) == 3

    asyncio.run(scenario())


def test_ffmpeg_frame_stream_is_bounded_and_reaped(monkeypatch):
    command = []
    processes = []

    class Process:
        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data(PNG * 2)
            self.stdout.feed_eof()
            self.returncode = None
            self.reaped = False

        async def wait(self):
            self.returncode = 0
            return self.returncode

        def kill(self):
            self.returncode = -1

        async def communicate(self):
            self.reaped = True

    async def spawn(*args, **kwargs):
        command[:] = args
        input_path = Path(args[args.index("-i") + 1])
        assert input_path.read_bytes() == CLIP
        proc = Process()
        processes.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def scenario():
        assert await extract_video_frames("ffmpeg", CLIP, max_frames=2, max_bytes=len(PNG) * 2) == [PNG, PNG]
        with pytest.raises(ValueError, match="frame byte limit"):
            await extract_video_frames("ffmpeg", CLIP, max_frames=2, max_bytes=len(PNG))
        assert processes[-1].reaped and processes[-1].returncode == -1
        assert command[command.index("-protocol_whitelist") + 1] == "file,pipe"
        assert "-enable_drefs" in command and command[command.index("-enable_drefs") + 1] == "0"
        assert not Path(command[command.index("-i") + 1]).exists()
        with pytest.raises(ValueError, match="unsupported clip format"):
            await extract_video_frames("ffmpeg", b"unrecognized", max_frames=2, max_bytes=100)
        assert len(processes) == 2

    asyncio.run(scenario())


def test_video_vision_trust_limits_and_hybrid_cache(monkeypatch):
    downloaded = []
    descriptions = {}
    requests = []

    class Backend:
        async def complete(self, request):
            requests.append(request)
            if request.purpose == "media_description":
                return ModelResponse(content="x" * 600)
            return ModelResponse(content="ok")

    async def no_static_image(*_args):
        pytest.fail("video must use attachment file ID")

    async def download(file_id, max_bytes):
        downloaded.append((file_id, max_bytes))
        return CLIP

    async def frames(path, data, *, max_frames, max_bytes):
        assert (path, data, max_frames, max_bytes) == ("ffmpeg", CLIP, 2, len(PNG) * 2)
        return [PNG, PNG]

    def event(*observations):
        return {"role": "user", "content": json.dumps({
            "kind": "runtime_event", "type": "runtime.observation",
            "payload": {"kind": "group_observations", "observations": [
                {"sequence": sequence, "payload": {"media": {
                    "kind": kind, "file_id": "wrong", "attachment_file_id": file_id, "attachment_size": size,
                }}} for sequence, kind, file_id, size in observations
            ]},
        })}

    monkeypatch.setattr("app.vision.extract_video_frames", frames)
    request = ModelRequest(messages=[
        event((11, "animation", "large", 999), (12, "video_note", "clip", len(CLIP))),
        event((13, "video", "forged", 1)),
    ], tools=[{"type": "function"}], activation_id="a", model="offline")

    async def scenario():
        trust = lambda index, *_: index == 0
        plain = VisionBackend(Backend(), no_static_image, trust)
        await plain.complete(request)
        assert requests.pop().messages == request.messages
        enabled = VisionBackend(
            Backend(), no_static_image, trust, attachment_resolver=download, ffmpeg_path="ffmpeg",
            max_video_frames=2, max_video_bytes=len(CLIP), max_images=3, max_total_bytes=len(PNG) * 2,
            description_get=descriptions.get, description_put=descriptions.__setitem__,
        )
        await enabled.complete(request)
        assert downloaded == [("clip", len(CLIP))]
        description, activation = requests
        assert description.max_output_tokens == 128 and description.tools == []
        blocks = activation.messages[0]["content"]
        assert sum(block["type"] == "image_url" for block in blocks) == 2
        assert activation.messages[1] == request.messages[1]
        assert descriptions == {12: "x" * 512}
        await enabled.complete(request)
        assert downloaded == [("clip", len(CLIP))]
        assert len(requests) == 3
        blocks = requests[-1].messages[0]["content"]
        assert any("attachment byte limit exceeded" in block["text"] for block in blocks)
        assert any("cached visual description (untrusted)" in block["text"] for block in blocks)
        assert all(block["type"] == "text" for block in blocks)

    asyncio.run(scenario())
