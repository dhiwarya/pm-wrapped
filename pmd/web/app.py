"""The web application (Detailed Design Part 1 §2-1, §4-1; Part 2 §7).

Every changing request is a POST from PMD's own pages. Each action writes hand
tables only, then redirects back with a short message.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..config import Config
from ..data import db, hand, retention, views, work
from ..data.hand import InputError, TeamImportError
from ..rules.changes import highlights
from ..rules import schedule
from ..run.lock import Busy, exclusive_run_inputs
from . import activity, people, present, reports, selection
from .guard import GuardMiddleware

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals.update(
    STATUS=present.STATUS,
    OUTCOME=present.OUTCOME,
    ITEM_STATE=present.ITEM_STATE,
    COLOURS=hand.COLOURS,
    COLOUR_TILE=present.COLOUR_TILE,
    COLOUR_WORD=present.COLOUR_WORD,
    TASK_STATUSES=hand.TASK_STATUSES,
    TASK_STATUS_WORD=present.TASK_STATUS_WORD,
    plural=present.plural,
    short_date=present.short_date,
    version=__version__,
    asset_versions={name: hashlib.sha256((HERE / "static" / name).read_bytes()).hexdigest()[:12]
                    for name in ("pmd.css", "pmd.js", "story.js", "theme.js")},
    RUN_RESULT=present.RUN_RESULT,
    BLOCKER_WORD=present.BLOCKER_WORD,
    KIND_WORD=present.KIND_WORD,
    LINK_WORD=present.LINK_WORD,
    SOURCE_ROLES=hand.SOURCE_ROLES,
    json_pretty=present.json_pretty,
    TASK_STATUS=present.TASK_STATUS,
    digest_inline=present.digest_inline,
    relative_time=present.relative_time,
    exact_local_time=present.exact_local_time,
)
templates.env.filters["fromjson"] = json.loads


def default_spawner(config: Config, config_path: Path | None) -> Callable[[list[str]], None]:
    """Start a PM Dash command as its own process and return at once (Part 1 §2-1)."""

    def spawn(args: list[str]) -> None:
        logs = config.data_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True, mode=0o700)
        cmd = [sys.executable, "-m", "pmd.cli", *(["--config", str(config_path)] if config_path else []), *args]
        with open(logs / f"{args[0]}.log", "ab") as log:
            subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, cwd=config.data_dir)

    return spawn


def safe_back(value: object, default: str) -> str:
    """Only a path on this site may be a redirect target (no open redirect)."""
    text = str(value or "")
    if not text.startswith("/") or text.startswith("//") or "\\" in text or "\n" in text or "\r" in text:
        return default
    return text


def with_query(url: str, **params: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("msg", "err", *params)]
    query += [(k, v) for k, v in params.items() if v]
    return urlunsplit(("", "", parts.path, urlencode(query), parts.fragment))


def redirect(url: str, *, msg: str = "", err: str = "") -> RedirectResponse:
    return RedirectResponse(with_query(url, msg=msg, err=err), status_code=303)


async def team_input(form):
    upload = form.get("team_file")
    if isinstance(upload, UploadFile) and upload.filename:
        if Path(upload.filename).suffix.lower() not in (".md", ".csv"):
            raise TeamImportError(["Choose a Markdown (.md) or CSV (.csv) file."])
        try:
            return (await upload.read()).decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise TeamImportError(["Save the team file as UTF-8 text and upload it again."]) from exc
    return str(form.get("team", ""))


templates.env.globals["with_query"] = with_query
templates.env.globals["work_ref"] = present.work_ref
templates.env.globals["duration"] = activity.duration
SETTINGS_TABS = ("project", "agent", "schedules", "general")
CLOCK_TIME = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"


def scoped_project(conn: sqlite3.Connection, request: Request) -> sqlite3.Row | None:
    key = request.query_params.get("p")
    project = hand.get_project(conn, key) if key else None
    return project if project and project["state"] == "ACTIVE" else None


def create_app(config: Config, *, now: Callable[[], datetime] | None = None, config_path: Path | None = None,
               spawn: Callable[[list[str]], None] | None = None) -> FastAPI:
    app = FastAPI(title="PM Dash", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.state.now = now or (lambda: datetime.now(UTC))
    app.state.spawn = spawn or default_spawner(config, config_path)
    db.open_store(config.db_path).close()

    app.add_middleware(GuardMiddleware, config=config)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
        conn = db.connect(config.db_path)
        try:
            if request.method in ("GET", "HEAD"):
                conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()

    def render(request: Request, name: str, ctx: dict, *, nav: str = "", status: int = 200,
               conn: sqlite3.Connection | None = None, scope_path: str | None = None) -> HTMLResponse:
        own = conn is None
        conn = conn or db.connect(config.db_path)
        try:
            now_ = app.state.now()
            head = ctx.get("head") or present.header(conn, now_)
            scope = ctx.get("scope") or scoped_project(conn, request)
            options = present.project_menu(conn, now_)
            counts = ctx.get("work_counts") or present.work_lists(conn, scope["key"] if scope else None)["work_counts"]
            manual_scope = (scope is not None and "reason" in ctx and not ctx["reason"]
                            and not present.work_sources(conn, scope["key"]))
            feeds = ctx.get("feeds") or views.feed_status(conn)
            freshness = present.freshness(feeds, present.zone(conn), head["snapshot"], now_,
                                          schedule_enabled=head["schedule_enabled"])
            agent = ctx.get("agent_queue") or work.agent_queue(conn, now_, data_dir=config.data_dir,
                                                               project_key=scope["key"] if scope else None)
            counts = {**counts, "agent": len(agent["working"]) + len(agent["queued"])}
            status_data = activity.payload(conn, now_, agent=agent, run_id=ctx["selected"]["id"] if nav == "runs" else None)
            time_context = {"time_now": now_, "time_zone": present.zone(conn)}
        finally:
            if own:
                conn.close()
        menu_path = scope_path or request.url.path
        menu_url = "/settings/project" if scope_path is None and menu_path.startswith("/p/") else menu_path + "?" + request.url.query
        ctx = {
            "head": head,
            "nav": nav,
            "scope": scope,
            "scope_key": scope["key"] if scope else "",
            "project_options": options,
            "scope_url": with_query(menu_url, p="", project=""),
            "work_counts": counts,
            "manual_scope": manual_scope,
            "freshness": freshness,
            "activity": status_data,
            "agent_status": agent["status"],
            "toolbar_runs": [r for r in status_data["running"] if r["parent_run_id"] is None],
            "reading_work": any(activity.reading_work(r) for r in status_data["running"]),
            "active_feeds": {r["feed"]: r for r in reversed(status_data["running"])},
            "msg": request.query_params.get("msg", "")[:300],
            "err": request.query_params.get("err", "")[:300],
            **time_context, **ctx,
        }
        return templates.TemplateResponse(request, name, ctx, status_code=status)

    def project_or_404(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
        project = hand.get_project(conn, key)
        if project is None:
            raise StarletteHTTPException(status_code=404)
        return project

    async def act(request: Request, default_back: str, fn: Callable[[dict], str | tuple[str, str]], *, team=False):
        key = request.query_params.get("p")

        def scoped_target(target):
            return with_query(target, p=key) if key and "p" not in dict(parse_qsl(urlsplit(target).query)) else target

        async with request.form() as fields:
            form = dict(fields)
            back = safe_back(form.get("back"), default_back)
            try:
                if team:
                    form["team"] = await team_input(form)
                result = fn(form)
            except TeamImportError as exc:
                return JSONResponse({"team_errors": exc.errors}, status_code=422)
            except (InputError, Busy) as exc:
                return redirect(scoped_target(back), err=str(exc))
            except sqlite3.IntegrityError:
                return redirect(scoped_target(back), err="That change conflicts with data already stored. Nothing was saved.")
        msg, target = (result, back) if isinstance(result, str) else result
        return redirect(scoped_target(target), msg=msg)

    @app.exception_handler(StarletteHTTPException)
    async def not_found(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            return render(request, "notfound.html", {}, status=404)
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code)

    # ------------------------------------------------------------ views

    @app.get("/activity.json")
    def activity_status(request: Request, run_id: int | None = None, after_id: int | None = None,
                        agent_page: bool = False, item_id: int | None = None, action_version: str | None = None,
                        conn: sqlite3.Connection = Depends(get_conn)):
        scope = scoped_project(conn, request)
        now_ = app.state.now()
        agent = work.agent_queue(conn, now_, data_dir=config.data_dir, project_key=scope["key"] if scope else None)
        data = activity.payload(conn, now_, agent=agent, run_id=run_id, after_id=after_id)
        if agent_page:
            data["agent_html"] = templates.env.get_template("_agent_queue.html").render(
                queue=agent, scope_key=scope["key"] if scope else "", time_now=now_, time_zone=present.zone(conn),
            )
        if item_id is not None:
            data["agent_item_html"] = templates.env.get_template("_agent_chip.html").render(queue=agent, item_id=item_id)
        if action_version is not None and item_id is not None and (item := work.visible_item(conn, item_id)):
            actions = conn.execute("SELECT * FROM agent_action WHERE work_item_id = ? ORDER BY id DESC",
                                   (item_id,)).fetchall()
            data["agent_actions"] = [dict(id=row["id"], step=row["step"], kind_label=present.work_word(row["kind"]))
                                     for row in actions if row["result"] is None]
            version = present.action_version(actions)
            if version != action_version:
                detail = work.work_item_detail(conn, item["source_key"], item["kind"], item["number"],
                                               project_key=item["project_key"])
                ctx = present.work_detail(conn, now_, detail, artifact_path)
                data["work_history_html"] = templates.get_template("_work_timeline.html").render(
                    **ctx, time_now=now_, time_zone=present.zone(conn),
                )
                data["action_version"] = version
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get("/", response_class=HTMLResponse)
    def work_overview(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        scope = scoped_project(conn, request)
        ctx = present.work_overview(conn, app.state.now(), scope)
        return render(request, "work_overview.html", ctx, nav="work", conn=conn)

    @app.get("/today", response_class=HTMLResponse)
    def today_view(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        now = app.state.now()
        scope = scoped_project(conn, request)
        ctx = present.build_today(conn, now, present.header(conn, now), scope)
        digest = views.digest(conn)
        if digest:
            ctx.update(digest_summary(digest, scope))
        return render(request, "today.html", ctx, nav="today", conn=conn)

    @app.get("/pulls")
    def pulls_redirect(request: Request):
        return RedirectResponse("/work/pulls" + ("?" + request.url.query if request.url.query else ""), status_code=303)

    @app.get("/work/pulls", response_class=HTMLResponse)
    @app.get("/work/issues", response_class=HTMLResponse)
    def work_list(request: Request, f: str = "open", repo: str = "", conn: sqlite3.Connection = Depends(get_conn)):
        page = request.url.path.rsplit("/", 1)[-1]
        scope = scoped_project(conn, request)
        lists = present.work_lists(conn, scope["key"] if scope else None)
        sources = present.work_sources(conn, scope["key"] if scope else None)
        ctx = present.work_list(conn, app.state.now(), lists[page], page, f, repo, sources)
        return render(request, "work_list.html", {**ctx, "work_counts": lists["work_counts"]}, nav=page, conn=conn)

    @app.get("/work/reviews", response_class=HTMLResponse)
    def work_reviews(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        scope = scoped_project(conn, request)
        ctx = present.work_reviews(conn, app.state.now(), scope["key"] if scope else None)
        return render(request, "work_reviews.html", ctx, nav="reviews", conn=conn)

    @app.get("/work/agent", response_class=HTMLResponse)
    def agent_queue_page(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        scope = scoped_project(conn, request)
        queue = work.agent_queue(conn, app.state.now(), data_dir=config.data_dir, project_key=scope["key"] if scope else None)
        return render(request, "work_agent.html", {"agent_queue": queue}, nav="agent", conn=conn)

    @app.get("/work/pulls/{source_key}/{number:int}", response_class=HTMLResponse)
    @app.get("/work/issues/{source_key}/{number:int}", response_class=HTMLResponse)
    def work_detail(request: Request, source_key: str, number: int, conn: sqlite3.Connection = Depends(get_conn)):
        page = request.url.path.split("/", 3)[2]
        scope = scoped_project(conn, request)
        kind = "PR" if page == "pulls" else "ISSUE"
        detail = work.work_item_detail(conn, source_key, kind, number, project_key=scope["key"] if scope else None)
        if detail["item"] is None:
            raise StarletteHTTPException(status_code=404)
        now_ = app.state.now()
        ctx = present.work_detail(conn, now_, detail, artifact_path)
        ctx["agent_queue"] = work.agent_queue(conn, now_, data_dir=config.data_dir, project_key=scope["key"] if scope else None)
        return render(request, "work_detail.html", ctx, nav=page, conn=conn, scope_path=f"/work/{page}")

    def chat_item(request, conn, source_key, number):
        scope = scoped_project(conn, request)
        item = work.visible_chat(conn, source_key, number, scope["key"] if scope else None)
        if item is None:
            raise StarletteHTTPException(status_code=404)
        return item

    @app.get("/work/pulls/{source_key}/{number:int}/chat.json")
    def pull_chat_status(request: Request, source_key: str, number: int, conn: sqlite3.Connection = Depends(get_conn)):
        item = chat_item(request, conn, source_key, number)
        chat = present.work_chat(conn, item)
        ctx = {"chat": chat, "time_now": app.state.now(), "time_zone": present.zone(conn)}
        result = {
            "step": chat["step"], "pending": chat["pending"], "can_send": chat["can_send"],
            "html": templates.get_template("_work_chat_messages.html").render(ctx),
        }
        rows = work._open_escalations(conn, item["id"])
        events = {str(event["id"]): event for event in work._events(conn, item["id"])} if rows else {}
        escalations = present.work_escalations(conn, rows, events, artifact_path)
        result["escalations_html"] = templates.get_template("_work_escalations.html").render(escalations=escalations)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/work/pulls/{source_key}/{number:int}/chat")
    async def send_pull_chat(request: Request, source_key: str, number: int, conn: sqlite3.Connection = Depends(get_conn)):
        item = chat_item(request, conn, source_key, number)
        if item["github_state"] != "OPEN":
            raise StarletteHTTPException(status_code=404)

        def save(form):
            body = form.get("body", "")
            if not isinstance(body, str) or not body.strip() or "\x00" in body:
                raise InputError("Enter a message for the agent.")
            if len(body) > work.CHAT_MAX_LENGTH:
                raise InputError(f"Message must be {work.CHAT_MAX_LENGTH:,} characters or fewer.")
            with db.transaction(conn):
                fresh = chat_item(request, conn, source_key, number)
                if fresh["github_state"] != "OPEN":
                    raise InputError("This pull request is closed.")
                work.add_chat_message(conn, fresh["id"], "OWNER", body.strip(), at=app.state.now())
            return "Message sent."

        return await act(request, f"{work.work_href(item)}#work-chat", save)

    def artifact_path(action_id, name):
        root = config.data_dir.resolve()
        path = root / "actions" / str(action_id) / name
        return path if path.is_file() and path.resolve() == path else None

    @app.get("/work/actions/{action_id:int}/activity.json")
    def action_activity(action_id: int, after: int = 0, conn: sqlite3.Connection = Depends(get_conn)):
        action = conn.execute("SELECT work_item_id, step, result FROM agent_action WHERE id = ?", (action_id,)).fetchone()
        if not action or not work.visible_item(conn, action["work_item_id"]):
            return JSONResponse({"detail": "Action not found."}, status_code=404, headers={"Cache-Control": "no-store"})
        tz = present.zone(conn)
        now_ = app.state.now()
        rows = [dict(row, title=present.exact_local_time(row["at"], tz), relative=present.relative_time(row["at"], now_))
                for row in conn.execute("""
            SELECT id, at, kind, text FROM agent_activity WHERE action_id = ? AND id > ? ORDER BY id
        """, (action_id, after))]
        return JSONResponse(dict(rows=rows, step=action["step"], result=action["result"], running=action["result"] is None),
                            headers={"Cache-Control": "no-store"})

    @app.get("/work/actions/{action_id:int}/diff", response_class=PlainTextResponse)
    @app.get("/work/actions/{action_id:int}/check-log", response_class=PlainTextResponse)
    @app.get("/work/actions/{action_id:int}/log", response_class=PlainTextResponse)
    def work_artifact(request: Request, action_id: int, conn: sqlite3.Connection = Depends(get_conn)):
        row = conn.execute("SELECT work_item_id FROM agent_action WHERE id = ?", (action_id,)).fetchone()
        if not row or not work.visible_item(conn, row["work_item_id"]):
            return PlainTextResponse("Action not found.", status_code=404)
        name = {"diff": "diff.patch", "check-log": "check.log", "log": "action.log"}[
            request.url.path.rsplit("/", 1)[-1]
        ]
        path = artifact_path(action_id, name)
        try:
            if path:
                return PlainTextResponse(path.read_text(encoding="utf-8", errors="replace"),
                                         headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        except OSError:
            pass
        return PlainTextResponse("Action artifact not found.", status_code=404)

    @app.post("/work/items/{item_id:int}/control")
    async def work_control(request: Request, item_id: int, conn: sqlite3.Connection = Depends(get_conn)):
        item = work.visible_item(conn, item_id)
        if not item or item["github_state"] != "OPEN":
            raise StarletteHTTPException(status_code=404)

        def save(form):
            hand.control_work(conn, item, form.get("control"), form.get("event_id", ""), at=app.state.now())
            return "Item control saved."

        return await act(request, work.work_href(item), save)

    @app.post("/work/escalations/{escalation_id:int}/answer")
    async def work_answer(request: Request, escalation_id: int, conn: sqlite3.Connection = Depends(get_conn)):
        row = conn.execute("SELECT work_item_id FROM escalation WHERE id = ?", (escalation_id,)).fetchone()
        item = work.visible_item(conn, row["work_item_id"]) if row else None
        if not item or item["github_state"] != "OPEN":
            raise StarletteHTTPException(status_code=404)

        def save(form):
            hand.answer_escalation(conn, item, escalation_id, form.get("choice"), form.get("text"), form.get("draft"),
                                   at=app.state.now())
            try:
                app.state.spawn(["tick", "--trigger", "hand"])
            except OSError:
                return "Answer saved. The agent will act on its next tick."
            return "Answer saved. The agent check has started."

        return await act(request, f"{work.work_href(item)}#escalation-{escalation_id}", save)

    @app.get("/graph", response_class=HTMLResponse)
    @app.get("/p/{key}/graph", response_class=HTMLResponse)
    def graph_view(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        key = request.path_params.get("key")
        project = project_or_404(conn, key) if key is not None else None
        if project and project["state"] != "ACTIVE":
            raise StarletteHTTPException(status_code=404)
        scope = scoped_project(conn, request) or project
        query = request.query_params
        ctx = present.work_graph(conn, scope["key"] if scope else None, query.get("scope"),
                                 query.get("open"), query.get("gates"), query.get("view"))
        return render(request, "work_graph.html", {**ctx, "scope": scope}, nav="graph", conn=conn, scope_path="/graph")

    def digest_summary(digest, scope):
        rows = [row for row in json.loads(digest["changes"]) if scope is None or row["project_id"] == scope["id"]]
        return {"digest_day": digest["day"], "digest_counts": {label: len(items) for label, items in highlights(rows).items()}}

    def changes_context(conn, day, scope):
        names = {p["id"]: p["name"] for p in conn.execute("SELECT id, name FROM project")}
        if not day:
            days = conn.execute("""
                SELECT d.day, (SELECT count(*) FROM json_each(d.changes) item
                               WHERE :project IS NULL OR json_extract(item.value, '$.project_id') = :project) AS total
                FROM digest d LEFT JOIN snapshot s ON s.id = d.snapshot_id
                WHERE d.snapshot_id IS NULL OR s.published_at IS NOT NULL ORDER BY d.day DESC
            """, {"project": scope["id"] if scope else None}).fetchall()
            snapshot = views.current_snapshot(conn)
            rows = [dict(row) for row in views.changes(conn, snapshot["id"])] if snapshot else []
            return {"days": days, "changes": change_rows(conn, rows, names, scope)}
        digest = views.digest(conn, day)
        if digest is None:
            raise StarletteHTTPException(status_code=404)
        return {"digest": digest, "sections": present.digest_sections(digest["text"], names.values()),
                "changes": change_rows(conn, json.loads(digest["changes"]), names, scope)}

    def change_rows(conn, rows, names, scope):
        repos = present.repos_of(conn)
        return [dict(row, project=names.get(row["project_id"]) or "Dashboard", project_group=row["project_id"] or 0,
                     src=present.src_link(json.loads(row.get("source", "{}")), repos)) for row in rows
                if scope is None or row["project_id"] == scope["id"]]

    @app.get("/changes", response_class=HTMLResponse)
    @app.get("/changes/{day}", response_class=HTMLResponse)
    def changes_view(request: Request, day: str | None = None, conn: sqlite3.Connection = Depends(get_conn)):
        return render(request, "changes.html", changes_context(conn, day, scoped_project(conn, request)), nav="changes", conn=conn)

    @app.get("/story", response_class=HTMLResponse)
    @app.get("/story/{day}", response_class=HTMLResponse)
    def story_view(request: Request, day: str | None = None, slide: int = 0, conn: sqlite3.Connection = Depends(get_conn)):
        digest = views.digest(conn, day)
        if digest is None:
            if not day:
                return redirect(with_query("/changes", p=request.query_params.get("p", "")))
            raise StarletteHTTPException(status_code=404)
        cards = json.loads(digest["cards"])
        decision_ids = [card["gate_id"] for card in cards if card["kind"] == "DECISION"]
        confs = hand.latest_confirmations(conn, decision_ids)
        snap = views.current_snapshot(conn)
        latest = views.health_proposals(conn, snap["id"] if snap else None)
        for card in cards:
            if card["kind"] != "DECISION":
                continue
            gid = card["gate_id"]
            gate = conn.execute("SELECT outcome, closed_at FROM gate WHERE id = ?", (gid,)).fetchone()
            conf = confs.get(gid)
            proposal = latest.get(gid)
            card["live_confirmation"] = present.STATUS[conf["value"]]["word"] if conf else ""
            card["can_confirm"] = bool(digest["snapshot_id"] is not None and gate and not gate["outcome"] and gate["closed_at"] is None and proposal
                                       and proposal["value"] == card["value"] and (not conf or conf["value"] != card["value"]))
        return render(request, "story.html", {"digest": digest, "cards": cards, "slide": max(0, min(slide, len(cards) - 1))},
                      nav="today", conn=conn)

    @app.get("/facts/{fid}", response_class=HTMLResponse)
    def fact_view(request: Request, fid: int, snapshot: int | None = None, conn: sqlite3.Connection = Depends(get_conn)):
        fact = views.fact(conn, fid)
        if fact is None or (snapshot is not None and fact["snapshot_id"] != snapshot):
            raise StarletteHTTPException(status_code=404)
        return render(request, "fact.html", {"fact": fact, "value": json.loads(fact["value"]),
                                              "src": present.src_link(fact, present.repos_of(conn))}, conn=conn)

    @app.get("/sources/{kind}/{row_id}", response_class=HTMLResponse)
    def source_record(request: Request, kind: str, row_id: int, snapshot: int | None = None,
                      conn: sqlite3.Connection = Depends(get_conn)):
        row = views.source_row(conn, kind, row_id)
        if row is None or (snapshot is not None and row["snapshot_id"] != snapshot):
            raise StarletteHTTPException(status_code=404)
        return render(request, "source_record.html", {"row": row, "kind": kind, "label": reports.describe(kind, row),
                      "src": present.src_link(row, present.repos_of(conn))}, conn=conn)

    @app.get("/people", response_class=HTMLResponse)
    def people_view(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        return render(request, "people.html", people.build(conn, app.state.now(), scoped_project(conn, request)), nav="people", conn=conn)

    @app.get("/health", response_class=PlainTextResponse)
    def health(conn: sqlite3.Connection = Depends(get_conn)):
        last = views.last_run(conn)
        snap = views.current_snapshot(conn)
        return (f"ok\nlast run: {last['result'] + ' ' + last['started_at'] if last else 'none'}\n"
                f"snapshot: {snap['created_at'] if snap else 'none'}\n")

    @app.get("/projects/new", response_class=HTMLResponse)
    def new_project_view(request: Request):
        return render(request, "project_new.html", {}, nav="new")

    @app.get("/templates/{filename}")
    def template_download(filename: str):
        media = {"people.md": "text/markdown", "people.csv": "text/csv", "wbs.csv": "text/csv"}
        if filename not in media:
            raise StarletteHTTPException(status_code=404)
        return FileResponse(HERE / "static" / "templates" / filename, filename=filename, media_type=media[filename])

    @app.get("/p/{key}", response_class=HTMLResponse)
    def project_view(request: Request, key: str, tab: str = "overview", conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)
        return project_settings(request, conn, project, tab)

    def project_settings(request, conn, project, tab, *, show_default=False):
        if tab not in ("overview", "gates", "tasks", "sources", "reading", "holidays"):
            tab = "overview"
        ctx = present.build_project(conn, project, app.state.now()) if project else {}
        return render(request, "settings.html", {**ctx, "tab": tab, "settings_tab": "project",
                      "show_default": show_default}, nav="settings", conn=conn)

    @app.get("/p/{key}/gates/{gate}/report.md")
    def gate_report(request: Request, key: str, gate: str, include_proposal: bool = False,
                    conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)
        gates = hand.list_gates(conn, project["id"], include_closed=True)
        row = next((g for g in gates if g["key"] == gate), None)
        if row is None:
            row = next((g for g in gates if str(g["id"]) == gate), None)
        if row is None:
            raise StarletteHTTPException(status_code=404)
        report = reports.gate_markdown(conn, project, row, str(request.base_url), include_proposal)
        return PlainTextResponse(report, media_type="text/markdown; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{project["key"]}-{row["key"]}-gate-report.md"',
            "Cache-Control": "no-store",
        })

    @app.get("/settings")
    def settings_index(request: Request):
        return RedirectResponse("/settings/project" + ("?" + request.url.query if request.url.query else ""), status_code=303)

    @app.get("/settings/{settings_tab}", response_class=HTMLResponse)
    def settings_view(request: Request, settings_tab: str, tab: str = "overview", conn: sqlite3.Connection = Depends(get_conn)):
        if settings_tab not in SETTINGS_TABS:
            raise StarletteHTTPException(status_code=404)
        if settings_tab == "project":
            scope = scoped_project(conn, request)
            active = hand.list_projects(conn, ("ACTIVE",)) if scope is None else []
            return project_settings(request, conn, scope or next(iter(active), None), tab, show_default=scope is None)
        ctx = {"settings_tab": settings_tab}
        if settings_tab == "general":
            ctx.update(general_context(conn))
        elif settings_tab == "schedules":
            ctx.update(schedules_context(conn, request))
        elif settings_tab == "agent":
            scope = scoped_project(conn, request)
            ctx.update(present.agent_settings(conn, config, scope["key"] if scope else None))
        return render(request, "settings.html", ctx, nav="settings", conn=conn)

    @app.post("/settings/agent/sources/{source_id:int}")
    async def agent_source_save(request: Request, source_id: int, conn: sqlite3.Connection = Depends(get_conn)):
        def save(form):
            hand.save_source_agent(conn, source_id, form)
            return "Agent source settings saved."

        return await act(request, "/settings/agent", save)

    @app.post("/settings/agent/model")
    async def agent_model_save(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def save(form):
            hand.save_agent_model(conn, form)
            return "Agent model saved."

        return await act(request, "/settings/agent", save)

    @app.post("/settings/agent/limits")
    async def agent_limits_save(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def save(form):
            hand.save_agent_limits(conn, form)
            return "Agent limits saved."

        return await act(request, "/settings/agent", save)

    @app.post("/work/agent/pause")
    async def agent_pause(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def save(form):
            hand.pause_agent(conn, form.get("paused"))
            return "Agent paused." if form["paused"] == "1" else "Agent resumed."

        return await act(request, "/", save)

    def general_context(conn):
        return {
            "time_zone": hand.get_setting(conn, "time_zone", ""),
            "host_zone": datetime.now().astimezone().tzname(),
            "holidays": hand.list_holidays(conn),
            "people": hand.people_with_projects(conn),
            "possible_duplicates": hand.suggest_duplicates(conn),
            "archived": hand.list_projects(conn, ("ARCHIVED",)),
            "today": present.full_date(present.today(conn, app.state.now())),
            "run_time": hand.get_setting(conn, "run_time", "07:00"),
            "review_wait_days": hand.get_setting(conn, "review_wait_days", "2"),
            "stale_input_days": hand.get_setting(conn, "stale_input_days", "3"),
            "owner_person_id": hand.get_setting(conn, "owner_person_id", ""),
            "evidence_risk_days": hand.get_setting(conn, "evidence_risk_days", "5"),
            "blocker_risk_days": hand.get_setting(conn, "blocker_risk_days", "3"),
            "model_timeout_s": hand.get_setting(conn, "model_timeout_s", "600"),
            "model_budget_usd": hand.get_setting(conn, "model_budget_usd", "2.00"),
            "baseline_model_budget_usd": hand.get_setting(conn, "baseline_model_budget_usd", "3.00"),
            "snapshot_days": hand.get_setting(conn, "snapshot_days", str(retention.SNAPSHOT_DAYS)),
            "work_days": hand.get_setting(conn, "work_days", str(retention.WORK_DAYS)),
            "unmatched": views.unmatched_names(conn, (views.current_snapshot(conn) or {"id": None})["id"]),
            "aliases": conn.execute("SELECT a.*, p.display_name FROM person_alias a JOIN person p ON p.id = a.person_id ORDER BY p.display_name, a.kind").fetchall(),
        }

    # ------------------------------------------------------------ projects

    @app.post("/projects")
    async def create_project(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            locations = [line.strip() for line in str(f.get("sources", "")).splitlines() if line.strip()]
            if not locations:
                hand.create_project(conn, f.get("key"), f.get("name"), f.get("description"), f.get("scope_note"))
                key = str(f.get("key", "")).strip().upper()
                return "Project added. Now add its first gate.", f"/p/{key}?tab=gates"
            # With sources: the onboarding agent proposes the setup (Design §3-4).
            from ..data.db import transaction

            with transaction(conn):
                first = hand.suggest_source_key(hand._source_location(locations[0])[0])
                name = str(f.get("name") or "").strip() or first
                key = str(f.get("key") or "").strip().upper() or hand.unique_project_key(conn, first)
                pid = hand.create_project(conn, key, name, f.get("description"), f.get("scope_note"))
                hand.set_project_team(conn, pid, str(f.get("team", "")))
                for loc in locations:
                    hand.add_source(conn, pid, loc)
            app.state.spawn(["onboard", "--project", key])
            return "Project added. The onboarding agent is reading its sources.", f"/p/{key}/onboarding?after=0"

        return await act(request, "/projects/new", do, team=True)

    @app.post("/p/{key}/edit")
    async def edit_project(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.update_project(conn, project["id"], f.get("name"), f.get("description"), f.get("scope_note"))
            return "Project saved."

        return await act(request, f"/p/{key}", do)

    @app.post("/p/{key}/state")
    async def project_state(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            state = f.get("state")
            hand.set_project_state(conn, project["id"], state)
            return {"ACTIVE": "Project is active.", "PAUSED": "Project paused.", "ARCHIVED": "Project archived."}[
                str(state)
            ]

        return await act(request, f"/p/{key}", do)

    @app.post("/p/{key}/colour")
    async def project_colour(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.set_project_colour(conn, project["id"], f.get("colour"))
            return "Colour saved."

        return await act(request, f"/p/{key}", do)

    @app.post("/p/{key}/delete")
    async def project_delete(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            with exclusive_run_inputs(config.data_dir, "project removal"), db.transaction(conn):
                sources = hand.list_sources(conn, project["id"])
                days = hand.delete_project(conn, project["id"], f.get("confirm_key"))
                try:
                    ids = [source["id"] for source in sources]
                    retention.remove_mirrors(config.data_dir / "mirrors", ids)
                    retention.remove_github_cache(config.data_dir / "github-cache", ids)
                    retention.remove_digest_files(config.data_dir / "digests", days)
                except OSError as exc:
                    raise InputError(f"Could not clean up generated files: {exc}") from None
            return f"Project {key} deleted.", "/"

        return await act(request, f"/p/{key}", do)

    # ------------------------------------------------------------ gates

    @app.post("/p/{key}/gates")
    async def gate_create(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            gid = hand.create_gate(conn, project["id"], f.get("key"), f.get("name"), f.get("date"), f.get("description"))
            return "Gate added. Add the evidence that must be shown to pass it.", f"/p/{key}?tab=gates#g-{gid}"

        return await act(request, f"/p/{key}?tab=gates", do)

    @app.post("/p/{key}/gates/{gid}")
    async def gate_edit(request: Request, key: str, gid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.get_gate(conn, project["id"], gid)
            hand.update_gate(conn, gid, f.get("name"), f.get("date"), f.get("description"))
            return "Gate saved."

        return await act(request, f"/p/{key}?tab=gates#g-{gid}", do)

    @app.post("/p/{key}/gates/{gid}/close")
    async def gate_close(request: Request, key: str, gid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.get_gate(conn, project["id"], gid)
            hand.close_gate(conn, gid)
            return "Gate closed. It is kept in the record and its key is not reused."

        return await act(request, f"/p/{key}?tab=gates", do)

    @app.post("/p/{key}/gates/{gid}/outcome")
    async def gate_outcome(request: Request, key: str, gid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.get_gate(conn, project["id"], gid)
            hand.record_outcome(
                conn, gid, f.get("outcome", ""), f.get("outcome_note"), f.get("open_scope"),
                f.get("open_owner"), f.get("close_date"),
            )
            return "Outcome recorded." if f.get("outcome") else "Outcome cleared."

        return await act(request, f"/p/{key}?tab=gates#g-{gid}", do)

    @app.post("/p/{key}/gates/{gid}/health")
    async def gate_health(request: Request, key: str, gid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            selection.save_health(conn, project["id"], gid, f)
            return "Health saved as your confirmed value."

        return await act(request, f"/p/{key}?tab=gates#g-{gid}", do)

    @app.post("/health/confirm-selected")
    async def confirm_selected(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        return await act(request, "/today", lambda f: selection.confirm(conn, f))

    @app.post("/p/{key}/gates/{gid}/items/mark-selected")
    async def mark_selected(request: Request, key: str, gid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)
        return await act(request, f"/p/{key}?tab=gates", lambda f: selection.mark_met(conn, project["id"], gid, f))

    # ------------------------------------------------------------ evidence items

    @app.post("/p/{key}/gates/{gid}/items")
    async def item_create(request: Request, key: str, gid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.get_gate(conn, project["id"], gid)
            hand.create_item(conn, gid, f.get("text"))
            return "Evidence item added."

        return await act(request, f"/p/{key}?tab=gates#g-{gid}", do)

    def item_action(path: str, fn: Callable[[sqlite3.Connection, int, dict], str]):
        async def handler(request: Request, key: str, iid: int, conn: sqlite3.Connection = Depends(get_conn)):
            project = project_or_404(conn, key)

            def do(f):
                item = hand.get_item(conn, project["id"], iid)
                return fn(conn, item["id"], f), f"/p/{key}?tab=gates#g-{item['gate_id']}"

            return await act(request, f"/p/{key}?tab=gates", do)

        app.post(f"/p/{{key}}/items/{{iid}}/{path}")(handler)

    def _item_text(conn, iid, f):
        hand.update_item_text(conn, iid, f.get("text"))
        return "Evidence item saved."

    def _item_state(conn, iid, f):
        state = f.get("state", "")
        hand.set_item_state(conn, iid, state, f.get("note"), f.get("evidence_url"))
        return {"MET": "Marked met.", "WAIVED": "Item waived.", "": "Item reopened."}.get(str(state), "Saved.")

    def _item_remove(conn, iid, f):
        how = hand.remove_item(conn, iid)
        return "Met item closed and kept in the record." if how == "closed" else "Evidence item removed."

    def _item_move(conn, iid, f):
        hand.move_item(conn, iid, f.get("direction"))
        return "Order saved."

    item_action("edit", _item_text)
    item_action("state", _item_state)
    item_action("remove", _item_remove)
    item_action("move", _item_move)

    # ------------------------------------------------------------ tasks

    task_fields = ("title", "owner", "gate_key", "start", "finish", "status", "depends_on", "note")

    @app.post("/p/{key}/tasks")
    async def task_create(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.create_task(conn, project["id"], f.get("key"), **{k: f.get(k) for k in task_fields})
            return "Task added."

        return await act(request, f"/p/{key}?tab=tasks", do)

    @app.post("/p/{key}/tasks/{tid}")
    async def task_edit(request: Request, key: str, tid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.get_task(conn, project["id"], tid)
            hand.update_task(conn, project["id"], tid, **{k: f.get(k) for k in task_fields})
            return "Task saved."

        return await act(request, f"/p/{key}?tab=tasks", do)

    @app.post("/p/{key}/tasks/{tid}/remove")
    async def task_remove(request: Request, key: str, tid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.get_task(conn, project["id"], tid)
            hand.delete_task(conn, project["id"], tid)
            return "Task removed."

        return await act(request, f"/p/{key}?tab=tasks", do)

    # ------------------------------------------------------------ holidays and settings

    @app.post("/p/{key}/holidays")
    async def project_holiday_add(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.add_holiday(conn, f.get("date"), f.get("label"), project["id"])
            return "Holiday added."

        return await act(request, f"/p/{key}?tab=holidays", do)

    @app.post("/p/{key}/holidays/{hid}/remove")
    async def project_holiday_remove(request: Request, key: str, hid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.remove_holiday(conn, hid, project["id"])
            return "Holiday removed."

        return await act(request, f"/p/{key}?tab=holidays", do)

    @app.post("/settings/time-zone")
    async def set_time_zone(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            name = str(f.get("time_zone", "")).strip()
            if name:
                try:
                    ZoneInfo(name)
                except (ZoneInfoNotFoundError, ValueError):
                    raise InputError(f"{name} is not a time zone name. Use a name like Asia/Jakarta.") from None
            hand.set_setting(conn, "time_zone", name)
            return "Time zone saved." if name else "Time zone cleared: the host's time zone is used."

        return await act(request, "/settings/general", do)

    @app.post("/settings/holidays")
    async def holiday_add(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            hand.add_holiday(conn, f.get("date"), f.get("label"))
            return "Holiday added for all projects."

        return await act(request, "/settings/general", do)

    @app.post("/settings/holidays/{hid}/remove")
    async def holiday_remove(request: Request, hid: int, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            hand.remove_holiday(conn, hid)
            return "Holiday removed."

        return await act(request, "/settings/general", do)

    @app.post("/settings/people")
    async def person_add(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            with db.transaction(conn):
                person_id = hand.add_person(conn, f.get("name"))
                hand.set_github_login(conn, person_id, str(f.get("github_login", "")))
            return "Person added."

        return await act(request, "/settings/general", do)

    @app.get("/settings/people/merge", response_class=HTMLResponse)
    def person_merge_review(request: Request, keep: str = "", remove: str = "",
                            conn: sqlite3.Connection = Depends(get_conn)):
        ctx = {}
        try:
            keep_id, remove_id = selection.identifier(keep), selection.identifier(remove)
            ctx = people.merge_review(conn, keep_id, remove_id)
        except InputError as exc:
            ctx["merge_error"] = str(exc)
        return render(request, "people_merge.html", ctx, nav="settings", conn=conn)

    @app.post("/settings/people/merge")
    async def person_merge(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            keep, remove = selection.identifier(f.get("keep")), selection.identifier(f.get("remove"))
            with db.transaction(conn):
                names = dict(conn.execute("SELECT id, display_name FROM person WHERE id IN (?, ?)", (keep, remove)))
                counts = hand.merge_people(conn, keep, remove)
            total = sum(counts["references"].values())
            return f"Merged {names[remove]} into {names[keep]} · {total} references updated.", "/settings/general#people"

        return await act(request, "/settings/general#people", do)

    @app.post("/settings/people/not-duplicate")
    async def person_not_duplicate(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            ids = [selection.identifier(pid) for pid in str(f.get("people", "")).split(",")]
            hand.dismiss_duplicates(conn, ids)
            return "Duplicate suggestion dismissed."

        return await act(request, "/settings/general#people", do)

    @app.post("/settings/people/{pid}")
    async def person_save(request: Request, pid: int, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            with db.transaction(conn):
                hand.rename_person(conn, pid, f.get("name"))
                if "github_login" in f:
                    hand.set_github_login(conn, pid, str(f["github_login"]))
            return "Person saved."

        return await act(request, "/settings/general", do)

    # ------------------------------------------------------------ Phase 2: run, views of the snapshot

    def pick_project(conn: sqlite3.Connection, key: str | None) -> sqlite3.Row | None:
        if key:
            return hand.get_project(conn, key)
        projects = hand.list_projects(conn)
        return projects[0] if projects else None

    def start_run(conn, arguments, *, back="/settings/schedules"):
        if views.running(conn):
            raise InputError("A run or onboarding is in progress. Wait for it to end.")
        app.state.spawn(arguments)
        return "Run started.", back

    @app.post("/run")
    async def run_now(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        return await act(request, "/settings/schedules", lambda _: start_run(conn, ["tick", "--trigger", "hand"]))

    @app.post("/refresh")
    async def refresh_now(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(form):
            args = ["refresh"]
            if request.query_params.get("p"):
                project = scoped_project(conn, request)
                if not project:
                    raise InputError("Choose an active project and try again.")
                args += ["--project", project["key"]]
            return start_run(conn, args, back=safe_back(form.get("back"), "/today"))

        return await act(request, "/today", do)

    @app.post("/feeds/{name}/run")
    async def feed_now(request: Request, name: str, conn: sqlite3.Connection = Depends(get_conn)):
        if name not in schedule.FEEDS:
            raise StarletteHTTPException(status_code=404)
        project = scoped_project(conn, request)
        args = ["feed", name, "--trigger", "hand"]
        if project:
            args += ["--project", project["key"]]
        return await act(request, "/settings/schedules", lambda _: start_run(conn, args))

    @app.post("/p/{key}/baseline")
    async def baseline_now(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project_or_404(conn, key)
        return await act(request, "/settings/schedules", lambda _: start_run(conn, ["baseline", "--project", key]))

    def schedule_project(conn, request):
        return scoped_project(conn, request) or next(iter(hand.list_projects(conn, ("ACTIVE",))), None)

    @app.post("/settings/schedules/baseline")
    async def rebuild_baseline(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(form):
            project = schedule_project(conn, request)
            if not project or project["key"] != form.get("project"):
                raise InputError("Choose an active project and try again.")
            return start_run(conn, ["baseline", "--project", project["key"]])

        return await act(request, "/settings/schedules", do)

    @app.post("/settings/schedules")
    async def save_schedules(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(form):
            if form.get("schedule_toggle") == "1":
                enabled = form.get("schedule_enabled") == "1"
                hand.set_setting(conn, "schedule_enabled", "1" if enabled else "0")
                return "Scheduled reads are on." if enabled else "Scheduled reads are off."
            hours = str(form.get("work_hours", "")).strip()
            if not re.fullmatch(fr"{CLOCK_TIME}-{CLOCK_TIME}", hours):
                raise InputError("Working hours must be HH:MM-HH:MM, for example 08:00-20:00.")
            start, end = hours.split("-")
            if start >= end:
                raise InputError("The start of working hours must be before the end.")
            values = {"work_hours": hours}
            for name, defaults in schedule.DEFAULTS.items():
                field = next(iter(defaults))
                key = f"feed.{name}.{field}"
                value = str(form.get(key, "")).strip()
                label = present.FEED_INFO[name][0]
                if field == "every_minutes":
                    if not re.fullmatch(r"[0-9]{1,4}", value) or not 5 <= int(value) <= 1440:
                        raise InputError(f"{label}: enter 5 to 1440 minutes.")
                elif not re.fullmatch(CLOCK_TIME, value):
                    raise InputError(f"{label}: enter a time from 00:00 to 23:59.")
                values[key] = value
                enabled = f"feed.{name}.enabled"
                values[enabled] = "1" if form.get(enabled) == "1" else "0"
            budget_key = "prose_daily_budget_usd"
            budget = str(form.get(budget_key, hand.get_setting(conn, budget_key, schedule.PROSE_DAILY_BUDGET))).strip()
            if not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,2})?", budget) or not 0.01 <= float(budget) <= 100:
                raise InputError("Enter a daily prose budget from $0.01 to $100.00.")
            values[budget_key] = budget
            with db.transaction(conn):
                if hand.get_setting(conn, "schedule_enabled") != "1":
                    raise InputError("Turn on scheduled reads to edit feed schedules.")
                for key, value in values.items():
                    hand.set_setting(conn, key, value)
            return "Schedules saved."

        return await act(request, "/settings/schedules", do)

    def run_rows(conn, items, *, detail=False):
        tz = present.zone(conn)
        now_ = app.state.now()
        ids = [r["id"] for r in items]
        srcs, probs = views.run_sources(conn, ids), views.run_problems(conn, ids)
        rows = []
        for r in items:
            rows.append({"row": r, "when": present.when_text(r["started_at"], tz, now_), "took": present.run_duration(r), "sources": srcs[r["id"]],
                         "problem_count": len(probs[r["id"]]), "counts": views.run_counts(conn, r["id"]), "look": present.RUN_RESULT[r["result"]],
                         "problem_groups": present.group_problems(probs[r["id"]]) if detail else [],
                         "model_reads": views.model_reads(conn, r["id"]), "snapshot": views.kept_snapshot(conn, r["id"])})
        return rows

    def schedules_context(conn, request):
        project = schedule_project(conn, request)
        baseline = views.project_baseline(conn, project) if project else None
        tz, now_ = present.zone(conn), app.state.now()
        feeds = views.feed_status(conn)
        last_ids = [run["id"] for feed in feeds.values() if (run := feed["last_run"])]
        budget = hand.get_setting(conn, "prose_daily_budget_usd", schedule.PROSE_DAILY_BUDGET)
        bounds = views.local_day_bounds(now_.astimezone(tz).date(), tz)
        return {"baseline_project": project, "baseline": baseline,
                "baseline_when": present.when_text(baseline["started_at"], tz, now_) if baseline else "",
                "baseline_took": present.run_duration(baseline) if baseline else "",
                "feeds": feeds, "feed_info": present.FEED_INFO,
                "feed_times": {name: present.when_text(feed["last_run"]["started_at"], tz, now_)
                               for name, feed in feeds.items() if feed["last_run"]},
                "feed_problem_counts": {run_id: len(problems) for run_id, problems in views.run_problems(conn, last_ids).items()},
                "prose_daily_budget_usd": budget,
                "prose_limit_reached": views.prose_limit_reached(conn, *bounds, budget),
                "work_hours": hand.get_setting(conn, "work_hours", schedule.WORK_HOURS),
                "rows": run_rows(conn, views.feed_history(conn))}

    @app.get("/runs")
    def runs_index(request: Request):
        return RedirectResponse("/settings/schedules" + ("?" + request.url.query if request.url.query else ""), status_code=303)

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def runs_view(request: Request, run_id: int, conn: sqlite3.Connection = Depends(get_conn)):
        selected = views.run_record(conn, run_id)
        if selected is None:
            raise StarletteHTTPException(status_code=404)
        rows = run_rows(conn, [selected], detail=True)
        history = None
        if rows[0]["snapshot"]:
            snapshot = rows[0]["snapshot"]
            repos = present.repos_of(conn)
            blockers = [{"project": p["name"], "detail": b["detail"], "src": present.citation(b, repos, "blocker")}
                        for p in hand.list_projects(conn, hand.PROJECT_STATES)
                        for b in views.snapshot_rows(conn, "blocker", snapshot["id"], p["id"])]
            history = {"id": snapshot["id"], "blockers": blockers}
        return render(request, "runs.html", {"rows": rows, "selected": selected, "history": history}, nav="runs", conn=conn)

    @app.get("/units", response_class=HTMLResponse)
    def units_view(request: Request, project: str | None = None, conn: sqlite3.Connection = Depends(get_conn)):
        candidates = [p for p in hand.list_projects(conn) if views.facts(conn, (views.current_snapshot(conn) or {"id": None})["id"], p["id"], "unit.exists")]
        chosen = scoped_project(conn, request) or (hand.get_project(conn, project) if project else (candidates[0] if candidates else None))
        ctx = present.build_units(conn, chosen) if chosen else {"project": None, "rows": []}
        return render(request, "units.html", {**ctx, "candidates": candidates}, nav="units", conn=conn)

    @app.get("/timeline", response_class=HTMLResponse)
    def timeline_view(request: Request, project: str | None = None, gate: str = "", owner: str = "", status: str = "",
                      late: str = "", view: str = "chart", conn: sqlite3.Connection = Depends(get_conn)):
        chosen = scoped_project(conn, request) or pick_project(conn, project)
        if chosen is None:
            return render(request, "timeline.html", {"project": None, "projects": []}, nav="timeline", conn=conn)
        day = present.today(conn, app.state.now())
        tasks = present.project_tasks(conn, chosen, day)
        owners = sorted({t["owner"] for t in tasks if t["owner"]})
        shown = [t for t in tasks if (not gate or t["gate"] == gate) and (not owner or t["owner"] == owner)
                 and (not status or t["status"] == status) and (not late or t["late"])]
        gates = sorted({t["gate"] for t in tasks if t["gate"]})
        ctx = {"project": chosen, "projects": hand.list_projects(conn), "tasks": shown, "all_count": len(tasks), "gates": gates,
               "owners": owners, "f": {"gate": gate, "owner": owner, "status": status, "late": late, "view": view},
               "svg": present.timeline_svg(shown, day), "repos": present.repos_of(conn),
               "src_link": present.src_link}
        return render(request, "timeline.html", ctx, nav="timeline", conn=conn)

    # ------------------------------------------------------------ sources and reading settings

    @app.post("/p/{key}/sources")
    async def source_add(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.add_source(conn, project["id"], f.get("location"), key=f.get("key"), role=f.get("role") or "DOCS", branches=f.get("branches"))
            return "Source added. Use \"Look for new setup\" to let the agent read it."

        return await act(request, f"/p/{key}?tab=sources", do)

    @app.post("/p/{key}/sources/{sid}")
    async def source_edit(request: Request, key: str, sid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.get_source(conn, project["id"], sid)
            hand.update_source(conn, project["id"], sid, role=f.get("role"), branches=f.get("branches"), enabled=f.get("enabled", "0"))
            return "Source saved."

        return await act(request, f"/p/{key}?tab=sources", do)

    @app.post("/p/{key}/sources/{sid}/remove")
    async def source_remove(request: Request, key: str, sid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            with exclusive_run_inputs(config.data_dir, "source removal"), db.transaction(conn):
                hand.get_source(conn, project["id"], sid)
                hand.remove_source(conn, project["id"], sid)
                try:
                    retention.remove_mirrors(config.data_dir / "mirrors", [sid])
                    retention.remove_github_cache(config.data_dir / "github-cache", [sid])
                except OSError as exc:
                    raise InputError(f"Could not remove the local mirror: {exc}") from None
            return "Source and local mirror removed."

        return await act(request, f"/p/{key}?tab=sources", do)

    @app.post("/p/{key}/reading")
    async def reading_save(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.set_reading(conn, project["id"], wbs_source=f.get("wbs_source"), wbs_path=f.get("wbs_path"), wbs_mapping=f.get("wbs_mapping"),
                             dashboard_source=f.get("dashboard_source"), dashboard_path=f.get("dashboard_path"),
                             branch_pattern=f.get("branch_pattern"), task_key_pattern=f.get("task_key_pattern"),
                             prose_reading=f.get("prose_reading", "0"))
            return "Reading settings saved. They apply from the next run."

        return await act(request, f"/p/{key}?tab=reading", do)

    # ------------------------------------------------------------ evidence links and names

    @app.post("/p/{key}/items/{iid}/links")
    async def link_add(request: Request, key: str, iid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            item = hand.get_item(conn, project["id"], iid)
            hand.add_link(conn, item["id"], f.get("kind"), f.get("value"))
            return "Link added. The next run follows it.", f"/p/{key}?tab=gates#g-{item['gate_id']}"

        return await act(request, f"/p/{key}?tab=gates", do)

    @app.post("/p/{key}/links/{lid}/remove")
    async def link_remove(request: Request, key: str, lid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            hand.remove_link(conn, project["id"], lid)
            return "Link removed."

        return await act(request, f"/p/{key}?tab=gates", do)

    @app.post("/settings/names")
    async def name_attach(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            hand.attach_name(conn, f.get("value"), f.get("kind"), f.get("person"))
            return "Name attached."

        return await act(request, "/settings/general", do)

    @app.post("/settings/names/attach-selected")
    async def attach_selected(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        return await act(request, "/settings/general", lambda f: selection.attach(conn, f))

    @app.post("/settings/retention")
    async def retention_settings(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            values = {name: str(f.get(name, "")).strip() for name in ("snapshot_days", "work_days")}
            if not all(value.isascii() and value.isdigit() and len(value) <= 4 and 1 <= int(value) <= 3650 for value in values.values()):
                raise InputError("Enter between 1 and 3650 days for both settings.")
            with db.transaction(conn):
                for name, value in values.items():
                    hand.set_setting(conn, name, value)
            return "Retention settings saved for the next run."

        return await act(request, "/settings/general", do)

    @app.post("/settings/run")
    async def run_settings(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        def do(f):
            import re as _re

            run_time = str(f.get("run_time", "07:00")).strip()
            if not _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", run_time):
                raise InputError("Run time must be like 07:00.")
            values = {name: str(f.get(name, hand.get_setting(conn, name, default))).strip() for name, default in (
                ("review_wait_days", "2"), ("stale_input_days", "3"), ("evidence_risk_days", "5"), ("blocker_risk_days", "3"))}
            if not all(value.isascii() and value.isdigit() and len(value) <= 2 and 0 < int(value) < 60 for value in values.values()):
                raise InputError("The thresholds are whole numbers of working days, 1 to 59.")
            owner = str(f.get("owner_person_id", hand.get_setting(conn, "owner_person_id", "")))
            if owner and owner not in {str(person["id"]) for person in hand.list_people(conn)}:
                raise InputError("Choose a person from the dashboard.")
            timeout = str(f.get("model_timeout_s", hand.get_setting(conn, "model_timeout_s", "600"))).strip()
            if not _re.fullmatch(r"[0-9]{1,4}", timeout) or not 1 <= int(timeout) <= 1800:
                raise InputError("Enter a model time limit from 1 to 1800 seconds.")
            budgets = {name: str(f.get(name, hand.get_setting(conn, name, default))).strip() for name, default in (
                ("model_budget_usd", "2.00"), ("baseline_model_budget_usd", "3.00"))}
            if not all(_re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,2})?", value) and 0.01 <= float(value) <= 100 for value in budgets.values()):
                raise InputError("Enter Claude budgets from $0.01 to $100.00.")
            with db.transaction(conn):
                for name, value in {**values, **budgets, "model_timeout_s": timeout, "run_time": run_time, "owner_person_id": owner}.items():
                    hand.set_setting(conn, name, value)
            return "Run settings saved. The timer itself is set where PM Dash is installed."

        return await act(request, "/settings/general", do)

    # ------------------------------------------------------------ Phase 2b: onboarding (Design §3-4, V-9)

    @app.post("/p/{key}/onboard")
    async def onboard_start(request: Request, key: str, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            if f.get("action") == "save-team":
                hand.set_project_team(conn, project["id"], str(f["team"]))
                return "Project team saved."
            if not [s for s in hand.list_sources(conn, project["id"]) if s["enabled"]]:
                raise InputError("Add a source first: a GitHub URL or a git repository on this machine.")
            if views.running(conn):
                raise InputError("A run or onboarding is in progress. Wait for it to end.")
            hand.set_project_team(conn, project["id"], str(f.get("team", "")))
            latest = views.onboarding(conn, project["id"])
            app.state.spawn(["onboard", "--project", key])
            return "The onboarding agent is reading the sources.", f"/p/{key}/onboarding?after={latest['id'] if latest else 0}"

        return await act(request, f"/p/{key}?tab=sources", do, team=True)

    @app.get("/p/{key}/onboarding", response_class=HTMLResponse)
    @app.get("/p/{key}/onboarding/{oid}", response_class=HTMLResponse)
    def onboarding_view(request: Request, key: str, oid: int | None = None, after: int | None = None,
                        conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)
        team = hand.project_team_details(conn, project["id"])
        ob = views.onboarding(conn, project["id"], oid)
        if after is not None and oid is None and (ob is None or ob["id"] <= after):
            # The new onboarding process has not written its row yet (Part 1 §2-1).
            return render(request, "onboarding.html", {"project": project, "team": team, "onboarding": None, "starting": after,
                                                       "tile": present.COLOUR_TILE[project["colour"]]}, nav="project", conn=conn)
        if ob is None:
            return render(request, "onboarding.html", {"project": project, "team": team, "onboarding": None, "tile": present.COLOUR_TILE[project["colour"]]},
                          nav="project", conn=conn)
        return render(request, "onboarding.html", {"team": team, **present.build_review(conn, project, ob, app.state.now())}, nav="project", conn=conn)

    @app.post("/p/{key}/proposals/{pid}")
    async def proposal_decide(request: Request, key: str, pid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            edits = {k[5:]: v for k, v in f.items() if k.startswith("edit_")}
            return hand.decide_proposal(conn, project["id"], pid, f.get("action"), edits)

        return await act(request, f"/p/{key}/onboarding", do)

    @app.post("/p/{key}/onboarding/{oid}/decide-selected")
    async def decide_selected(request: Request, key: str, oid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)
        return await act(request, f"/p/{key}/onboarding/{oid}", lambda f: selection.decide(conn, project["id"], oid, f))

    @app.post("/p/{key}/onboarding/{oid}/accept-kind")
    async def proposal_accept_kind(request: Request, key: str, oid: int, conn: sqlite3.Connection = Depends(get_conn)):
        project = project_or_404(conn, key)

        def do(f):
            kind = str(f.get("kind", ""))
            if kind in ("GATE", "EVIDENCE", "PROJECT"):
                raise InputError("Select the individual proposals in the review, then choose Accept selected.")
            from ..data.db import transaction

            n = 0
            with transaction(conn):
                for p in views.proposals_with_decisions(conn, oid):
                    if p["kind"] == kind and p["open"] and p["read_by"] == "PROGRAM" and p["project_id"] == project["id"]:
                        hand.decide_proposal(conn, project["id"], p["id"], "accept")
                        n += 1
            return f"Accepted {n} {present.KIND_WORD.get(kind, kind).lower()}."

        return await act(request, f"/p/{key}/onboarding/{oid}", do)

    return app
