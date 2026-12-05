"""Сравнение интеграций newsworker и Trafilatura с прежним кодом на одинаковых страницах (ТЗ 2.0, 3.1–3.2, 8).

Каждая страница загружается один раз и сохраняется в кеш (`--cache`), оба разборщика получают один и тот же
HTML. Повторный запуск с `--offline` воспроизводит результат на сохранённых страницах без сети.

    .venv/bin/python -m benchmarks.oss_compare --out output/oss
    .venv/bin/python -m benchmarks.oss_compare --out output/oss --offline

Списки: newsworker (`FeedExtractor.get_feed` + `extract_undated_listing`) против поиска ссылок по
`article_path`. Статьи: Trafilatura (`bare_extraction`) против разбора по CSS-классам издателя. Метрики:
число карточек, доля датированных, дубли, время; длина текста, наличие даты, совпадение даты со списком,
названные организации и события правил в тексте. Разметки нет: «лучше/хуже» по качеству не выводится."""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from engine.extract import Extractor
from engine.models import Document
from engine.oss import fulltext, newsworker_listing, versions
from engine.sources.niche import Links, NicheSource
from engine.sources.press import PRESS_FEEDS, PressPage
from engine.sources.rss import ARTICLE_FEEDS
from engine.sources.tavily import canonical_url, read_publisher
from engine.textutil import find_org_names

LISTINGS = [  # имя, список, article_path, CSS-классы текста и даты прежнего разбора (config/sources.yaml), keep_query
    ("fasie", "https://fasie.ru/", r"/press/fund/[^/]+/", ("text", "plane_date"), ()),
    ("mb35", "https://mb35.ru/novosti/", r"/novosti/[^/]+/", ("newsSingle-main__text", "newsSingle-top__date"), ()),
    ("technopark16", "https://technopark-16.ru/news/", r"/news/[^/]+\.php", ("article__body", "article__date"), ()),
    ("retail_openings", "https://www.retail.ru/news/theme/the-opening-and-closing-of-stores/", r"/news/[^/]+/",
     (None, None), ()),
    ("himgrad", "https://himgrad.ru/press/news.php", r"/press/news-detail\.php", (None, None), ("id",)),
]
RSS = {"cnews": "https://www.cnews.ru/inc/rss/news.xml",
       "agroinvestor": "https://www.agroinvestor.ru/feed/public-agronews.xml"}
PRESS = ("corpmsp", "my_business")


class Pages:
    def __init__(self, root: Path, offline: bool):
        self.root, self.offline = root, offline
        root.mkdir(parents=True, exist_ok=True)
        index = root / "index.json"
        self.index = json.loads(index.read_text()) if index.exists() else {}

    def get(self, url, hosts, keep_query=(), content_types=("text/html",)):
        key = hashlib.sha256(url.encode()).hexdigest()[:20]
        path = self.root / f"{key}.html"
        if path.exists():
            return self.index[url]["final"], path.read_text(encoding="utf-8"), 0.0
        if self.offline:
            raise FileNotFoundError(url)
        started = time.perf_counter()
        final, html = read_publisher(url, hosts, keep_query=keep_query, content_types=content_types)
        elapsed = time.perf_counter() - started
        path.write_text(html, encoding="utf-8")
        self.index[url] = {"final": final, "file": path.name, "fetched": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        (self.root / "index.json").write_text(json.dumps(self.index, ensure_ascii=False, indent=1))
        return final, html, elapsed


def hosts_of(url):
    host = urlsplit(url).hostname.removeprefix("www.")
    return {host, "www." + host}


def pct(values, q):
    if not values:
        return None
    values = sorted(values)
    return round(values[min(len(values) - 1, int(round(q * (len(values) - 1))))] * 1000, 1)


def article_metrics(extractor, source, title, text, url, published):
    if not text:
        return {"ok": False}
    doc = Document(source, "company_press", title or "", text, url, published or "2026-01-01", {})
    return {"ok": True, "chars": len(text), "has_date": bool(published), "date": published, "title": bool(title),
            "orgs": len(set(find_org_names(text))), "rule_events": len(extractor.extract(doc))}


def selectors_article(html, body):
    if not body:
        return None
    reader = PressPage(None, {"title": "h1", "text": body})
    reader.feed(html)
    rows = list(reader.normalized())
    titles = [r["title"] for r in rows if r.get("title")]
    text = "\n".join(" ".join(line.split()) for r in reader.cards
                     for line in "".join(r.get("text", [])).splitlines() if line.strip())[:12_000]
    return (titles[0] if titles else "", text) if len(text) >= 120 else None


def compare_listing(pages, extractor, name, url, path_re, classes, keep_query, per_listing):
    import re

    body, date_class = classes
    hosts = hosts_of(url)
    origin, html, _ = pages.get(url, hosts, keep_query)
    pattern = re.compile(path_re)

    def accept(value):
        try:
            target = canonical_url(urljoin(origin, value), hosts, keep_query)
        except ValueError:
            return None
        return target if pattern.fullmatch(urlsplit(target).path) else None

    started = time.perf_counter()
    reader = Links()
    reader.feed(html)
    raw_links = [u for u in (accept(v) for v in reader.urls) if u]
    links_time = time.perf_counter() - started
    items, info = newsworker_listing.listing(origin, html)
    nw = [dict(i, url=accept(i["url"])) for i in items]
    nw_ok = [i for i in nw if i["url"]]
    listing = {
        "source": name, "url": url,
        "links": {"found": len(raw_links), "unique": len(set(raw_links)), "duplicates": len(raw_links) - len(set(raw_links)),
                  "dated": 0, "ms": round(links_time * 1000, 1)},
        "newsworker": {"found": len(items), "accepted": len(nw_ok), "dated": sum(1 for i in nw_ok if i["published_at"]),
                       "strategy": info["strategy"], "patterns": info["patterns"], "feeds": info["feeds"],
                       "ms": round(info["seconds"] * 1000, 1),
                       "only_newsworker": len({i["url"] for i in nw_ok} - set(raw_links)),
                       "only_links": len(set(raw_links) - {i["url"] for i in nw_ok})},
    }
    rows = []
    by_url = {i["url"]: i for i in nw_ok}
    targets = sorted(by_url, key=lambda u: by_url[u]["published_at"] or "", reverse=True)[:per_listing] or \
        list(dict.fromkeys(raw_links))[:per_listing]
    for target in targets:
        try:
            final, page, fetch_s = pages.get(target, hosts, keep_query)
        except Exception as exc:  # noqa: BLE001
            rows.append({"source": name, "url": target, "error": type(exc).__name__})
            continue
        listed = (by_url.get(target) or {}).get("published_at")
        t0 = time.perf_counter()
        traf = fulltext.extract(page, final)
        t_traf = time.perf_counter() - t0
        t0 = time.perf_counter()
        sel = selectors_article(page, body)
        sel_date = None
        if sel is not None:  # дата прежним способом: метаданные страницы или класс даты
            spec = {"name": name, "url": url, "body": body, "date": date_class, "region": "-", "niche": "-", "expected_events": [],
                    "article_path": path_re, "per_poll": 1}
            sel_doc = NicheSource(spec)._selectors(final, page)
            sel_date = sel_doc and sel_doc.get("published_at")
        t_sel = time.perf_counter() - t0
        rows.append({
            "source": name, "url": final, "listing_date": listed,
            "trafilatura": {**article_metrics(extractor, name, traf and traf["title"], traf and traf["text"], final,
                                              traf and traf["published_at"]), "ms": round(t_traf * 1000, 2),
                            "date_matches_listing": bool(traf and listed and traf["published_at"] == listed)},
            "selectors": {**article_metrics(extractor, name, sel and sel[0], sel and sel[1], final, sel_date),
                          "ms": round(t_sel * 1000, 2), "available": body is not None,
                          "date_matches_listing": bool(listed and sel_date == listed)},
        })
    return listing, rows


def compare_rss(pages, extractor, name, url, limit):
    domain, selector = ARTICLE_FEEDS[name]
    hosts = {domain, "www." + domain}
    _, xml, _ = pages.get(url, hosts_of(url), content_types=("application/rss+xml", "application/xml", "text/xml"))
    root = ET.fromstring(xml.encode("utf-8"))
    rows = []
    for item in [el for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "item"][:limit]:
        link = (item.findtext("link") or "").strip()
        title = (item.findtext("title") or "").strip()
        preview = (item.findtext("description") or "").strip()
        try:
            final, page, _ = pages.get(link, hosts)
        except Exception as exc:  # noqa: BLE001
            rows.append({"source": name, "url": link, "error": type(exc).__name__})
            continue
        t0 = time.perf_counter()
        traf = fulltext.extract(page, final)
        t_traf = time.perf_counter() - t0
        t0 = time.perf_counter()
        sel = selectors_article(page, selector)
        t_sel = time.perf_counter() - t0
        rows.append({"source": name, "url": final, "rss_preview_chars": len(preview), "listing_date": None,
                     "trafilatura": {**article_metrics(extractor, name, traf and traf["title"], traf and traf["text"], final,
                                                       traf and traf["published_at"]), "ms": round(t_traf * 1000, 2),
                                     "title_matches_rss": bool(traf and title.casefold() in traf["title"].casefold())},
                     "selectors": {**article_metrics(extractor, name, sel and sel[0], sel and sel[1], final, None),
                                   "ms": round(t_sel * 1000, 2), "available": True,
                                   "title_matches_rss": bool(sel and title.casefold() in sel[0].casefold())}})
    return rows


def summarize(rows):
    out = {}
    for engine in ("trafilatura", "selectors"):
        scoped = [r[engine] for r in rows if "error" not in r and r[engine].get("available", True)]
        ok = [r for r in scoped if r.get("ok")]
        out[engine] = {
            "pages": len(scoped), "extracted": len(ok),
            "median_chars": int(statistics.median([r["chars"] for r in ok])) if ok else None,
            "with_date": sum(1 for r in ok if r["has_date"]),
            "date_matches_listing": sum(1 for r in scoped if r.get("date_matches_listing")),
            "orgs_total": sum(r["orgs"] for r in ok), "rule_events_total": sum(r["rule_events"] for r in ok),
            "p50_ms": pct([r["ms"] / 1000 for r in scoped], 0.5), "p95_ms": pct([r["ms"] / 1000 for r in scoped], 0.95),
        }
    return out


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="output/oss")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--per-listing", type=int, default=6)
    args = parser.parse_args(argv)
    if not (newsworker_listing.available() and fulltext.available()):
        raise SystemExit("нужны newsworker и trafilatura: .venv/bin/pip install -r requirements-oss.txt")
    out = Path(args.out)
    pages = Pages(out / "pages", args.offline)
    extractor = Extractor()
    listings, articles, errors = [], [], []
    for name, url, path_re, body, keep in LISTINGS:
        try:
            listing, rows = compare_listing(pages, extractor, name, url, path_re, body, keep, args.per_listing)
            listings.append(listing)
            articles.extend(rows)
        except Exception as exc:  # noqa: BLE001
            errors.append({"source": name, "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
    rss_rows = []
    for name, url in RSS.items():
        try:
            rss_rows.extend(compare_rss(pages, extractor, name, url, args.per_listing))
        except Exception as exc:  # noqa: BLE001
            errors.append({"source": name, "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
    report = {"versions": versions(), "pages_cached": len(pages.index), "listings": listings,
              "niche_articles": {"summary": summarize(articles),
                                 "summary_with_selectors": summarize([r for r in articles if r["selectors"].get("available")]),
                                 "rows": articles},
              "rss_articles": {"summary": summarize(rss_rows), "rows": rss_rows}, "errors": errors}
    (out / "oss-compare.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
    print(json.dumps({k: report[k] for k in ("versions", "pages_cached", "errors")}, ensure_ascii=False))
    for row in listings:
        print(row["source"], "links", row["links"], "newsworker", {k: v for k, v in row["newsworker"].items() if k != "patterns"})
    print("niche", json.dumps(report["niche_articles"]["summary"], ensure_ascii=False))
    print("niche_with_selectors", json.dumps(report["niche_articles"]["summary_with_selectors"], ensure_ascii=False))
    print("rss", json.dumps(report["rss_articles"]["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
