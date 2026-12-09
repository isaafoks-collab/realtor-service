# -*- coding: utf-8 -*-
"""Telegram без API: веб-превью t.me/s/<канал>.

Каналы — в data/social_channels.yml. Пост разбирается регэкспами
(sources/social.py); сомнительные срабатывания идут в diagnostics.
"""
import http.client
import json
import os
import re
import urllib.parse

from sources.base import RawListing, SourceError
from sources import social

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "data", "social_channels.yml")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
PHOTO_RE = re.compile(r"background-image\s*:\s*url\(['\"]?(.*?)['\"]?\)")


def load_channels(path=CONFIG):
    """Список telegram-каналов из YAML; нет файла -> пусто."""
    if not path or not os.path.exists(path):
        return []
    try:
        import yaml
    except ImportError as error:
        raise SourceError("PyYAML не установлен: %s" % error)
    with open(path, encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    channels = []
    for item in data.get("telegram") or []:
        if not isinstance(item, dict) or not item.get("channel"):
            continue
        if item.get("enabled", True) is False:
            continue
        channels.append(item)
    return channels


HOST = "t.me"


def _http_get(url):
    """Страница превью канала. Адрес — только https://t.me/…: схему и хост
    проверяем, соединение открываем с константой хоста."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != HOST:
        raise SourceError("неожиданный адрес запроса: %s://%s" % (
            parts.scheme, parts.hostname))
    target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    conn = http.client.HTTPSConnection(HOST, timeout=25)
    try:
        conn.request("GET", target, headers={
            "User-Agent": UA,
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        })
        response = conn.getresponse()
        if response.status != 200:
            raise SourceError("HTTP %d" % response.status)
        return response.read().decode("utf-8", "replace")
    except Exception as error:  # noqa: BLE001 - источник может быть недоступен
        raise SourceError("%s: %s" % (type(error).__name__, error))
    finally:
        conn.close()


def _photos_of(node):
    photos = []
    for wrap in node.select(".tgme_widget_message_photo_wrap"):
        match = PHOTO_RE.search(wrap.get("style") or "")
        if match:
            photos.append(match.group(1))
    for image in node.select("img"):
        source = image.get("src") or image.get("data-src")
        if source and source not in photos:
            photos.append(source)
    return photos


def parse_post_text(text, channel, post_id, city=None, published_at=None,
                    photos=None, owner_markers=None, agent_markers=None,
                    url=None):
    """Текст поста -> (RawListing|None, diagnostics)."""
    stopped = social.stop_phrase(text)
    if stopped:
        return None, [{
            "reason": "stop_phrase",
            "value": stopped,
            "snippet": social._snippet(text),
        }]
    fields = social.extract_fields(
        text, city=city, owner_markers_list=owner_markers,
        agent_markers_list=agent_markers)
    diagnostics = list(fields["diagnostics"])
    has_realty = any(fields[key] for key in (
        "price", "rooms", "area", "address", "cadastral_number"))
    if fields["owner_markers"] and fields["rent_markers"]:
        diagnostics.append({
            "reason": "owner_marker_in_rent",
            "value": ", ".join(fields["owner_markers"]),
            "snippet": social._snippet(fields["text"]),
        })
    # Кандидат — только пост с найденной ценой. Без цены это новость,
    # правила группы или иной «пост-не-продажа», а не объект.
    if not fields["price"]:
        if fields["rent_markers"]:
            diagnostics.append({
                "reason": "rent_skipped",
                "value": ",".join(fields["rent_markers"]),
                "snippet": social._snippet(fields["text"]),
            })
        elif has_realty:
            diagnostics.append({
                "reason": "no_price",
                "value": "",
                "snippet": social._snippet(fields["text"]),
            })
        return None, diagnostics
    if not has_realty:
        return None, diagnostics

    post_id = str(post_id)
    url = url or "https://t.me/%s/%s" % (channel, post_id)
    raw = RawListing(
        source="telegram",
        source_id="%s:%s" % (channel, post_id),
        city=city,
        address=fields["address"],
        price=fields["price"],
        rooms=fields["rooms"],
        area=fields["area"],
        phone=fields["phone"],
        is_owner_hint=fields["is_owner_hint"],
        description=fields["text"][:4000],
        url=url,
        photos=photos or [],
        published_at=published_at,
        cadastral_number=fields["cadastral_number"],
        author_type="OWNER" if fields["is_owner_hint"] else None,
        is_by_homeowner=1 if fields["is_owner_hint"] else None,
        phone_is_calltracking=0 if fields["phone"] else None,
        raw_json={
            "text": fields["text"],
            "channel": channel,
            "post_id": post_id,
            "url": url,
            "photos": photos or [],
            "owner_markers": fields["owner_markers"],
            "agent_markers": fields["agent_markers"],
            "diagnostics": diagnostics,
            "_social": True,
            "_social_source": "telegram",
        },
        meta={"diagnostics": diagnostics},
    )
    return raw, diagnostics


def parse_channel_html(html, channel, city=None, owner_markers=None,
                       agent_markers=None):
    """HTML t.me/s/<канал> -> (raws, diagnostics)."""
    try:
        from bs4 import BeautifulSoup
    except ImportError as error:
        raise SourceError("beautifulsoup4 не установлен: %s" % error)
    soup = BeautifulSoup(html, "html.parser")
    raws, diagnostics = [], []
    for node in soup.select(".tgme_widget_message[data-post]"):
        data_post = node.get("data-post") or ""
        post_id = data_post.rsplit("/", 1)[-1]
        if not post_id.isdigit():
            continue
        text_node = node.select_one(".tgme_widget_message_text")
        text = text_node.get_text("\n", strip=True) if text_node else ""
        time_node = node.select_one("time")
        published = time_node.get("datetime") if time_node else None
        raw, found = parse_post_text(
            text, channel, post_id, city=city, published_at=published,
            photos=_photos_of(node), owner_markers=owner_markers,
            agent_markers=agent_markers)
        diagnostics.extend(found)
        if raw:
            raws.append(raw)
    return raws, diagnostics


def fetch(city=None, channels=None, fetcher=None, health=None):
    """fetch(city) -> [RawListing]; health — необязательный список статусов."""
    channels = channels if channels is not None else load_channels()
    if city:
        channels = [item for item in channels
                    if not item.get("city") or item["city"] == city]
    fetcher = fetcher or _http_get
    raws, seen = [], set()
    if not channels:
        raise SourceError("нет telegram-каналов в data/social_channels.yml")
    for item in channels:
        channel = str(item["channel"]).lstrip("@")
        url = "https://t.me/s/%s" % channel
        try:
            html = fetcher(url)
            found, diagnostics = parse_channel_html(
                html, channel, city=item.get("city") or city,
                owner_markers=item.get("owner_markers"),
                agent_markers=item.get("agent_markers"))
            raws.extend(found)
            if health is not None:
                health.append({
                    "source": "telegram:%s" % channel,
                    "status": "ok",
                    "count": len(found),
                    "diagnostics": diagnostics,
                })
        except Exception as error:  # noqa: BLE001 - один канал не валит сбор
            if health is not None:
                health.append({
                    "source": "telegram:%s" % channel,
                    "status": "error",
                    "error": "%s: %s" % (type(error).__name__, error),
                    "count": 0,
                })
            continue
    unique = []
    for raw in raws:
        if raw.source_id in seen:
            continue
        seen.add(raw.source_id)
        unique.append(raw)
    return unique


def load_fixture(path, city=None, owner_markers=None, agent_markers=None):
    """Офлайн-прогон: JSON со списком реальных постов."""
    with open(path, encoding="utf-8") as handle:
        posts = json.load(handle)
    raws, diagnostics = [], []
    for post in posts:
        raw, found = parse_post_text(
            post.get("text") or "", post.get("channel") or "fixture",
            post.get("post_id") or "0", city=post.get("city") or city,
            published_at=post.get("published_at"),
            photos=post.get("photos") or [],
            owner_markers=owner_markers, agent_markers=agent_markers,
            url=post.get("url"))
        diagnostics.extend(found)
        if raw:
            raws.append(raw)
    return raws, diagnostics
