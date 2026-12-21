"""Локальная консоль. Запуск из корня проекта через uvicorn с --factory."""
from contextlib import asynccontextmanager
from pathlib import Path
import sqlite3

from fastapi import BackgroundTasks, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import storage
from .intake import MAX_TOTAL, ingest
from .workflow import run_analysis, start_analysis

STATIC = Path(__file__).with_name("static")
DEFAULT_DB = Path(__file__).resolve().parents[3] / "runtime/data/studies.sqlite3"
BASE = "/api/studies"
STUDY = BASE + "/{sid}"
PAGE = Query(default=1, ge=1, le=1_000_000)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    version: int = Field(ge=1, le=2**31 - 1)
    status: str | None = Field(default=None, min_length=1, max_length=32)
    text: str | None = Field(default=None, min_length=1, max_length=4000)
    note_id: str | None = Field(default=None, pattern=r"^[0-9]{1,10}$")

    @model_validator(mode="after")
    def check_operation(self):
        if bool(self.text) == bool(self.status) or (self.note_id and not self.text):
            raise ValueError("Требуется одно изменение.")
        return self


def error(code, message):
    return JSONResponse({"detail": message}, status_code=code)


def create_app(path: Path = DEFAULT_DB):
    @asynccontextmanager
    async def lifespan(app):
        storage.initialize(path)
        yield

    app = FastAPI(title="Филин · Исследования", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin")
            if request.headers.get("X-Filin") != "1" or (origin and origin != str(request.base_url).rstrip("/")):
                return error(403, "Изменения доступны только из локального интерфейса.")
            size = request.headers.get("content-length", "")
            if not size.isdecimal() or len(size) > 10 or "transfer-encoding" in request.headers:
                return error(411, "Требуется размер запроса.")
            limit = MAX_TOTAL + 128 * 1024 if request.url.path == BASE else 32 * 1024
            if request.url.path.endswith("/analyze") and int(size):
                return error(422, "Анализ использует только журналы исследования. Модели не принимаются.")
            if int(size) > limit:
                return error(413, "Превышен допустимый размер данных.")
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.exception_handler(storage.InvalidData)
    @app.exception_handler(storage.Missing)
    @app.exception_handler(storage.Conflict)
    async def data_error(request, exc):
        code = {storage.InvalidData: 422, storage.Missing: 404, storage.Conflict: 409}[type(exc)]
        return error(code, str(exc))

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, exc):
        return error(422, "Проверьте параметры запроса, версию дела и текст изменения.")

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        if request.url.path == BASE and exc.status_code == 400:
            return error(400, "Проверьте форму импорта. Допустимо до 12 файлов и двух полей.")
        return error(exc.status_code, "Ресурс или операция недоступны.")

    @app.exception_handler(sqlite3.Error)
    async def storage_error(request, exc):
        return error(503, "Локальная база недоступна. Изменения не подтверждены.")

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get(BASE)
    def studies():
        with storage.connection(path) as db:
            keys = ("id", "name", "created_at", "status", "source_count", "event_count",
                    "window_count", "case_count", "positive_count", "signal_count", "stage", "duration_ms")
            result = []
            for row in db.execute("SELECT * FROM studies ORDER BY created_at DESC"):
                study = storage.study(row)
                result.append({k: study[k] for k in keys})
            return result

    @app.post(BASE)
    async def upload(request: Request):
        if request.headers.get("content-type", "").split(";")[0] != "multipart/form-data":
            return error(415, "Выберите локальные файлы журналов.")
        async with request.form(max_files=12, max_fields=2, max_part_size=1024) as form:
            files, name, shared = form.getlist("files"), form.get("name"), form.get("shared", "false")
            if (not isinstance(name, str) or shared not in ("true", "false")
                    or set(form) - {"files", "name", "shared"}
                    or not all(isinstance(file, UploadFile) for file in files)):
                return error(422, "Проверьте название исследования и список файлов.")
            return await run_in_threadpool(ingest, path, name, shared == "true", files)

    @app.get(STUDY)
    def detail(sid: str):
        with storage.connection(path) as db:
            return storage.get_study(db, sid)

    @app.post(STUDY + "/analyze", status_code=202)
    def analyze(sid: str, background_tasks: BackgroundTasks):
        current = start_analysis(path, sid)
        background_tasks.add_task(run_analysis, path, sid)
        return current

    @app.get(STUDY + "/events")
    def events(sid: str, page: int = PAGE, kind: str = "", q: str = Query("", max_length=150)):
        with storage.connection(path) as db:
            sources = {s["id"]: s for s in storage.get_study(db, sid)["sources"]}
            clauses, values = ["study_id=?"], [sid]
            if kind:
                clauses.append("kind=?")
                values.append(kind)
            if q.strip():
                clauses.append("instr(lower(brief), lower(?)) > 0")
                values.append(q.strip())
            return storage.page_rows(db, "events", clauses, values, "ts,id", page, "*",
                                     lambda r: storage.brief(r, sources))

    @app.get(STUDY + "/events/{eid}")
    def event(sid: str, eid: str):
        with storage.connection(path) as db:
            result = storage.get_event(db, storage.get_study(db, sid), eid)
            return result | dict(source_record_id=result["id"])

    @app.get(STUDY + "/signals")
    def signals(sid: str, page: int = PAGE, decision: str = "", kind: str = ""):
        with storage.connection(path) as db:
            storage.get_study(db, sid)
            clauses, values = ["study_id=?"], [sid]
            if decision:
                clauses.append("decision=?")
                values.append(decision)
            if kind:
                clauses.append("instr(',' || kinds || ',', ?) > 0")
                values.append("," + kind + ",")
            return storage.page_rows(db, "signals", clauses, values, "start DESC,id", page, "*",
                                     storage.signal_row)

    @app.get(STUDY + "/windows/{wid}")
    def window(sid: str, wid: str):
        with storage.connection(path) as db:
            result, events = storage.window_detail(db, storage.get_study(db, sid), wid)
            return result | dict(events=events)

    @app.get(STUDY + "/cases")
    def cases(sid: str, page: int = PAGE, status: str = "", risk: str = "",
              sort: str = Query("time", pattern="^(risk|time)$")):
        with storage.connection(path) as db:
            storage.get_study(db, sid)
            clauses, values = ["study_id=?"], [sid]
            if status:
                clauses.append("status=?")
                values.append(status)
            if risk:
                clauses.append("risk=?")
                values.append(risk)
            order = "start DESC,id"
            if sort == "risk":
                order = "CASE risk WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 WHEN 'LOW' THEN 3 ELSE 4 END," + order
            return storage.page_rows(db, "cases", clauses, values, order, page, "*", storage.case_row)

    @app.get(STUDY + "/cases/{cid}")
    def case(sid: str, cid: str):
        with storage.connection(path) as db:
            return storage.case_detail(db, sid, cid)

    @app.post(STUDY + "/cases/{cid}")
    def change_case(sid: str, cid: str, change: Change):
        with storage.connection(path, write=True) as db:
            return storage.change_case(db, sid, cid, change)

    return app
