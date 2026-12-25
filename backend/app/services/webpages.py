"""ADR-231: web pages the owner sends along with a question from the browser extension.

A page is kept on the owner's message (`data.pages`), with its address, title, what the owner had selected and the
page's text. The agents get it as a data block of its own (adapters/prompts.pages_block): in the message text it
would be cut with the conversation's history, and it must never read as the owner's words."""

from __future__ import annotations

import re
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ConversationMessage
from app.services import chat_files
from app.services.errors import DomainError

MAX_TEXT = 20_000
MAX_SELECTION = 6_000
MAX_PAGES = 3            # the newest pages of a conversation an agent reads at once
DISCUSSION_TEXT = 8_000  # a discussion has several turns, each of them reads the page again
MAX_IMAGES = 6           # pictures an agent looks at per answer (ADR-233)
MAX_VIDEOS = 3
MAX_IMAGE_BYTES = 5 * 1024 * 1024   # the extension sends JPEGs of at most 1600 px, usually 100-600 KB
MAX_CAPTIONS = 60_000    # what is said in the video on the page (ADR-234): about an hour
DISCUSSION_CAPTIONS = 20_000
MAX_LINKS = 100          # what the page links to, for the answers to link too (ADR-249)
DISCUSSION_LINKS = 40
IMAGE_NAME = "web-"      # marks an upload as a page's picture, so the extension can name no other upload


def clean(value: Any, limit: int) -> str:
    """Printable text for jsonb (Postgres refuses NUL), without runs of empty lines."""
    text = str(value or "").replace("\x00", "").replace("\r\n", "\n")
    text = re.sub(r"[ \t\xa0]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:limit]


def save_image(data: bytes) -> dict[str, Any]:
    """ADR-233: a picture the extension took from a page, kept like the chat's attachments. By its first bytes, not
    by what the sender says it is."""
    if len(data) > MAX_IMAGE_BYTES:
        raise DomainError("图片太大。", code="image_too_large")
    kind = ("jpeg" if data[:3] == b"\xff\xd8\xff" else "png" if data[:8] == b"\x89PNG\r\n\x1a\n"
            else "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else "")
    if not kind:
        raise DomainError("只收 JPEG、PNG、WebP 图片。", code="not_an_image")
    return chat_files.save(f"{IMAGE_NAME}picture.{'jpg' if kind == 'jpeg' else kind}", data, f"image/{kind}")


def images(wanted: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """The pictures (token, what the page calls them) a page carries."""
    out = []
    for token, alt in wanted[:MAX_IMAGES]:
        m = chat_files.meta(token)
        if not str(m["name"]).startswith(IMAGE_NAME) or not str(m["type"]).startswith("image/"):
            raise DomainError("这不是插件传的图片。", code="not_an_image")
        out.append({**m, "alt": clean(alt, 200).replace("\n", " ")})
    return out


def public_link(url: str) -> bool:
    """A page is written by strangers: a video address found in it must not make the platform call the owner's own
    network."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    try:
        return ip_address(host).is_global
    except ValueError:
        # letters in the last part: also refuses 127.1 and 2130706433, which some clients read as an address
        return "." in host and host.rsplit(".", 1)[1][:1].isalpha() and not host.endswith(
            (".local", ".localhost", ".internal", ".lan", ".home", ".ts.net"))


def page(url: str, title: str = "", selection: str = "", text: str = "") -> dict[str, Any]:
    url = clean(url, 2000).replace("\n", "")
    if urlsplit(url).scheme not in ("http", "https"):   # it becomes a link on the page
        url = ""
    body = str(text or "")
    return {"url": url, "title": clean(title, 300).replace("\n", " ") or url or "网页",
            "selection": clean(selection, MAX_SELECTION), "text": clean(body, MAX_TEXT),
            "cut": len(body) > MAX_TEXT}


def links(found: list[tuple[str, str]]) -> list[dict[str, str]]:
    """What the page links to, as Markdown can carry it: no brackets in the words, none in the address."""
    out: dict[str, str] = {}
    for title, url in found:
        words = " ".join(clean(title, 200).split()).replace("[", "【").replace("]", "】")
        address = re.sub(r"[()\s<>\"]", lambda m: f"%{ord(m[0]):02X}", clean(url, 1000))
        if words and urlsplit(address).scheme in ("http", "https"):
            out.setdefault(address, words)
        if len(out) == MAX_LINKS:
            break
    return [{"title": t, "url": u} for u, t in out.items()]


def changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """The same address shows something else now (a home page, a feed): a good part of its lines are new."""
    lines = {x.strip() for x in str(new.get("text") or "").split("\n") if len(x.strip()) > 8}
    before = {x.strip() for x in str(old.get("text") or "").split("\n")}
    return len(lines) >= 5 and len(lines - before) > 0.4 * len(lines)


def merge(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """The same page sent again: the new one, with what only the earlier one had (the selection, the text when it was
    left out this time) and the pictures and videos of both."""
    if not old:
        return new
    out = {**new, "selection": new.get("selection") or old.get("selection") or ""}
    if not new.get("text"):
        out.update(text=old.get("text") or "", cut=bool(old.get("cut")))
    if old.get("links") and not new.get("links"):
        out["links"] = old["links"]
    if old.get("captions") and not new.get("captions"):
        out.update(captions=old["captions"], captions_cut=bool(old.get("captions_cut")))
    if out.get("captions"):
        out.pop("captions_missing", None)
    for k in ("images", "watch"):
        if both := [*(old.get(k) or []), *[x for x in new.get(k) or [] if x not in (old.get(k) or [])]]:
            out[k] = both
    return out


def of(session: Session, conv_id: int, before_id: int | None = None) -> list[dict[str, Any]]:
    """Every page of the conversation, oldest first; one sent again (same address) counts once, the newest, with the
    pictures and videos of all of them."""
    q = select(ConversationMessage.id, ConversationMessage.data).where(
        ConversationMessage.conversation_id == conv_id, ConversationMessage.author == "owner")
    if before_id is not None:
        q = q.where(ConversationMessage.id < before_id)
    found: dict[str, dict[str, Any]] = {}
    for msg_id, data in session.execute(q.order_by(ConversationMessage.id)):
        for p in (data or {}).get("pages") or []:
            if isinstance(p, dict):
                key = str(p.get("url") or p.get("title"))
                found[key] = {**merge(found.pop(key, None), p), "id": msg_id}
    return list(found.values())


def for_prompt(session: Session, conv_id: int, before_id: int, *, discussion: bool = False) -> list[dict[str, Any]]:
    limit = DISCUSSION_TEXT if discussion else MAX_TEXT
    said = DISCUSSION_CAPTIONS if discussion else MAX_CAPTIONS
    out = [{**p, "text": str(p.get("text") or "")[:limit],
            "cut": bool(p.get("cut")) or len(str(p.get("text") or "")) > limit,
            "links": (p.get("links") or [])[:DISCUSSION_LINKS if discussion else MAX_LINKS],
            "captions": str(p.get("captions") or "")[:said],
            "captions_cut": bool(p.get("captions_cut")) or len(str(p.get("captions") or "")) > said}
           for p in of(session, conv_id, before_id)[-MAX_PAGES:]]
    left = MAX_IMAGES
    for p in reversed(out):   # the newest page's pictures first, and of one page the ones sent last
        if p.get("images"):
            p["images"] = [{**i, "path": chat_files.in_workspace(i)} for i in p["images"][-left:]] if left else []
            left -= len(p["images"])
    return out


def language(session: Session, conv_id: int, before_id: int) -> str:
    """ADR-240: what the extension's panel was set to at the owner's latest words; "" when they came from elsewhere."""
    data = session.scalar(select(ConversationMessage.data).where(
        ConversationMessage.conversation_id == conv_id, ConversationMessage.author == "owner",
        ConversationMessage.id < before_id).order_by(ConversationMessage.id.desc()).limit(1))
    return str((data or {}).get("lang") or "")


def pictures(pages: list[dict[str, Any]], workspace: str | Path) -> list[str]:
    """Where the pages' pictures are in the agent's working directory (Codex gets them attached)."""
    paths = [Path(workspace) / str(i["path"]) for p in pages for i in p.get("images") or []]
    return [str(p) for p in paths if p.is_file()]


def watch(session: Session, conv_id: int, before_id: int) -> list[str]:
    """Videos the owner wants watched whose address does not look like one (videos.find_links knows the others)."""
    return [str(u) for p in of(session, conv_id, before_id) for u in p.get("watch") or []][-MAX_VIDEOS:]


def shown(data: dict[str, Any]) -> dict[str, Any]:
    """A message's data for the browser: the lengths instead of the page's whole text and its video's captions."""
    if not data.get("pages"):
        return data
    return {**data, "pages": [{**{k: v for k, v in p.items() if k not in ("text", "captions", "links")},
                               "chars": len(str(p.get("text") or "")),
                               "caption_chars": len(str(p.get("captions") or ""))}
                              for p in data["pages"] if isinstance(p, dict)]}


def image_name(n: int, k: int, image: dict[str, Any]) -> str:
    return f"网页-{n}-图{k}{Path(str(image.get('name') or '')).suffix or '.jpg'}"


def document(p: dict[str, Any], n: int = 1) -> str:
    """The Markdown kept in a project's folder (a kickoff document every agent run reads)."""
    parts = [f"# 网页资料：{p.get('title')}", "", f"- 链接：{p.get('url') or '无'}", ""]
    if p.get("selection"):
        parts += ["## 主人选中的部分", "", str(p["selection"]), ""]
    if p.get("images"):
        parts += ["## 图片", "", *[f"![{i.get('alt') or '网页图片'}]({image_name(n, k, i)})"
                                  for k, i in enumerate(p["images"], 1)], ""]
    if p.get("captions"):
        parts += ["## 视频字幕" + ("（太长，只留了前面一部分）" if p.get("captions_cut") else ""), "",
                  str(p["captions"]), ""]
    parts += ["## 正文" + ("（太长，只留了前面一部分）" if p.get("cut") else ""), "",
              str(p.get("text") or "（没有带正文）")]
    return "\n".join(parts) + "\n"


def document_name(p: dict[str, Any], n: int) -> str:
    base = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", str(p.get("title") or "")).strip(" .")[:60] or "网页"
    return f"网页-{n}-{base}.md"
