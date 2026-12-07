# DataCentor 接口配置文件（JSON）格式与字段说明

> 权威来源：`app/schemas.py`(EntityRequest)、`app/core/entity.py`(Entity)、
> `app/db/sqlite.py`(data_entity 建表)、`app/admin/api.py`(导出/导入)、
> `app/services/ai_config.py`(字段语义 Prompt)、`app/core/validator.py`(校验规则)。
> 结论均由实际代码与实际导出数据核对，非推测。

## 一、配置文件是什么

"配置文件"指 DataCentor 的**接口（实体）配置集合**，走两个接口：

| 用途 | 接口 | 说明 |
|---|---|---|
| 导出 | `GET /admin/api/entity-export` | 输出全部接口配置为 JSON |
| 导入 | `POST /admin/api/entity-import?mode=merge\|replace` | 批量导入，按 name 匹配 |

导入的 `mode`：
- `merge`（默认）：同名更新（保留原 id），不同名新增；
- `replace`：先清空全部配置再导入，**必须同时在请求体传 `confirm: "REPLACE"`**，否则 400。

## 一·五、导出/导入的匹配性与重名检测（实测结论）

### 匹配方式：只按 `name` 精确匹配

| 场景 | 结果 |
|---|---|
| 导出后原样导回（merge） | ✅ 可导回，同名更新、保留原 `id`，重复导入不产生重复记录 |
| 缺少 `entities` 数组 | ❌ 400 `BAD_FORMAT` |
| 数组元素不是对象 | ⚠️ 跳过并在 `errors` 记录「不是对象」 |
| 缺少 / 为空 `name` | ⚠️ 跳过并在 `errors` 记录「缺少 name」 |
| **缺少 / 空白 `physical_object`** | ⚠️ 拒绝该条并在 `errors` 记录（**不再让整批 500**） |
| **`physical_object` 在库中不存在** | ⚠️ 拒绝该条，错误含「库中找不到该对象」 |
| **同一文件内出现同名** | ⚠️ 拒绝后一条并在 `errors` 记录「与第 N 条重名」 |
| 其它元素 | ✅ 正常导入（部分失败不影响其余） |

### 重名检测（现已补齐）

- **与库中重名**：不报错，`merge` 下视为更新（保留 id）；`replace` 下先清空则会新建。这是设计行为。
- **同一文件内重名**：现已**拒绝后一条**并给出「与第 N 条重名」的错误。
  （修复前是静默覆盖，且返回值还显示成功，属隐性数据丢失。）
- 导入**仍不做完整静态校验**：`identity_key` 指向不存在的列之类问题仍能入库，
  只有 `physical_object` 做了必填 + 存在性核验（页面「保存」才跑完整 validator）。
- 导入**不是部分覆盖**：只更新文件中出现的字段，未出现的字段保留库中原值。
  因此"精简文件"导入会让配置变成新旧混合（如 `allow_save` 被改、`allow_delete` 仍是旧值）。

### 物理对象核验（`skip_unverified`）

导入默认会连库核验 `physical_object` 是否真实存在，**只拒绝「确定不存在」的配置**：

- 库连得上但没有该对象 → 拒绝该条；
- 连不上库 / 连接不可用（属环境问题）→ **放行**，不据此拒绝整批；
- 需要跳过核验时传 `skip_unverified: true`。

> 注意：核验依赖连接密码可解密。若服务启动时没有加载 `.env` 里的 `DC_SECRET_KEY`，
> 连接会解密失败而被判为"环境问题"从而放行。**请务必用 `start.bat` 启动服务。**

### 结论

1. **`project` 已纳入导入白名单并入库**，导入后项目归属不变；
   文件里出现过的项目名会自动登记，避免项目标签缺失。
   （修复前 `project` 被丢弃，所有接口落入「未分类」。）
2. **`id` 被导出排除**，匹配完全依赖 `name`；`name` 有差异（如项目前缀不同）会被当成新接口插入。
3. 「未分类」是兜底项目，`project` 留空即视为未分类。

## 一·六、接口跨项目迁移（拖动到项目标签）

新增接口：`POST /admin/api/project/move?project=<目标项目>`，请求体为接口名数组：

```json
["erp_银行日志", "erp_银行流水"]
```

行为：
- 接口名前缀随项目**自动改写**：`erp_银行日志` → `付款管理_银行日志`（先摘旧前缀再补新前缀）；
- 迁入/迁出「未分类」时不加/去掉前缀；
- 任何一条撞名则**整批拒绝**（`409 MOVE_CONFLICT`，返回 `conflicts` 列表），不做部分迁移；
- `id` 保持不变（是改名不是重建），并在同一事务内更新 `project`；
- 目标项目必须存在（「未分类」除外），目标会自动登记为项目。

前端用法：在接口列表勾选后，**直接把行拖到顶部项目标签上**即可迁移；
也可在批量栏用「迁移到项目」下拉完成。已选行拖拽时会自动带上所有已勾选项。


## 二、文件整体结构（导出格式）

```json
{
  "success": true,
  "format": "datacentor-entities",
  "version": 1,
  "exported_at": "2026-11-20T17:03:38",
  "count": 3,
  "entities": [ { ...单个接口配置... } ]
}
```

导入时真正被读取的只有 **`entities` 数组**（缺失报 `BAD_FORMAT`）；其余键仅为标识。

## 三、单个接口配置的字段

> ⚠️ **注意两种写法**：导出的文件里，列表/对象类字段是**JSON 字符串**（如 `"[\"id\"]"`、`"{\"createTime\":\"创建时间\"}"`）；
> 而导入支持**原生数组/对象**（推荐手写时用原生形式）。导入时若给的是数组/对象会自动转成 JSON 文本。
> 布尔值导入时接受 `true/false`，会转成 0/1。

| 字段 | 类型 | 默认 | 含义与要点 |
|---|---|---|---|
| `name` | string | 必填 | 接口名，**全库唯一**，也是前端 `query/save/delete` 使用的标识。凡建接口时若不以「项目名_」开头会自动补前缀 |
| `project` | string | `未分类` | 所属项目（页面标签）。⚠️ **导入白名单里没有这个字段，导入会被静默丢弃、统一落成「未分类」**（已实测） |
| `module` | string | `""` | 项目内的业务区块，**仅分类标签**，可空。AI 配置时被强制填成项目名；不等同项目时改名不跟着变 |
| `connection_name` | string | 空 | 数据库连接名。**留空 = 使用当前默认连接**（不是硬编码 `default`） |
| `physical_object` | string | 必填 | 物理表/视图名，如 `银行日志`、`dbo.出库申请` |
| `identity_key` | string[] | `[]` | **联合主键**：能唯一定位一行的列。有自增主键用 `["id"]`；无则用能唯一定位的业务列组合（如 单据号+行号）；纯日志表给 `[]`。**为空时 `allow_delete` 强制为 false** |
| `dedup_key` | string[] | `[]` | **防重键**：什么算"同一条记录"，用于导入去重。普通业务表通常留空；银行流水等需防重复导入时才配 |
| `dedup_index` | string\|null | null | 防重键对应的**唯一索引名**。与实际库中索引名不一致会报错 |
| `dedup_action` | enum | `拒绝` | 防重命中策略，四选一：`拒绝`(撞单报错) / `收集返回`(重复的返回给前端，其余入库) / `跳过`(静默跳过只计数) / `更新`(用本次数据覆盖)。配了 `dedup_key` 必须指定 |
| `allow_query` | bool | `true` | 是否允许查询 |
| `allow_save` | bool | `false` | 是否允许保存（新增/更新）。纯只读视图应为 false |
| `allow_delete` | bool | `false` | 是否允许删除。**无 `identity_key` 时恒为 false**（业务单据通常也不给删） |
| `readable_columns` | string[]\|null | `null` | **可读字段**：前端能查到哪些列。**空数组/`null` = 全部列可读**（最常见）。仅在存在敏感列时才给具体列表 |
| `writable_columns` | string[] | `[]` | **可改写字段**：⚠️ 语义不对称——**仅限制「更新」**；**新增(插入)不限制字段权限**，只要列在 `readable_columns` 内即可写。即它不是"白名单"意义上的全写权限 |
| `required_columns` | string[] | `[]` | **不可为空字段**。新增时必须全部有值；更新时只校验本次传了且置空的列。auto_fill 覆盖的列视为已提供 |
| `default_order` | string\|null | null | 默认排序，如 `交易日期 DESC`。排序列必须在 `readable_columns` 内（当其非空时） |
| `auto_fill` | object | `{}` | **自动填**：系统自动写入的列，不交给前端传。见下方四个键 |
| `version_column` | string\|null | null | **版本列**名。当前版本中它仅参与"该列必须在库中存在"的校验（`COLUMN_NOT_FOUND`），**代码里尚未实现乐观锁**，属预留字段 |
| `enabled` | bool | `true` | 是否启用。停用后业务接口拒绝访问（`ENTITY_DISABLED`） |
| `description` | string\|null | null | 备注描述 |

### `auto_fill` 的四个键

| 键 | 写入时机 | 典型列名 |
|---|---|---|
| `createTime` | 仅**新增**时写当前时间 | 创建时间、登记时间、提交时间、录入时间 |
| `createUser` | 仅**新增**时写当前操作人 | 创建人、登记人、提交人 |
| `updateTime` | **每次写入**都刷新为当前时间 | 最后更新时间、修改时间、更新时间 |
| `updateUser` | 每次写入都记录操作人 | 最后修改人、修改人、更新人 |

规则：
- 同一列只能出现在一个键下；
- 这些列**不要**放进 `writable_columns`（系统自己填，前端不该传）；
- 判断看列名语义而非类型：`申请日期`/`付款日期`/`期望付款日期` 是业务时间，**不能**自动填。

```json
"auto_fill": { "createTime": "创建时间", "updateTime": "最后更新时间" }
```

## 四、校验规则（硬约束）

来自 `validator.validate_static()` 与字段语义约定，违反会报错：

| 规则 | 错误码 |
|---|---|
| `required_columns` 必须是 `writable_columns` 的**子集** | — |
| 当 `readable_columns` 非空时：`writable_columns`、`required_columns`、`default_order` 的列都必须在其中 | `WRITABLE_OUTSIDE_READABLE` / `REQUIRED_OUTSIDE_READABLE` / `ORDER_NOT_READABLE` |
| `identity_key`、`dedup_key` 内部不得有重复列 | `DUPLICATE_COLUMN` |
| `dedup_action` 必须是四个合法值之一 | `BAD_DEDUP_ACTION` |
| `identity_key` 为空 ⇒ `allow_delete` 必须为 false | — |
| 只能使用真实存在的列名，不得编造 | — |
| `dedup_key` 非空时，`dedup_index` 建议填写，且要与库中实际索引名一致 | — |

## 五、完整示例（原生形式，可直接导入）

```json
{
  "entities": [
    {
      "name": "GU_银行日志",
      "project": "GU",
      "module": "付款申请",
      "connection_name": "公司正式库",
      "physical_object": "银行日志",
      "identity_key": ["id"],
      "dedup_key": ["公司名称", "交易时间", "对方账号", "支出", "收入"],
      "dedup_index": "UX_银行日志_账户_时间_金额",
      "dedup_action": "收集返回",
      "allow_query": true,
      "allow_save": true,
      "allow_delete": false,
      "readable_columns": [],
      "writable_columns": ["公司名称", "交易时间", "对方账号", "支出", "收入", "备注"],
      "required_columns": ["公司名称"],
      "default_order": "交易日期 DESC",
      "auto_fill": { "createTime": "创建时间", "updateTime": "最后更新时间" },
      "version_column": null,
      "enabled": true,
      "description": "银行流水导入表"
    }
  ]
}
```

## 六、已知坑（实测确认）

1. ~~**导入会丢 `project`**~~ **已修复**：`project` 已纳入导入白名单，导入后归属不变，出现的项目会自动登记。
2. **`readonly_columns` 是废弃字段**：旧版本列仍留在库与导出结果里，当前代码不再使用（已由 `required_columns` 取代），可忽略。
3. **`writable_columns` 不限制新增**：以为它是"全字段白名单"会导致误判——新增写入只受 `readable_columns` 约束。
4. **项目名不能含下划线**：`_` 是接口名「项目名_接口名」的分隔符。
5. **改项目名会同步改接口名前缀与 `project`**（在同一事务内，并刷新缓存），改名前请留意重名冲突会整批拒绝。
6. **导入核验物理对象依赖连接可用**：服务未加载 `DC_SECRET_KEY` 时连接解密失败，
   核验会被当作"环境问题"放行。请用 `start.bat` 启动。
7. **同一文件内重名现已拒绝**（修复前是静默覆盖）。
8. **`identity_key` 指向不存在的列，导入仍不校验**（只有页面保存会校验）。想在导入阶段拦住，
   需要把 `validate_static` 也接进导入流程。
