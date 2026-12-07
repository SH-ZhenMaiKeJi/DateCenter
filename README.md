# DataCentor 数据中心

面向业务前端的**统一数据存储引擎**：前端只认「查、存、删」三个动作，表结构、SQL、
连接与事务都不参与业务代码。

- **服务入口**：`app/main.py`（默认端口 8009）
- **业务 API**：`POST /api/query`、`POST /api/save`、`POST /api/delete`、`GET /api/health`
- **管理端**：`/admin`（Jinja2 页面）与 `/admin/api/*`
- **接口文档**：`/docs`（Swagger UI，本地静态资源，内网离线可用）、`/redoc`

## 项目结构

```
DataCentor 数据中心\
├── app\              服务源码（FastAPI 应用、模板、静态资源）
├── tests\            单元测试（用临时库，不连真实数据库）
├── doc\              文档（设计 / 使用）
├── run.py            启动入口
├── start.bat         首次运行会生成 .env 密钥，然后后台启动
├── stop.bat          停止服务
├── restart.bat       重启
├── update.ps1        就地更新：停服 → 备份 → 只覆盖代码 → 健康检查 → 失败自动回滚
├── requirements.txt  依赖清单（开发/测试用）
├── requirements.prod.txt  部署用精简依赖（不含测试工具）
├── version.txt       部署版本号，update.ps1 据此比对
├── LICENSE           许可证（英文正本；get /license 接口从此文件读取，勿移动）
└── data\ logs\ sqliteFolder\   运行期数据，不入版本库（.gitignore 排除）
```

**发布到服务器时只需**：`app\` + `run.py` + `requirements.txt` + `LICENSE`（约 4.3 MB）。
`data\`、`logs\`、`sqliteFolder\`、`.env` 由服务器外置目录提供，升级时不得覆盖。

## 启动

```bat
start.bat        :: 首次运行会生成 .env 密钥，然后后台启动
stop.bat         :: 停止服务
restart.bat      :: 重启
```

```bash
python run.py                 # 前台启动
python run.py --port 8010     # 换端口
python run.py --status        # 查看运行状态
python run.py --stop          # 停止后台服务
```

## 文档

全部文档集中在 [`doc/`](./doc/) 目录，按用途分为设计、使用两块：

| 目录 | 文档 | 内容 |
|---|---|---|
| `doc/设计/` | [数据中心设计方案.md](./doc/设计/数据中心设计方案.md) | 总体设计（v3.0） |
| | [数据中心设计方案-v2.0.md](./doc/设计/数据中心设计方案-v2.0.md) | 历史版本，仅供追溯 |
| `doc/使用/` | [产品手册.md](./doc/使用/产品手册.md) | **前端对接篇**：数据托管、操作托管、DCLinkor.js 规范（一个项目一份、内置项目名、改名即迁移） |
| | [接口配置JSON格式说明.md](./doc/使用/接口配置JSON格式说明.md) | 实体（接口）配置字段 |
| | [多数据库连接支持.md](./doc/使用/多数据库连接支持.md) | SQL Server / MySQL / SQLite 差异 |
| | [按接口名获取数据列.md](./doc/使用/按接口名获取数据列.md) | 按接口名取可返回列的办法 |

## 架构图

![系统架构图](./doc/设计/系统架构图.png)

## 业务流程

下表按业务域索引主要接口与实现文件（原 `业务流程图.drawio` 源文件当前不在库内，需要时按此表重建）：

| 页签 | 业务 | 主要接口 / 文件 |
|---|---|---|
| 系统架构图 | 全局分层 | — |
| ① 前端增删改查 | 条件组装、校验、事务、审计 | `DCLinkor.js`、`/api/query`·`save`·`delete` |
| ② 前端调用 AI | 浏览器经数据中心代理调用模型 | `/admin/api/ai/chat`、`/ai-status` |
| ③ OCR 解析发票 | 认字 → 抽字段 → 可编辑表格 → CSV | `/ai/ocr`、`/ai/chat` |
| ④ 配置导出与导入 | JSON 备份恢复（merge） | `/admin/api/entity-export`·`entity-import` |
| ⑤ 数据接口新建 | 手工配置、保存即校验 | `/admin/api/object/inspect`、`/entity/save` |
| ⑥ Agent 自动生成配置 | AI 建议 → 人工确认 → 保存 | `/admin/api/entity/ai-suggest`、`services/ai_config.py` |
| ⑦ 分类管理与迁移 | 项目前缀、迁移/复制、测试与上线分离 | `/admin/api/project/{create,rename,move}` |
| ⑧ SQL 控制台 AI 自动查询 | 自然语言 → SQL → 执行 → 解读 | `/admin/api/sql/{generate,generate-cloud,execute,answer}` |

## 测试

```bash
python -m pytest tests -q
```

测试使用临时库，不连接真实数据库。

---

## 授权与版权

- **许可证**：MIT
- **版权所有**：(c) 2026 上海真麦科技有限公司（Shanghai Zhenmai Technology Co., Ltd.）
- **许可文件**：项目根目录 [`LICENSE`](./LICENSE)（英文正本，具有法律效力）、
  [`LICENSE.zh-CN.md`](./LICENSE.zh-CN.md)（中文译本，仅供参考）
- **经 API 获取**：`GET /license` 返回许可证全文（`text/plain; charset=utf-8`）；
  `/openapi.json` 的 `info.license` 字段声明为 MIT。
