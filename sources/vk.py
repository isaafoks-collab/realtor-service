# -*- coding: utf-8 -*-
"""ВК: wall.get с публичным токеном VK_TOKEN.

Без токена источник честно отдаёт blocked:needs_token (TASK.md).
Интерфейс fetch(city) готов; включается, когда появится токен.
"""
import http.client
import json
import os
import urllib.parse
import urllib.request

from sources import social
from sources.base import RawListing, SourceBlocked, SourceError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "data", "social_channels.yml")
API = "https://api.vk.com/method/wall.get"
UA = "realtor-service/1.0"


def load_groups(path=CONFIG):
    if not path or not os.path.exists(path):
        return []
    try:
        import yaml
    except ImportError as error:
        raise SourceError("PyYAML не установлен: %s" % error)
    with open(path, encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    groups = []
    for item in (data.get("vk") or {}).get("groups") or []:
        if isinstance(item, dict) and item.get("id") and \
                item.get("enabled", True) is not False:
            groups.append(item)
    return groups


API_HOST = "api.vk.com"


def _http_json(url, params):
    """Запрос к API ВК. Адрес — только https://api.vk.com (проверяем схему
    и хост, соединение открываем с константой хоста); параметры вместе
    с токеном идут в теле POST, а не в адресе."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != API_HOST:
        raise SourceError("неожиданный адрес запроса: %s://%s" % (
            parts.scheme, parts.hostname))
    body = urllib.parse.urlencode(params)
    conn = http.client.HTTPSConnection(API_HOST, timeout=25)
    try:
        conn.request("POST", parts.path or "/", body=body, headers={
            "User-Agent": UA,
            "Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        return json.loads(response.read().decode("utf-8", "replace"))
    except Exception as error:  # noqa: BLE001
        raise SourceError("%s: %s" % (type(error).__name__, error))
    finally:
        conn.close()


def _photos(item):
    photos = []
    for attachment in item.get("attachments") or []:
        if attachment.get("type") != "photo":
            continue
        sizes = (attachment.get("photo") or {}).get("sizes") or []
        if sizes:
            url = sizes[-1].get("url")
            if url:
                photos.append(url)
    return photos


def to_raw(item, group_id, city, owner_markers=None, agent_markers=None):
    text = item.get("text") or ""
    if social.stop_phrase(text):
        return None
    fields = social.extract_fields(
        text, city=city, owner_markers_list=owner_markers,
        agent_markers_list=agent_markers)
    # Кандидат — только пост с ценой: без неё это не продажа.
    if not fields["price"]:
        return None
    if not any(fields[key] for key in (
            "price", "rooms", "area", "address", "cadastral_number")):
        return None
    post_id = str(item.get("id"))
    url = "https://vk.com/wall%s_%s" % (group_id, post_id)
    return RawListing(
        source="vk",
        source_id="%s:%s" % (group_id, post_id),
        city=city,
        address=fields["address"],
        price=fields["price"],
        rooms=fields["rooms"],
        area=fields["area"],
        phone=fields["phone"],
        is_owner_hint=fields["is_owner_hint"],
        description=text[:4000],
        url=url,
        photos=_photos(item),
        published_at=item.get("date"),
        cadastral_number=fields["cadastral_number"],
        author_type="OWNER" if fields["is_owner_hint"] else None,
        is_by_homeowner=1 if fields["is_owner_hint"] else None,
        phone_is_calltracking=0 if fields["phone"] else None,
        raw_json={
            "text": text,
            "group_id": group_id,
            "post_id": post_id,
            "owner_markers": fields["owner_markers"],
            "agent_markers": fields["agent_markers"],
            "diagnostics": fields["diagnostics"],
            "_social": True,
            "_social_source": "vk",
        },
        meta={"diagnostics": fields["diagnostics"]},
    )


def fetch(city=None, groups=None, token=None, fetcher=None, health=None):
    """fetch(city) -> [RawListing]; без токена — SourceBlocked."""
    token = token or os.environ.get("VK_TOKEN")
    if not token:
        raise SourceBlocked("blocked:needs_token")
    groups = groups if groups is not None else load_groups()
    if city:
        groups = [item for item in groups
                  if not item.get("city") or item["city"] == city]
    if not groups:
        raise SourceBlocked("blocked:no_groups")
    fetcher = fetcher or _http_json
    result = []
    for item in groups:
        group_id = str(item["id"])
        params = {
            "owner_id": group_id if group_id.startswith("-") else "-" + group_id,
            "count": 50,
            "access_token": token,
            "v": "5.199",
        }
        try:
            payload = fetcher(API, params)
        except Exception as error:  # noqa: BLE001
            if health is not None:
                health.append({"source": "vk:%s" % group_id,
                               "status": "error", "count": 0,
                               "error": str(error)})
            continue
        if payload.get("error"):
            if health is not None:
                health.append({"source": "vk:%s" % group_id,
                               "status": "error", "count": 0,
                               "error": str(payload["error"].get("error_msg"))})
            continue
        items = (payload.get("response") or {}).get("items") or []
        found = 0
        for post in items:
            raw = to_raw(post, group_id, city or item.get("city"),
                         owner_markers=item.get("owner_markers"),
                         agent_markers=item.get("agent_markers"))
            if raw:
                result.append(raw)
                found += 1
        if health is not None:
            health.append({"source": "vk:%s" % group_id,
                           "status": "ok", "count": found})
    return result
