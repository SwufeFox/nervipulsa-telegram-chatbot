"""Telegram long polling and send, on top of python-telegram-bot.

Two things this module is careful about:

**Update parsing** is total. Anything it does not understand becomes `None`
rather than an exception, because a bot that dies on a service message is a bot
that loses its poll cursor.

**Send outcomes are three-valued.** A send either succeeded, was definitively
rejected by Telegram, or is *unknown* (timeout, connection reset, 5xx, a
process that died mid-request). Collapsing unknown into failure is how a bot
posts the same message twice.

**Why the transport is still injectable.** `python-telegram-bot` owns the HTTP
session in production, but the application's durability tests need to script
failures. So `TelegramClient` accepts either an async transport (PTB) or the
older synchronous `call(method, payload)` fake, and runs the latter in a worker
thread. `getUpdates` is deliberately still driven by our own loop: the durable
inbox and the persisted offset have to be committed before the cursor moves,
which is exactly what an `Updater`/`Application` polling queue would do for us
too early.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Awaitable, Mapping, Protocol

import httpx
from httpx import PoolTimeout, create_ssl_context
from telegram import Bot, InputFile, ReplyParameters
from telegram.error import (
    BadRequest,
    Conflict,
    NetworkError as TelegramNetworkError,
    TelegramError,
    TimedOut as TelegramTimedOut,
)
from telegram.request import HTTPXRequest, RequestData
from telegram.request._requestparameter import RequestParameter

# Bot tokens appear inside Bot API URLs as `/bot<id>:<secret>/`, and PTB also
# quotes the raw token in a few messages ("The token `123:abc` was rejected").
# Both shapes are scrubbed here, matched by shape rather than by known value so
# this works for any token. This runs before any string reaches a log or the
# `sends` table, because a rejected token is exactly the case where a startup
# error gets pasted into an issue.
_TOKEN_IN_URL = re.compile(r"/bot\d+:[A-Za-z0-9_-]+")
_BARE_TOKEN = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
_FILE_ID = re.compile(r"[A-Za-z0-9_-]+")
_EXTENDED_SEND_METHODS = {
    "rich": "sendRichMessage", "sticker": "sendSticker", "reaction": "setMessageReaction",
    "photo": "sendPhoto", "document": "sendDocument",
}


class SendStatus(StrEnum):
    SENT = "sent"
    FAILED = "failed"     # Telegram said no; a retry is a new decision
    UNKNOWN = "unknown"   # we do not know; never auto-retry


@dataclass(frozen=True)
class SendOutcome:
    status: SendStatus
    telegram_message_id: int | None = None
    error: str | None = None
    error_category: str | None = None


@dataclass(frozen=True)
class InboundMessage:
    """One chat message extracted from an update. Platform fields only."""

    update_id: int
    chat_id: int
    message_id: int
    topic_id: int | None
    sender_id: int | None
    sender_label: str
    is_bot: bool
    text: str
    reply_to_message_id: int | None
    reply_to_sender_id: int | None
    created_at: float
    chat_type: str
    chat_title: str
    raw: Mapping[str, Any]
    # What kind of attachment this was, if any, and the cheapest useful hint
    # about it (a sticker's emoji, a document's name). Text and caption stay in
    # `text`; these carry the part a text-only pipeline used to drop on the
    # floor, so a bare sticker is no longer indistinguishable from silence.
    media_kind: str = ""
    media_hint: str = ""
    media_file_id: str = ""
    media_preview: str = ""
    attachment_file_id: str = ""
    attachment_name: str = ""
    attachment_size: int | None = None


@dataclass(frozen=True)
class InboundReaction:
    """A reaction change without actor identity or raw Telegram payload."""

    update_id: int
    chat_id: int
    message_id: int
    old_vote: str | None
    new_vote: str | None


class Transport(Protocol):
    """Either PTB's async transport, or a synchronous `call` fake."""

    def call(
        self, method: str, payload: dict[str, Any]
    ) -> dict[str, Any] | Awaitable[dict[str, Any]]: ...


_ERROR_CATEGORIES = frozenset({"timeout", "network", "api_rejected", "pool_timeout", "conflict", "unknown"})


def safe_error_category(category: str | None) -> str:
    """Never expose untrusted transport-provided text in diagnostic logs."""
    return category if category in _ERROR_CATEGORIES else "unknown"


class TransportError(Exception):
    def __init__(self, *, kind: str, detail: str, status: int | None = None,
                 category: str | None = None) -> None:
        super().__init__(detail)
        self.kind = kind            # "rejected" | "indeterminate"
        self.detail = detail
        self.status = status
        self.category = safe_error_category(category)


def _telegram_error_category(exc: TelegramError) -> str:
    # BadRequest and TimedOut both inherit from NetworkError in PTB.
    if isinstance(exc, BadRequest):
        return "api_rejected"
    if isinstance(exc, TelegramTimedOut):
        return "timeout"
    if isinstance(exc, TelegramNetworkError):
        return "network"
    if type(exc) is TelegramError and str(exc) == "Invalid server response":
        return "network"
    return "api_rejected"


def _short(exc: BaseException, token: str | None = None) -> str:
    """A message that is safe to log: never carries the token.

    Some transport errors quote the request URL, and the URL contains the bot
    token. That string ends up in logs and in the send record, so it is
    scrubbed here rather than trusted to be absent.
    """
    text = str(exc).strip() or exc.__class__.__name__
    text = _TOKEN_IN_URL.sub("/bot<redacted>", text)
    text = _BARE_TOKEN.sub("<redacted-token>", text)
    if token:
        text = text.replace(token, "<redacted-token>")
    return text[:300]


class PollingRequest(HTTPXRequest):
    """PTB's dedicated getUpdates client, used by one poll at a time."""

    def __init__(self) -> None:
        # Reopening the connection pool should not reload the CA certificates
        # on the event loop. Use HTTPX's default verification settings once.
        super().__init__(connection_pool_size=1, httpx_kwargs={"verify": create_ssl_context()})

    async def do_request(self, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
        try:
            return await super().do_request(*args, **kwargs)
        except TelegramTimedOut as exc:
            if isinstance(exc.__cause__, PoolTimeout):
                # A sequential poll timing out on an occupied pool cannot
                # make progress with the same client. Discard only that pool.
                await self.shutdown()
                await self.initialize()
            raise


def create_telegram_bot(token: str) -> Bot:
    return Bot(token, get_updates_request=PollingRequest())


class PythonTelegramBotTransport:
    """The production transport: python-telegram-bot's async `Bot`.

    PTB owns the HTTP session and timeouts. This adapter maps its exceptions
    onto the `rejected` / `indeterminate` split the rest of the app relies on.
    `initialize()`/`shutdown()` are exposed as `start()`/`close()` so the
    session is opened and closed by the caller's lifecycle, not by import.
    """

    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._download_limit = asyncio.Semaphore(2)
        self._download_rate_lock = asyncio.Lock()
        self._next_download_at = 0.0

    async def download_image(self, file_id: str, max_bytes: int) -> bytes:
        return await self.download_attachment(file_id, max_bytes)

    async def download_attachment(self, file_id: str, max_bytes: int) -> bytes:
        """Download through Telegram's authenticated API with a hard streaming cap."""
        try:
            return await self._download_attachment(file_id, max_bytes)
        except (httpx.HTTPError, TelegramError, TimeoutError, KeyError, TypeError):
            # HTTP exceptions can include the authenticated download URL.
            raise RuntimeError("Telegram file download failed") from None

    async def _download_attachment(self, file_id: str, max_bytes: int) -> bytes:
        from urllib.parse import urlsplit

        if max_bytes <= 0:
            raise ValueError("empty download budget")
        async with self._download_limit:
            async with asyncio.timeout(30):
                async with self._download_rate_lock:
                    loop = asyncio.get_running_loop()
                    delay = self._next_download_at - loop.time()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    self._next_download_at = loop.time() + 0.2
                file = await self._bot.get_file(file_id, read_timeout=10, write_timeout=10, connect_timeout=10, pool_timeout=10)
                if file.file_size is not None and file.file_size > max_bytes:
                    raise ValueError("file too large")
                url = file.file_path or ""
                parsed = urlsplit(url)
                if parsed.scheme != "https" or parsed.netloc.lower() not in {
                    "api.telegram.org", "api.telegram.org:443",
                }:
                    raise ValueError("unexpected file host")
                async with httpx.AsyncClient(follow_redirects=False, timeout=10.0) as client:
                    async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                        response.raise_for_status()
                        if response.status_code != 200:
                            raise ValueError("unexpected status")
                        if response.headers.get("content-encoding", "identity").lower() != "identity":
                            raise ValueError("unexpected content encoding")
                        size = response.headers.get("content-length")
                        if size and size.isascii() and size.isdecimal() and int(size) > max_bytes:
                            raise ValueError("file too large")
                        data = bytearray()
                        async for chunk in response.aiter_raw(chunk_size=65536):
                            if len(data) + len(chunk) > max_bytes:
                                raise ValueError("file too large")
                            data.extend(chunk)
                        return bytes(data)

    async def start(self) -> None:
        """Open the session.

        PTB's `initialize()` calls `getMe` by itself, so a bad token fails here
        rather than at the first poll. It is wrapped for the same reason as
        every other call: `InvalidToken` quotes the raw token in its message,
        and this string is printed to the console by `run_live`.
        """
        try:
            await self._bot.initialize()
        except TelegramError as exc:
            category = _telegram_error_category(exc)
            raise TransportError(
                kind="indeterminate" if category in {"timeout", "network"} else "rejected",
                detail=_short(exc, getattr(self._bot, "token", None)), category=category,
            ) from exc

    async def close(self) -> None:
        await self._bot.shutdown()

    async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._dispatch(method, payload)
        except TransportError:
            raise
        except TelegramError as exc:
            category = _telegram_error_category(exc)
            if method == "getUpdates":
                if isinstance(exc, TelegramTimedOut) and isinstance(exc.__cause__, PoolTimeout):
                    category = "pool_timeout"
                elif isinstance(exc, Conflict):
                    category = "conflict"
            raise TransportError(
                kind="indeterminate" if category in {"timeout", "network", "pool_timeout"} else "rejected",
                detail=_short(exc, getattr(self._bot, "token", None)), category=category,
            ) from exc

    async def _dispatch(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "getUpdates":
            timeout = payload.get("timeout")
            timeout = int(timeout) if isinstance(timeout, int) and timeout > 0 else 0
            updates = await self._bot.get_updates(
                offset=payload.get("offset"),
                limit=payload.get("limit"),
                timeout=timeout,
                allowed_updates=payload.get("allowed_updates"),
                # PTB adds the poll window to this margin. A non-blocking
                # poll still needs time to receive the HTTP response.
                read_timeout=10.0,
            )
            return {"ok": True, "result": [update.to_dict() for update in updates]}

        if method == "sendMessage":
            reply_parameters = None
            raw_reply = payload.get("reply_parameters")
            if isinstance(raw_reply, Mapping) and isinstance(raw_reply.get("message_id"), int):
                reply_parameters = ReplyParameters(
                    message_id=raw_reply["message_id"],
                    allow_sending_without_reply=bool(
                        raw_reply.get("allow_sending_without_reply", False)
                    ),
                )
            message = await self._bot.send_message(
                chat_id=payload["chat_id"],
                text=payload["text"],
                message_thread_id=payload.get("message_thread_id"),
                reply_parameters=reply_parameters,
            )
            return {"ok": True, "result": {"message_id": message.message_id}}

        if method in _EXTENDED_SEND_METHODS.values():
            # Use the same PTB request and URL for Rich Messages and explicit
            # file-ID sends. PTB's typed file methods also accept local paths.
            parameters = dict(payload)
            for field in ("photo", "document"):
                if isinstance(data := parameters.get(field), bytes):
                    parameters[field] = InputFile(data, filename=parameters.pop("filename", None))
            request_data = RequestData(parameters=[
                RequestParameter.from_input(key, value) for key, value in parameters.items()
            ])
            try:
                result = await self._bot.request.post(
                    url=f"{self._bot.base_url}/{method}", request_data=request_data,
                )
            except (KeyError, TypeError):
                raise TransportError(kind="indeterminate", detail="invalid Telegram response",
                                     category="network") from None
            return {"ok": True, "result": result}

        if method == "getMe":
            user = await self._bot.get_me()
            return {"ok": True, "result": user.to_dict()}

        if method == "deleteMessage":
            deleted = await self._bot.delete_message(
                chat_id=payload["chat_id"], message_id=payload["message_id"]
            )
            return {"ok": True, "result": bool(deleted)}

        # Nothing else is used by this application. Failing loudly beats a
        # silently ignored call the caller believes succeeded.
        raise TransportError(
            kind="rejected", detail=f"unsupported Telegram method: {method}"
        )


class TelegramClient:
    """The Bot API surface this application actually uses, as coroutines.

    `transport` is either an async transport (PTB) or a synchronous
    `call(method, payload)` fake, which is run in a worker thread.
    """

    def __init__(self, transport: Transport | PythonTelegramBotTransport, *,
                 dry_run: bool = False) -> None:
        self._transport = transport
        self.dry_run = dry_run
        self._is_async = inspect.iscoroutinefunction(getattr(transport, "call", None))
        self._dry_run_counter = 0

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        """Open the transport's session, if it has one."""
        hook = getattr(self._transport, "start", None)
        if hook is not None:
            result = hook()
            if inspect.isawaitable(result):
                await result

    async def close(self) -> None:
        """Close the transport's session, if it has one."""
        hook = getattr(self._transport, "close", None)
        if hook is not None:
            result = hook()
            if inspect.isawaitable(result):
                await result

    async def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._is_async:
            return await self._transport.call(method, payload)
        return await asyncio.to_thread(self._transport.call, method, payload)

    async def download_image(self, file_id: str, max_bytes: int) -> bytes:
        downloader = getattr(self._transport, "download_image", None)
        if downloader is None:
            raise RuntimeError("image downloads unavailable")
        return await downloader(file_id, max_bytes)

    async def download_attachment(self, file_id: str, max_bytes: int) -> bytes:
        downloader = getattr(self._transport, "download_attachment", None)
        if downloader is None:
            raise RuntimeError("attachment downloads unavailable")
        return await downloader(file_id, max_bytes)

    # -- inbound -----------------------------------------------------------

    async def get_updates(
        self, *, offset: int | None, timeout: int = 25, limit: int = 50
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "limit": limit,
            "allowed_updates": ["message", "edited_message", "message_reaction"],
        }
        if offset is not None:
            payload["offset"] = offset
        response = await self._call("getUpdates", payload)
        result = response.get("result")
        return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []

    # -- outbound ----------------------------------------------------------

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        topic_id: int | None = None,
    ) -> SendOutcome:
        """Send, and classify the outcome into sent / failed / unknown."""
        payload = self._message_target(chat_id, topic_id, reply_to_message_id)
        payload["text"] = text
        return await self._send("sendMessage", payload)

    async def send_content(
        self, *, chat_id: int, topic_id: int | None, kind: str, content: str | bytes,
        reply_to_message_id: int | None = None, filename: str | None = None,
        caption: str | None = None,
    ) -> SendOutcome:
        """Send rich Markdown, a file ID, durable upload bytes, or an emoji reaction."""
        rejected = SendOutcome(SendStatus.FAILED, error="invalid Telegram content",
                               error_category="api_rejected")
        if kind == "text" and isinstance(content, str):
            return await self.send_message(chat_id=chat_id, topic_id=topic_id, text=content,
                                           reply_to_message_id=reply_to_message_id)
        method = _EXTENDED_SEND_METHODS.get(kind)
        if method is None or not content:
            return rejected
        if kind == "reaction":
            if not isinstance(content, str) or type(reply_to_message_id) is not int or reply_to_message_id <= 0:
                return rejected
            return await self._send(method, {
                "chat_id": chat_id, "message_id": reply_to_message_id,
                "reaction": [{"type": "emoji", "emoji": content}],
            })

        payload = self._message_target(chat_id, topic_id, reply_to_message_id)
        if kind == "rich":
            if not isinstance(content, str):
                return rejected
            payload["rich_message"] = {"markdown": content}
        elif isinstance(content, str) and _FILE_ID.fullmatch(content):
            payload[kind] = content
        elif kind in {"photo", "document"} and isinstance(content, bytes):
            payload[kind] = content
            if filename is not None:
                payload["filename"] = filename
        else:
            return rejected
        if kind in {"photo", "document"} and caption is not None:
            payload["caption"] = caption
        return await self._send(method, payload)

    @staticmethod
    def _message_target(chat_id: int, topic_id: int | None,
                        reply_to_message_id: int | None) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id}
        if reply_to_message_id is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": True,
            }
        if topic_id is not None:
            payload["message_thread_id"] = topic_id
        return payload

    async def _send(self, method: str, payload: dict[str, Any]) -> SendOutcome:
        reaction = method == "setMessageReaction"
        if self.dry_run:
            if reaction:
                return SendOutcome(SendStatus.SENT)
            self._dry_run_counter += 1
            return SendOutcome(SendStatus.SENT, telegram_message_id=-self._dry_run_counter)
        try:
            response = await self._call(method, payload)
        except TransportError as exc:
            if exc.kind == "rejected":
                return SendOutcome(SendStatus.FAILED, error=exc.detail,
                                   error_category=safe_error_category(exc.category))
            # Timeout / reset / 5xx / unparseable: the message may be visible.
            return SendOutcome(SendStatus.UNKNOWN, error=exc.detail,
                               error_category=safe_error_category(exc.category))
        result = response.get("result")
        if reaction:
            if result is True:
                return SendOutcome(SendStatus.SENT)
            return SendOutcome(SendStatus.UNKNOWN, error="no reaction confirmation in response")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if type(message_id) is int:
            return SendOutcome(SendStatus.SENT, telegram_message_id=message_id)
        return SendOutcome(SendStatus.UNKNOWN, error="no message_id in response")

    async def get_me(self) -> dict[str, Any]:
        return (await self._call("getMe", {})).get("result") or {}

    async def delete_message(self, *, chat_id: int, message_id: int) -> bool:
        try:
            await self._call(
                "deleteMessage", {"chat_id": chat_id, "message_id": message_id}
            )
            return True
        except TransportError:
            return False


# -- parsing ---------------------------------------------------------------


def parse_update(update: Mapping[str, Any]) -> InboundMessage | None:
    """Extract a chat message from an update. Returns None for anything else.

    Covers plain messages, forum topic messages (`is_topic_message` +
    `message_thread_id`), and `reply_to_message`. Edited messages are treated as
    new input: the user changed what they said, which is worth re-reading.
    """
    update_id = update.get("update_id")
    if not isinstance(update_id, int):
        return None
    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, Mapping):
        return None

    chat = message.get("chat")
    if not isinstance(chat, Mapping):
        return None
    chat_id = chat.get("id")
    message_id = message.get("message_id")
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return None

    sender = message.get("from") if isinstance(message.get("from"), Mapping) else {}
    sender_id = sender.get("id") if isinstance(sender.get("id"), int) else None
    sender_label = _display_name(sender) or (str(chat.get("title") or "unknown"))

    # `message_thread_id` is the forum topic; in a private chat it can be the
    # topic of a linked discussion, which is also the right grouping key.
    topic_id = message.get("message_thread_id")
    topic_id = topic_id if isinstance(topic_id, int) and message.get("is_topic_message") else None

    body = message.get("text")
    if not isinstance(body, str):
        caption = message.get("caption")
        body = caption if isinstance(caption, str) else ""

    reply_to = message.get("reply_to_message")
    reply_to_id = None
    reply_to_sender = None
    if isinstance(reply_to, Mapping):
        rid = reply_to.get("message_id")
        reply_to_id = rid if isinstance(rid, int) else None
        origin = reply_to.get("from")
        if isinstance(origin, Mapping) and isinstance(origin.get("id"), int):
            reply_to_sender = origin["id"]

    date = message.get("date")
    media_kind, media_hint = _media_of(message)
    media_file_id, media_preview = _image_reference(message, media_kind)
    attachment = _attachment(message, media_kind)
    attachment_file_id = attachment.get("file_id")
    attachment_name = attachment.get("file_name")
    attachment_size = attachment.get("file_size")

    return InboundMessage(
        update_id=update_id,
        chat_id=chat_id,
        message_id=message_id,
        topic_id=topic_id,
        sender_id=sender_id,
        sender_label=sender_label,
        is_bot=bool(sender.get("is_bot")),
        text=body,
        reply_to_message_id=reply_to_id,
        reply_to_sender_id=reply_to_sender,
        created_at=float(date) if isinstance(date, int) else 0.0,
        chat_type=str(chat.get("type") or ""),
        chat_title=str(chat.get("title") or ""),
        raw=update,
        media_kind=media_kind,
        media_hint=media_hint,
        media_file_id=media_file_id,
        media_preview=media_preview,
        attachment_file_id=attachment_file_id if isinstance(attachment_file_id, str) else "",
        attachment_name=attachment_name if isinstance(attachment_name, str) else "",
        attachment_size=attachment_size if type(attachment_size) is int and attachment_size >= 0 else None,
    )


def _attachment(message: Mapping[str, Any], kind: str) -> Mapping[str, Any]:
    item = message.get(kind)
    if kind == "photo":
        item = item[-1] if isinstance(item, list) and item else None
    return item if isinstance(item, Mapping) else {}


def _image_reference(message: Mapping[str, Any], kind: str) -> tuple[str, str]:
    if kind not in {"photo", "sticker"}:
        return "", ""
    item: Any = _attachment(message, kind)
    preview = ""
    if kind == "sticker" and (item.get("is_animated") or item.get("is_video")):
        item = item.get("thumbnail")
        preview = "animated sticker static preview"
    file_id = item.get("file_id") if isinstance(item, Mapping) else None
    return (file_id if isinstance(file_id, str) else "", preview)


def _media_of(message: Mapping[str, Any]) -> tuple[str, str]:
    """Classify an attachment and pull out the cheapest useful hint.

    Only what Telegram already puts in the update: no download, no API call.
    A sticker's emoji is the whole content of most sticker replies, so losing
    it turns a deliberate reaction into a blank message.

    Order matters only in that Telegram sends at most one of these per message;
    the list is ordered by how specific the hint is.
    """
    sticker = message.get("sticker")
    if isinstance(sticker, Mapping):
        emoji = sticker.get("emoji")
        parts = [emoji] if isinstance(emoji, str) and emoji else []
        if sticker.get("is_animated"):
            parts.append("animated")
        if sticker.get("is_video"):
            parts.append("video")
        pack = sticker.get("set_name")
        if isinstance(pack, str) and pack:
            parts.append(f"pack:{pack}")
        return "sticker", " ".join(parts)

    if isinstance(message.get("photo"), list) and message["photo"]:
        # The last entry is the largest render Telegram offers.
        largest = message["photo"][-1]
        if isinstance(largest, Mapping):
            width, height = largest.get("width"), largest.get("height")
            if isinstance(width, int) and isinstance(height, int):
                return "photo", f"{width}x{height}"
        return "photo", ""

    for kind, keys in (
        ("animation", ("file_name", "mime_type")),
        ("video", ("duration", "file_name")),
        ("video_note", ("duration", "length")),
        ("voice", ("duration",)),
        ("audio", ("title", "performer", "duration")),
        ("document", ("file_name", "mime_type")),
    ):
        blob = message.get(kind)
        if not isinstance(blob, Mapping):
            continue
        hints = [str(blob[key]) for key in keys if blob.get(key) not in (None, "")]
        return kind, " ".join(hints)

    return "", ""


def _display_name(user: Mapping[str, Any]) -> str:
    username = user.get("username")
    if isinstance(username, str) and username:
        return username
    parts = [
        user.get("first_name"),
        user.get("last_name"),
    ]
    joined = " ".join(str(p) for p in parts if isinstance(p, str) and p.strip())
    return joined.strip()


def parse_reaction_update(update: Mapping[str, Any]) -> InboundReaction | None:
    """Parse 👍/👎 state changes only; never retain who reacted."""
    update_id = update.get("update_id")
    reaction = update.get("message_reaction")
    if not isinstance(update_id, int) or not isinstance(reaction, Mapping):
        return None
    chat = reaction.get("chat")
    chat_id = chat.get("id") if isinstance(chat, Mapping) else None
    message_id = reaction.get("message_id")
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return None
    return InboundReaction(
        update_id=update_id,
        chat_id=chat_id,
        message_id=message_id,
        old_vote=_reaction_vote(reaction.get("old_reaction")),
        new_vote=_reaction_vote(reaction.get("new_reaction")),
    )


def _reaction_vote(value: Any) -> str | None:
    """Map a user's current reaction set to one explicit vote."""
    if not isinstance(value, list):
        return None
    emojis = {
        item.get("emoji")
        for item in value
        if isinstance(item, Mapping) and item.get("type") == "emoji"
    }
    positive = "👍" in emojis
    negative = "👎" in emojis
    if positive == negative:
        return None
    return "up" if positive else "down"
