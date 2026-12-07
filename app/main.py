"""DataCentor 数据中心 · 服务入口（端口 8009）。

三组路由共存于同一端口（设计方案 1.5）：
- /api/*      业务数据接口：查、存、删、读二进制字段
- /admin/*    管理页面（Jinja2）与 /admin/api/*
- /docs       Swagger UI（本地静态资源，内网离线可用）

CORS 全放，仅在「内网部署 + 反向代理」前提下成立。
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from . import __version__, errors
from .admin import inspect as inspect_mod
from .admin.api import router as admin_api_router
from .api import binary as binary_api
from .api import delete as delete_api
from .api import query as query_api
from .api import save as save_api
from .audit import writer as audit_writer
from .config.settings import SETTINGS
from .core.config_store import STORE
from .db import connection as DB
from .db import sqlite as sqlite_db
from .errors import AppError
from .schemas import DeleteRequest, QueryRequest, SaveRequest

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("datacentor")

# MIT 许可证正本位于项目根目录，/license 端点原样返回其内容
LICENSE_PATH = BASE_DIR.parent / "LICENSE"
_LICENSE_HEADERS = {"Content-Disposition": 'inline; filename="LICENSE"'}

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _asset_version() -> str:
    latest = 0.0
    for path in (BASE_DIR / "static").rglob("*"):
        if path.is_file():
            try:
                latest = max(latest, path.stat().st_mtime)
            except OSError:
                continue
    return str(int(latest) or 1)


ASSET_VER = _asset_version()
templates.env.globals["asset_ver"] = ASSET_VER
templates.env.globals["base_path"] = SETTINGS.base_path
templates.env.globals["port"] = SETTINGS.port


class BasePathMiddleware:
    """把 DC_BASE_PATH 前缀「剥掉」后再交给路由匹配。

    页面里的链接全部带前缀（{{ base_path }}/admin、{{ base_path }}/static/…），
    但路由本身是挂在根上的（/admin、/static/…）。所以两种访问方式都要能用：

        不带前缀直连  http://127.0.0.1:8009/admin
        带前缀访问    http://127.0.0.1:8009/DataCentor/admin

    反向代理侧保留前缀转发（剥前缀容易漏掉 /DataCentor 本身），
    由本中间件在入口处剥掉，路由按 /admin 匹配。根路径 /admin 直连同样可用，
    因此带不带前缀都不会 404。

    只改 path、**不改 root_path**：Starlette 1.x 的 Mount 不再裁剪 path，
    静态文件是按 ``path - root_path`` 定位的。若这里把 root_path 也设成
    /DataCentor，则 /DataCentor/static/css/app.css 会被算成
    static/css/app.css 之外的路径而 404（实测踩过）。页面里的链接本来就
    由模板的 base_path 统一生成，不依赖 root_path。
    """

    def __init__(self, app, prefix: str) -> None:
        self.app = app
        self.prefix = prefix.rstrip("/")

    async def __call__(self, scope, receive, send):
        if self.prefix and scope.get("type") in ("http", "websocket"):
            path = scope.get("path") or ""
            if path == self.prefix or path.startswith(self.prefix + "/"):
                scope = dict(scope)
                inner = path[len(self.prefix):] or "/"
                scope["path"] = inner
                scope["raw_path"] = inner.encode("utf-8")
        await self.app(scope, receive, send)


def _resolve_entity(name: str):
    entity = STORE.get_entity(name)
    if entity is None:
        raise errors.entity_not_found(name)
    if not entity.enabled:
        raise errors.entity_disabled(name)
    return entity


def _client_source(request: Request) -> str:
    ip = request.client.host if request.client else ""
    ua = request.headers.get("user-agent", "")
    return f"{ip} | {ua}"[:400]


def _audit(entity, action, request, **kwargs) -> None:
    audit_writer.record(entity, action, source=_client_source(request), **kwargs)


@asynccontextmanager
async def lifespan(app: FastAPI):
    sqlite_db.init_db(Path(app.state.db_path))
    # 文件数据库存放目录：启动即创建，避免首次上传时报"目录不存在"
    try:
        DB.ensure_folder()
    except OSError as exc:  # pragma: no cover - 取决于部署目录权限
        log.error("无法创建 SQLite 存放目录 %s：%s", DB.sqlite_folder(), exc)
    audit_writer.start()
    # 启动时重跑唯一索引核对（设计方案 6.8）：不阻断启动，只记录告警
    try:
        snapshot = STORE.reload(connection_probe=inspect_mod.probe_entity)
        for warning in snapshot.warnings:
            if warning.get("code") == "UNIQUE_INDEX_MISSING":
                log.warning(
                    "UNIQUE_INDEX_MISSING 实体=%s：%s",
                    warning.get("entity"),
                    warning.get("message"),
                )
    except Exception as exc:  # noqa: BLE001 - 配置库异常不应导致服务无法启动
        log.error("启动时加载配置失败：%s", exc)
    log.info("DataCentor 就绪，端口 %s，实体 %d 个", SETTINGS.port, len(STORE.entities()))
    yield
    audit_writer.stop()
    DB.reset_pool()


def create_app(db_path: Path | str | None = None) -> FastAPI:
    """构建应用。

    db_path 允许显式指定配置库位置（测试用）；不给则用环境变量/默认值。
    """
    resolved_db = Path(db_path) if db_path is not None else SETTINGS.db_path

    app = FastAPI(
        title="DataCentor 数据中心 API",
        version=__version__,
        description=(
            "**数据中心是存储引擎，不是业务系统。**\n\n"
            "前端只认三个动作：查、存、删。表结构、SQL、连接、事务都不参与业务代码。\n\n"
            "**支持的数据库**：SQL Server、MySQL、SQLite（文件数据库，由数据中心托管）。\n"
            "三个业务接口对数据库类型完全透明——同一个 `entity` 无论挂在哪种连接上，"
            "调用方式、请求体、返回结构都一致。\n\n"
            "**使用前须知**\n"
            "- `entity` 必须与「实体配置」页里配置的名称完全一致。\n"
            "- 存接口有三个工作原语：`新增`（默认）/ `更新` / `新增或更新`。\n"
            "  `更新` 定位不到记录会返回 `NOT_FOUND`，**不会静默转成新增**。\n"
            "- 配置了防重键的实体，重复数据按命中策略处理；"
            "`收集返回` 时重复的完整行在响应的 `duplicates` 里。\n"
            "- 金额字段一律返回**字符串**（如 \"0.13\"），保证精度不丢。\n\n"
            "**典型顺序**：查配置 → 查列表 → 存（新增/更新）→ 有重复看 duplicates。"
        ),
        docs_url=None,
        redoc_url="/redoc",
        license_info={"name": "MIT"},
        lifespan=lifespan,
    )
    app.state.db_path = str(resolved_db)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # 放在 CORS 之后加入 => 位于最外层，先剥掉 /DataCentor 前缀再进后续处理
    if SETTINGS.base_path:
        app.add_middleware(BasePathMiddleware, prefix=SETTINGS.base_path)

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.include_router(admin_api_router)

    # ------------------------------------------------ 错误处理

    @app.exception_handler(AppError)
    async def app_error_handler(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        details = {}
        for error in exc.errors():
            location = ".".join(
                str(part) for part in error.get("loc", ()) if part != "body"
            )
            details[location or "body"] = error.get("msg", "参数不合法")
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "code": "VALIDATION_ERROR",
                "message": "请求参数校验失败",
                "details": details,
            },
        )

    # ------------------------------------------------ 业务数据接口

    @app.post(
        "/api/query",
        summary="查",
        description=(
            "按条件读取实体数据。\n\n"
            "- `where` 为条件列表，之间 **AND**；需要 OR 用 `{\"logic\":\"or\",\"children\":[...]}`。\n"
            "- `select` 与 `where.field` 必须落在实体的可读字段内，否则整次请求拒绝。\n"
            "- 不传 `page` 时 `data` 返回全部结果（适合小表）；分页时自动返回 `total`。"
        ),
        tags=["业务数据"],
        openapi_extra={
            "requestBody": {
                "content": {
                    "application/json": {
                        "example": {
                            "entity": "付款申请",
                            "where": [
                                {"field": "申请日期", "op": ">=", "value": "2026-11-01"}
                            ],
                            "orderBy": "申请日期 DESC",
                            "page": 1,
                            "pageSize": 8,
                        }
                    }
                }
            }
        },
    )
    def api_query(payload: QueryRequest, request: Request) -> dict:
        entity = _resolve_entity(payload.entity)
        config = STORE.get_connection(entity.connection_name)
        try:
            result = query_api.run_query(
                entity,
                config,
                payload.where,
                payload.orderBy,
                payload.page,
                payload.pageSize,
                payload.select,
                payload.returnTotal,
            )
        except AppError as exc:
            _audit(entity.name, "query", request, success=False, error=exc.code)
            raise
        _audit(entity.name, "query", request, success=True,
               changes={"rows": len(result.get("data") or [])})
        return result

    @app.post(
        "/api/save",
        summary="存",
        description=(
            "新增或更新数据。\n\n"
            "**返回两组数据**\n"
            "- `savedata`：写入成功的记录（若实体定义了联合主键，每条都带主键值）\n"
            "- `errdata`：写入失败的记录（原始数据 + 主键（若能确定）+ 失败原因）\n\n"
            "**逐条处理**：单条失败不影响其余记录，成功与失败同时返回，"
            "`success` 表示是否全部成功。\n\n"
            "**工作原语（primitive）**\n"
            "- `新增`（默认）：只插入。\n"
            "- `更新`：按联合主键定位，定位不到进 `errdata`，不会静默新增。\n"
            "- `新增或更新`：按联合主键定位，命中更新、未命中插入。\n\n"
            "**防重**：实体配置了防重键时，命中按命中策略处理；"
            "`收集返回` 的重复记录同时出现在 `duplicates` 与 `errdata`（code=DUPLICATE）。"
        ),
        tags=["业务数据"],
        openapi_extra={
            "requestBody": {
                "content": {
                    "application/json": {
                        "examples": {
                            "新增一条": {
                                "summary": "新建付款申请",
                                "value": {
                                    "entity": "付款申请",
                                    "primitive": "新增",
                                    "data": {"申请编号": "PA001", "收款单位": "王小红", "申请金额": "0.13"},
                                },
                            },
                            "批量导入（收集重复）": {
                                "summary": "导入银行流水，重复的返回前端",
                                "value": {
                                    "entity": "银行日志",
                                    "primitive": "新增",
                                    "data": [
                                        {"账户": "6222...0001", "交易时间": "2026-11-17T10:22:31", "金额": "1200.00"}
                                    ],
                                },
                            },
                        }
                    }
                }
            }
        },
    )
    def api_save(payload: SaveRequest, request: Request) -> dict:
        entity = _resolve_entity(payload.entity)
        config = STORE.get_connection(entity.connection_name)
        try:
            result = save_api.save(
                entity,
                config,
                payload.data,
                primitive=payload.primitive,
            )
        except AppError as exc:
            _audit(entity.name, "save", request, primitive=payload.primitive,
                   success=False, error=exc.code)
            raise
        _audit(
            entity.name,
            "save",
            request,
            primitive=payload.primitive,
            changes={
                "inserted": result.get("inserted"),
                "updated": result.get("updated"),
                "skipped": result.get("skipped"),
                "saved": result.get("saved"),
                "failed": result.get("failed"),
                "err_codes": sorted({e.get("code") for e in (result.get("errdata") or [])}),
            },
            # 部分失败也应记为失败，便于审计追查
            success=not (result.get("errdata") or []),
            error=None if not result.get("errdata")
            else f"{result['failed']} 条失败",
        )
        return result

    @app.post(
        "/api/delete",
        summary="删",
        description=(
            "按联合主键删除一行。\n\n"
            "- `允许删` 为假的实体一律拒绝；无联合主键的实体恒不允许删除。\n"
            "- 删除不存在的记录返回 `deleted: 0` 且 `success: true`（幂等）。\n"
            "- 不提供批量删。"
        ),
        tags=["业务数据"],
        openapi_extra={
            "requestBody": {
                "content": {
                    "application/json": {
                        "example": {"entity": "付款明细", "key": 103}
                    }
                }
            }
        },
    )
    def api_delete(payload: DeleteRequest, request: Request) -> dict:
        entity = _resolve_entity(payload.entity)
        config = STORE.get_connection(entity.connection_name)
        try:
            result = delete_api.delete(entity, config, payload.key)
        except AppError as exc:
            _audit(entity.name, "delete", request, key_value=payload.key,
                   success=False, error=exc.code)
            raise
        _audit(entity.name, "delete", request, key_value=payload.key,
               changes={"deleted": result.get("deleted")}, success=True)
        return result

    @app.get(
        "/api/binary",
        summary="读二进制字段（原样返回字节流）",
        description=(
            "按主键读取一行里的**二进制列**（image / varbinary / BLOB），"
            "直接以原始字节流返回，不包 JSON、不做 hex/base64 编码。\n\n"
            "**为什么需要它**：`/api/query` 返回 JSON，二进制列只能给"
            "`<binary N bytes>` 占位符（防误把大字段塞进列表），"
            "于是没有任何入口能拿到原始字节。本接口补上这个入口。\n\n"
            "**参数**\n"
            "- `entity`：实体名（与配置一致）\n"
            "- `key`：单列主键给标量；联合主键给 JSON 对象，如 `{\"单号\":\"A1\",\"行号\":2}`\n"
            "- `column`：要读取的二进制列名\n\n"
            "**安全**：实体须启用且允许查；`column` 须在可读字段内；"
            "该列在库里须是二进制类型，否则 `NOT_BINARY_COLUMN`。\n\n"
            "**返回**：`Content-Type` 按文件头识别（JPEG/PNG/GIF/BMP/TIFF/PDF），"
            "识别不出为 `application/octet-stream`；同时给出 "
            "`Content-Length`、`Content-Disposition: inline` 与 `X-DataCentor-Binary-Size`。"
        ),
        tags=["业务数据"],
    )
    def api_binary(
        entity: str,
        key: str,
        column: str,
        request: Request,
        download: bool = False,
    ):
        resolved = _resolve_entity(entity)
        config = STORE.get_connection(resolved.connection_name)
        # key 允许两种写法：标量（13）或 JSON 对象（{"单号":"A1","行号":2}）
        raw_key: object = key
        text = (key or "").strip()
        if text.startswith("{"):
            try:
                raw_key = json.loads(text)
            except ValueError as exc:
                raise AppError(
                    400, "BAD_ARGUMENT", f"key 不是合法的 JSON 对象：{exc}"
                ) from exc
        try:
            payload, media_type = binary_api.run_binary(
                resolved, config, column, raw_key
            )
        except AppError as exc:
            _audit(resolved.name, "query", request, success=False, error=exc.code)
            raise
        _audit(
            resolved.name,
            "query",
            request,
            changes={"binary_column": column, "bytes": len(payload)},
            success=True,
        )
        disposition = "attachment" if download else "inline"
        return Response(
            content=payload,
            media_type=media_type,
            headers={
                "Content-Disposition": disposition,
                "X-DataCentor-Binary-Size": str(len(payload)),
                # 同一行同一列的内容不会变，允许浏览器短期缓存，减少重复拉取
                "Cache-Control": "private, max-age=300",
            },
        )

    @app.get("/api/health", summary="健康检查", tags=["运维"],
             description="返回服务状态、版本与实体数量，供运维探活。")
    def health() -> dict:
        return {
            "status": "ok",
            "app": "datacentor",
            "version": __version__,
            "port": SETTINGS.port,
            "entities": len(STORE.entities()),
            "connections": len(STORE.connections()),
            "warnings": len(STORE.warnings()),
        }

    # ------------------------------------------------ 开源许可
    # MIT 许可证（版权所有 2026 上海真麦科技有限公司）。
    # 正本为项目根目录的 LICENSE 文件；此端点让接收方通过 API 直接取到许可证全文，
    # 与 OpenAPI 规范中“接口文档声明 license 元数据”的做法一致。
    # 许可证文件缺失时返回说明文本而不是 500，避免探活/文档拉取被阻断。
    @app.get(
        "/license",
        tags=["运维"],
        summary="开源许可（MIT）",
        description="返回本项目 MIT 许可证全文（纯文本，UTF-8）。",
    )
    def license_text():
        try:
            text = LICENSE_PATH.read_text(encoding="utf-8")
        except FileNotFoundError:
            return PlainTextResponse(
                "许可证文件缺失：LICENSE",
                status_code=404,
                headers=_LICENSE_HEADERS,
            )
        return PlainTextResponse(text, headers=_LICENSE_HEADERS)

    # ------------------------------------------------ 管理页面

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(BASE_DIR / "static" / "favicon.svg", media_type="image/svg+xml")

    @app.get("/", include_in_schema=False)
    def page_root():
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url=f"{SETTINGS.base_path}/admin")

    def _page(request: Request, name: str, active: str, **extra):
        return templates.TemplateResponse(
            request=request,
            name=name,
            context={"active": active, "warnings": STORE.warnings(), **extra},
        )

    @app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
    def page_home(request: Request):
        return _page(request, "home.html", "home")

    @app.get("/admin/connection", response_class=HTMLResponse, include_in_schema=False)
    def page_connection(request: Request):
        return _page(request, "connection.html", "connection")

    @app.get("/admin/entity", response_class=HTMLResponse, include_in_schema=False)
    def page_entity(request: Request):
        return _page(request, "entity.html", "entity")

    @app.get("/admin/entity/preview", response_class=HTMLResponse, include_in_schema=False)
    def page_preview(request: Request):
        return _page(request, "preview.html", "preview")

    @app.get("/admin/sql", response_class=HTMLResponse, include_in_schema=False)
    def page_sql_console(request: Request):
        return _page(request, "sql_console.html", "sql")

    @app.get("/admin/sql-diag", response_class=HTMLResponse, include_in_schema=False)
    def page_sql_diag(request: Request):
        """Tab 补全诊断页（排查浏览器环境问题用）。"""
        return _page(request, "sql_diag.html", "sql")

    @app.get("/admin/logs", response_class=HTMLResponse, include_in_schema=False)
    def page_logs(request: Request):
        return _page(request, "logs.html", "logs")

    @app.get("/demo/dclinkor", response_class=HTMLResponse, include_in_schema=False)
    def page_demo_dclinkor():
        """DCLinkor.js 对接示例页（独立静态文件，方便直接拷贝复用）。"""
        from fastapi.responses import FileResponse

        return FileResponse(BASE_DIR / "static" / "demo" / "dclinkor.html")

    @app.get("/docs", response_class=HTMLResponse, include_in_schema=False)
    def page_docs(request: Request):
        return templates.TemplateResponse(request=request, name="docs.html", context={})

    return app


app = create_app()
