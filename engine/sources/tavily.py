"""Ограниченный поиск публикаций; доказательства берутся из страницы издателя."""

import ipaddress
import os
import re
import socket
import time
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from ..event_intelligence import verification_query
from ..models import Document, short_hash
from ..oss import fulltext
from .base import LIMITER, USER_AGENT, Source, ssl_context
from .integration import SourceUnavailable, request_json
from .news_window import in_news_window, news_window
from .press import PRESS_FEEDS, PressPage, date_iso

API = "https://api.tavily.com/search"


def canonical_url(value, hosts, keep_query=()):
    """https-адрес разрешённого хоста без фрагмента; из строки запроса остаются только ключи keep_query
    (например, стабильный `id` карточки у сайтов на Битрикс)."""
    p = urlsplit(value)
    host = p.hostname or ""
    if (
        p.scheme != "https"
        or p.port not in (443, None)
        or p.username
        or p.password
        or host not in hosts
    ):
        raise ValueError("unsupported publisher URL")
    query = ""
    if keep_query and p.query:
        query = urlencode([(k, v) for k, v in parse_qsl(p.query) if k in keep_query])
    return urlunsplit(("https", host, p.path or "/", query, ""))


def public_url(value, hosts, keep_query=()):
    url = canonical_url(value, hosts, keep_query)
    addresses = socket.getaddrinfo(urlsplit(url).hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(
        not ipaddress.ip_address(row[4][0]).is_global for row in addresses
    ):
        raise ValueError("publisher resolved to non-public address")
    return url


class PublisherRedirect(HTTPRedirectHandler):
    max_redirections = 3

    def __init__(self, hosts, allow=None, keep_query=()):
        self.hosts = hosts
        self.allow = allow
        self.keep_query = keep_query

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = public_url(newurl, self.hosts, self.keep_query)
        if self.allow and not self.allow(target):
            raise ValueError("publisher redirect is outside the permitted paths")
        return super().redirect_request(req, fp, code, msg, headers, target)


def read_publisher(url, hosts, *, content_types=("text/html",), allow=None, conditional=None, response_cache=None,
                   keep_query=(), cafile=None):
    """cafile — дополнительный корневой сертификат (НУЦ Минцифры для части госсайтов); проверка TLS не отключается."""
    url = public_url(url, hosts, keep_query)
    if allow and not allow(url):
        raise ValueError("publisher URL is outside the permitted paths")
    LIMITER.wait(urlsplit(url).hostname)
    opener = build_opener(
        ProxyHandler({}), HTTPSHandler(context=ssl_context(cafile)), PublisherRedirect(hosts, allow, keep_query)
    )
    with opener.open(
        Request(url, headers={"User-Agent": USER_AGENT, **(conditional or {})}), timeout=10
    ) as response:
        if response.headers.get_content_type() not in content_types:
            raise ValueError("publisher served an unexpected content type")
        raw = response.read(2_000_001)
        encoding = response.headers.get_content_charset() or "utf-8"
        final_url = canonical_url(response.geturl(), hosts, keep_query)
        if response_cache is not None:
            for name in ("ETag", "Last-Modified"):
                if value := response.headers.get(name):
                    response_cache[name] = value
    if len(raw) > 2_000_000:
        raise ValueError("publisher response exceeds limit")
    return final_url, raw.decode(encoding, "replace")


class PageDate(HTMLParser):
    def __init__(self):
        super().__init__()
        self.value = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and (attrs.get("property") or attrs.get("itemprop")) in {
            "article:published_time",
            "datePublished",
        }:
            self.value = attrs.get("content")


def publication(url, html):
    """(title, text, published, engine) первичной публикации или None.

    Сначала Trafilatura (текст и дата из разметки страницы), затем прежний разбор по классам издателя.
    Без даты публикации на самой странице документ не принимается."""
    extracted = fulltext.extract(html, url)
    if extracted and extracted["title"] and extracted["published_at"]:
        return extracted["title"], extracted["text"], extracted["published_at"], "trafilatura"
    host = urlsplit(url).hostname.removeprefix("www.")
    preset = next(
        (
            data
            for data in PRESS_FEEDS.values()
            if urlsplit(data[0]).hostname.removeprefix("www.") == host
        ),
        None,
    )
    content = preset[5] if preset and preset[5] else "article"
    reader = PressPage(None, {"title": "h1", "text": content})
    reader.feed(html)
    row = next(
        (
            row
            for row in reader.normalized()
            if len(row.get("text", "")) >= 120 and row.get("title")
        ),
        None,
    )
    if not row:
        return None
    reader = PageDate()
    reader.feed(html)
    published = reader.value
    if published and re.fullmatch(r"\d{2}-\d{2}-\d{4}", published):
        published = datetime.strptime(published, "%d-%m-%Y").date().isoformat()
    if not published and preset:
        selectors = {
            "corpmsp.ru": "news-detail__date",
            "economy.gov.ru": "e-material__date",
            "xn--90aifddrld7a.xn--p1ai": "news__date",
            "export67.com": "news__date",
        }
        selector = selectors.get(host)
        if selector:
            reader = PressPage(None, {"date": selector})
            reader.feed(html)
            days = {
                date_iso(row["date"]) for row in reader.normalized() if row.get("date")
            }
            days.discard(None)
            published = next(iter(days)) if len(days) == 1 else None
    try:
        date.fromisoformat((published or "")[:10])
    except ValueError:
        return None
    return row["title"], row["text"][:12_000], published, "selectors"


class Tavily:
    def __init__(self, key=None, request=request_json):
        self.key = os.getenv("TAVILY_API_KEY", "") if key is None else key
        self.provider = os.getenv("SEARCH_PROVIDER", "tavily").strip() or "tavily"
        self.request = request

    def search(self, query, domains, start, end, topic="general"):
        if not self.key:
            raise SourceUnavailable("blocked_credentials")
        payload = {
            "query": query,
            "topic": topic,
            "start_date": (start - timedelta(days=1)).isoformat(),
            "end_date": (end + timedelta(days=1)).isoformat(),
            "include_domains": list(domains),
            "include_published_date": True,
            "search_depth": "basic",
            "max_results": 5,
            "include_answer": False,
            "include_raw_content": False,
            "include_usage": True,
        }
        response = self.request(
            API, payload=payload, headers={"Authorization": f"Bearer {self.key}"}
        )
        if not isinstance(response, dict) or not isinstance(
            response.get("results"), list
        ):
            raise SourceUnavailable("degraded", "invalid_schema")
        return response["results"], (response.get("usage") or {}).get("credits")


class TavilySource(Source):
    name = "tavily"

    def __init__(
        self, tasks, per_poll=3, daily_limit=12, client=None, fetch_page=read_publisher,
        window_days=30, verification_domains=(),
    ):
        self.tasks = tasks
        self.per_poll = per_poll
        self.daily_limit = daily_limit
        self.client = client or Tavily()
        self.fetch_page = fetch_page
        self.window_days = window_days
        self.verification_domains = verification_domains

    def fetch(self, store):
        if getattr(self.client, "provider", "tavily") != "tavily":
            raise SourceUnavailable("disabled", "search_provider_disabled")
        if not self.client.key:
            raise SourceUnavailable("blocked_credentials")
        from ..workbench_admin import active_search_tasks, strategy_progress

        start, end = news_window(self.window_days)
        today = end.isoformat()
        previous = store.get_state(self.name)
        tried = previous.get("requests", 0) if previous.get("day") == today else 0
        cursor = previous.get("cursor", 0)
        docs, traces, seen = [], [], set()
        failure = None
        cap = min(self.per_poll, self.daily_limit - tried)
        verification = verification_query(store, self.verification_domains) if cap > 0 and self.verification_domains else None
        tasks = [verification] if verification else []
        profiles = active_search_tasks(store, today)
        # Высвобождаем место активным профилям, сохраняя поиски для проверки и YAML-план.
        if profiles and len(tasks) < cap:
            tasks.append(profiles[cursor % len(profiles)])
        tasks.extend(self.tasks[(cursor + index) % len(self.tasks)]
                     for index in range(max(0, min(cap - len(tasks), len(self.tasks)))))
        for task in tasks:
            task_id = task.get("verification_task")
            if not task_id:
                cursor += 1
            domains = task["domains"]
            query_start = end - timedelta(days=task["window_days"] - 1) if task.get("profile") else start
            requested = False
            hosts = ({form for domain in domains for form in (domain, "www." + domain)}
                     if not task.get("profile") else set(domains))
            cache_key = "tavily:" + short_hash(task["query"], tuple(domains), query_start, end, task.get("topic", "general"))
            try:
                cached = store.cache_get(cache_key, 6 * 3600)
                if cached is None:
                    tried += 1
                    requested = True
                    rows, credits = self.client.search(task["query"], domains, query_start, end, task.get("topic", "general"))
                    store.cache_put(cache_key, [{"url": row["url"]} for row in rows if isinstance(row, dict) and isinstance(row.get("url"), str)])
                else:
                    rows, credits = cached, 0
            except SourceUnavailable as exc:
                failure = exc
                strategy_progress(store, task, today, requested=requested, error=exc.code)
                traces.append({"task": task["kind"], "error": exc.code})
                if task_id and exc.code != "http_429":
                    store.set_state("verify:" + task_id, {"attempt": task["attempt"], "retry_at": time.time() + 21_600,
                                                          "error": exc.code})
                break  # не повторяем подряд тот же отказ доступа или лимита
            strategy_progress(store, task, today, requested=requested, credits=credits)
            trace = {
                "task": task["kind"],
                "query": task["query"],
                "credits": credits,
                "found": len(rows),
                "collected": 0,
            }
            traces.append(trace)
            for row in rows[:task.get("result_limit", 5)]:
                try:
                    url = canonical_url(row["url"], hosts)
                    if url in seen or store.rows(
                        "SELECT 1 FROM raw_news WHERE url IN (?,?) LIMIT 1",
                        (url, url.rstrip("/")),
                    ):
                        continue
                    seen.add(url)
                    if task.get("profile"):
                        from .workbench import PublicReader

                        code, origin, _, body = PublicReader(hosts, timeout=10).read(url)
                        if code != 200:
                            continue
                        html = body.decode("utf-8", errors="replace")
                    else:
                        origin, html = self.fetch_page(url, hosts)
                    found = publication(origin, html)
                    if (
                        not found
                        or origin != url
                        and store.rows(
                            "SELECT 1 FROM raw_news WHERE url=? LIMIT 1", (origin,)
                        )
                    ):
                        continue
                    title, text, published, engine = found
                    if not in_news_window(published, query_start, end):
                        continue
                except (KeyError, TypeError, ValueError, OSError):
                    continue
                trace["collected"] += 1
                docs.append(
                    Document(
                        self.name,
                        "company_press",
                        title,
                        text,
                        origin,
                        published,
                        {
                            "origin_url": origin,
                            "record_id": origin,
                            "discovery_task": task["kind"],
                            "discovery_query": task["query"],
                            "content_scope": "article",
                            "fulltext_engine": engine,
                            **({"verification_task": task_id} if task_id else {}),
                        },
                    )
                )
            if task_id:
                store.set_state("verify:" + task_id, {"attempt": task["attempt"], "retry_at": time.time() + 21_600 * task["attempt"],
                                                      "error": None if trace["collected"] else "no_new_evidence"})
        store.set_state(
            self.name,
            {
                "day": today,
                "requests": tried,
                "cursor": cursor,
                "last_searches": traces,
                "status": failure.status
                if failure
                else (
                    "live_verified" if traces else previous.get("status", "configured")
                ),
                "error": failure.code if failure else None,
                "documents": len(docs),
            },
        )
        return docs
