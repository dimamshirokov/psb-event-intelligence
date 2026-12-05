"""HTTP API + живой дашборд (Server-Sent Events). Только stdlib."""
from __future__ import annotations

import json
import logging
import queue
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .activity import activity_report
from .event_intelligence import dashboard as intelligence_dashboard
from . import api
from .intelligence import recommendations, dossier
from .diagnostics import Diagnostics, Filters
from .models import Document
from .notify import Broker
from .scheduler import Scheduler

log = logging.getLogger("engine.server")
WEB = Path(__file__).resolve().parent.parent / "web"
ALLOWED_MANUAL_SOURCES = {"rbc", "ria", "interfax", "tass", "manual"}


def make_handler(sched: Scheduler, broker: Broker):
    ctx = sched.ctx
    store, catalog = ctx.store, ctx.catalog
    diag = Diagnostics(store, catalog)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # тише в консоли: там поток сигналов
            log.debug(fmt, *args)

        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, code: int = 200) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"))

        def do_GET(self):
            self._safe(self._get)

        def do_POST(self):
            self._safe(self._post)

        def _safe(self, fn):
            """Ошибка БД или обработчика → JSON 503/500 вместо трассировки и обрыва соединения."""
            try:
                fn()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except sqlite3.Error as exc:
                log.warning("БД недоступна для %s: %s", self.path, exc)
                self._json({"error": "database unavailable", "detail": str(exc)}, 503)
            except Exception as exc:
                log.exception("ошибка обработчика %s", self.path)
                self._json({"error": "internal error", "detail": type(exc).__name__}, 500)

        def _get(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            limit = int(q.get("limit", ["300"])[0])
            if url.path in ("/", "/index.html"):
                return self._send(200, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/records":
                kind = (q.get("kind") or [None])[0]
                if kind not in {None, "product", "risk"}:
                    return self._json({"error": "Invalid signal type"}, 400)
                return self._json(api.list_records(store, catalog, min(500, max(1, limit)), kind))
            if url.path == "/api/events":
                return self._json(api.list_events(store, catalog, limit))
            if url.path == "/api/triggers":
                return self._json(api.list_triggers(store, limit))
            if url.path == "/api/raw_news":
                status = q.get("status", [None])[0]
                where, args = (" WHERE status=?", (status,)) if status else ("", ())
                return self._json(store.rows(f"SELECT id, source, url, title, published_at, status, n_events, note"
                                             f" FROM raw_news{where} ORDER BY rowid DESC LIMIT ?", (*args, limit)))
            if url.path == "/api/company_events":
                status = q.get("status", [None])[0]
                where, args = (" WHERE status=?", (status,)) if status else ("", ())
                return self._json(store.rows(f"SELECT * FROM company_events{where} ORDER BY rowid DESC LIMIT ?",
                                             (*args, limit)))
            if url.path == "/api/diagnostics":
                return self._json({"filters": Filters.from_query(q).__dict__, **diag.counts(Filters.from_query(q)),
                                   "options": diag.options()})
            if url.path == "/api/diagnostics/list":
                level = q.get("level", ["event"])[0]
                if level not in ("event", "document") or not q.get("reason"):
                    return self._json({"error": "level=event|document и reason обязательны"}, 400)
                page = int(q.get("page", ["1"])[0])
                per = min(100, int(q.get("per_page", ["20"])[0]))
                return self._json(diag.list(level, Filters.from_query(q), q["reason"][0], page, per))
            if url.path == "/api/diagnostics/item":
                level, item_id = q.get("level", ["event"])[0], (q.get("id") or [""])[0]
                card = diag.event_card(item_id) if level == "event" else diag.document_card(item_id)
                return self._json(card) if card else self._json({"error": "not found"}, 404)
            if url.path == "/api/legislation":
                sector = q.get("sector", [None])[0]
                ref = q.get("ref", [None])[0]
                inn = q.get("inn", [None])[0]
                okved = (store.company(inn) or {}).get("okved") if inn else None
                if inn and not okved:
                    return self._json([])
                rows = store.rows(
                    "WITH changes AS (SELECT title,url,text stage,published_at,"
                    " json_extract(meta,'$.ref') ref,json_extract(meta,'$.business_relevant') business_relevant,"
                    " COALESCE(json_extract(meta,'$.sectors'),'[]') sectors,"
                    " COALESCE(json_extract(meta,'$.okved_scope'),'[]') okved_scope,"
                    " ROW_NUMBER() OVER (PARTITION BY url ORDER BY published_at DESC,rowid DESC) pos"
                    " FROM raw_news WHERE source='sozd' "
                    " AND (:ref IS NULL OR json_extract(meta,'$.ref')=:ref) "
                    " AND (:sector IS NULL OR EXISTS (SELECT 1 FROM json_each(meta,'$.sectors') WHERE value=:sector))"
                    " AND (:okved IS NULL OR EXISTS (SELECT 1 FROM json_each(meta,'$.okved_scope')"
                    " WHERE :okved=value OR instr(:okved,value||'.')=1)))"
                    " SELECT title,url,stage,published_at,ref,business_relevant,sectors,okved_scope FROM changes"
                    " WHERE :ref IS NOT NULL OR pos=1 ORDER BY published_at DESC,business_relevant DESC,ref LIMIT :limit",
                    {"sector":sector,"ref":ref,"okved":okved,"limit":min(max(limit,1),100)},
                )
                for row in rows:
                    row["sectors"] = json.loads(row["sectors"])
                    row["okved_scope"] = json.loads(row["okved_scope"])
                return self._json(rows)
            if url.path == "/api/recommendations":
                kind = (q.get("kind") or [None])[0]
                if kind not in {None, "risk", "product"}:
                    return self._json({"error":"Use product or risk for kind"}, 400)
                return self._json(recommendations(store,(q.get("inn") or [None])[0],
                                                  min(300,max(1,limit)),kind=kind))
            if url.path == "/api/decisions":
                from .scoring import decisions
                inn = (q.get("inn") or [None])[0]
                return self._json(decisions(store, inn, limit=min(300, max(1, limit))))
            if url.path == "/api/scheduler":
                return self._json(store.get_state("scheduler"))
            if url.path == "/api/hypotheses":
                return self._json(intelligence_dashboard(store, min(200, max(1, limit)),
                    p1_preview=ctx.settings.get("event_intelligence", {}).get("p1_preview", False)))
            if url.path.startswith("/api/admin/") or url.path == "/api/sources":
                from . import admin
                allowed, reason = admin.authorized(self.headers)
                if not allowed:
                    return self._json({"error": reason}, 403)
                if url.path == "/api/sources":
                    from .source_registry import registry
                    return self._json(registry(store))
                if url.path == "/api/admin/overview":
                    return self._json(admin.overview(store, min(200, max(1, limit))))
                return self._json({"error": "not found"}, 404)
            if url.path == "/api/scoring/config":
                from .admin import scoring_coefficients
                return self._json(scoring_coefficients())
            if url.path == "/api/funnel":
                return self._json(api.funnel(store))
            if url.path == "/api/activity":
                try:
                    return self._json(activity_report(store, catalog, q.get("period", ["all"])[0], q.get("group", [""])[0]))
                except ValueError as exc:
                    return self._json({"error": str(exc)}, 400)
            if url.path == "/api/stats":
                return self._json(api.stats(store, catalog, dict(ctx.stats)))
            if url.path.startswith("/api/company/"):
                inn = url.path.rsplit("/", 1)[-1]
                profile = dossier(store,inn) or {}
                evs = store.rows("SELECT * FROM company_events WHERE inn=? ORDER BY event_date", (inn,))
                return self._json({**profile,"company": store.company(inn),
                                   "events": [api.event_view(store, catalog, e) for e in evs],
                                   "triggers": store.rows("SELECT * FROM triggers WHERE inn=?", (inn,))})
            if url.path == "/api/stream":
                return self._sse()
            self._json({"error": "not found"}, 404)

        def _post(self):
            if urlparse(self.path).path != "/api/ingest":
                return self._json({"error": "not found"}, 404)
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except json.JSONDecodeError:
                return self._json({"error": "bad json"}, 400)
            title = (body.get("title") or "").strip()
            if not title:
                return self._json({"error": "title is required"}, 400)
            source = body.get("source") if body.get("source") in ALLOWED_MANUAL_SOURCES else "manual"
            doc = Document(source=source, source_type="news", title=title[:300],
                           text=(body.get("text") or "")[:5000], url=(body.get("url") or "")[:500])
            store.add_raw(doc)
            if getattr(sched, "queue_only", False):
                return self._json({"raw_id":doc.id,"status":"queued"},202)
            sched.drain()  # ручная новость проходит все стадии сразу
            evs = store.rows("SELECT * FROM company_events WHERE raw_id=?", (doc.id,))
            records = [r for r in api.list_records(store, catalog, 10_000) if r["event"]["id"] in {e["id"] for e in evs}]
            self._json({"records": records, "events": [api.event_view(store, catalog, e) for e in evs]})

        def _sse(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = broker.subscribe()
            try:
                while True:
                    try:
                        kind, payload = q.get(timeout=15)
                        msg = f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    except queue.Empty:
                        msg = ": ping\n\n"
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                broker.unsubscribe(q)

    return Handler


def serve(sched: Scheduler, broker: Broker, host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(sched, broker))
    httpd.daemon_threads = True
    return httpd
