/* ============================================================================
 * ★★★ 配置区（每个项目一份，交付 / 迁移 / 换环境只改这里）★★★
 *
 *   本文件属于「一个项目」。所有引用本文件的页面都属于该项目，
 *   页面里**不要**再声明项目名，调用接口时也只写「接口本名」。
 *
 *   改项目名  → 整套页面切到另一个项目的接口（迁移）
 *   改服务地址 → 部署到另一台数据中心
 * ========================================================================== */
window.DC_PROJECT_NAME  = 'erp';                          // 项目名（不含下划线）
window.DC_BASE_URL      = 'http://127.0.0.1:8009';        // 数据中心地址
window.DC_PROJECT_LABEL = 'ERP 业务系统';                 // 可选：页面标题展示用
/* ========================================================================== */

/**
 * DCLinkor.js —— DataCentor 数据连接器
 *
 * 业务系统只需要「查 / 存 / 删」三件事。表结构、SQL、连接池全部由
 * DataCentor 后台维护，前端不关心数据落在哪张表、哪个库。
 *
 * 设计参考 BaseWebClient 的风格：配置对象 + AbortController 超时 +
 * transformRequest / transformResponse 钩子。
 *
 * ─────────────────────────────────────────────────────────────
 * 快速上手
 * ─────────────────────────────────────────────────────────────
 *   <script src="DCLinkor.js"></script>
 *   <script>
 *     // 项目名与服务地址已写在上面「配置区」，页面无需再设
 *     const dc = new DCLinkor();          // 也可 window.dc（文件末尾已建好单例）
 *
 *     // 查：接口名只写「本名」，项目前缀由 DCLinkor 自动补
 *     const page = await dc.query('银行', {
 *       where: [{ field: '交易时间', op: '>=', value: '2026-01-01' }],
 *       orderBy: '交易时间 DESC',
 *       page: 1, pageSize: 20,
 *     });
 *     console.log(page.data, page.total);
 *
 *     // 存
 *     const r = await dc.save('银行', [
 *       { 公司名称: 'A', 交易时间: '2026-01-01 10:00:00', 支出: '100.00' },
 *     ], '新增');
 *     console.log(r.savedata, r.errdata);
 *
 *     // 删
 *     await dc.delete('银行', 123);
 *   </script>
 *
 * ─────────────────────────────────────────────────────────────
 * 项目切换（projectName）
 * ─────────────────────────────────────────────────────────────
 * 实体名 = 「项目名_接口名」。DCLinkor 会自动把传入的本名补成完整名：
 *   dc.query('银行')  →  erp_银行        （项目名 = 'erp'）
 *   dc.query('银行')  →  ERP发布_银行     （项目名 = 'ERP发布'）
 *
 * 迁移只改文件顶部配置区的 DC_PROJECT_NAME 一处，页面代码一行不用改。
 *
 * 项目名优先级（自高到低）：
 *   1) new DCLinkor({ projectName: 'xxx' })   —— 仅工具页/调试页显式指定
 *   2) window.DC_PROJECT_NAME                 —— 配置区，常规路径
 *   3) DCLinkor.projectName 静态值            —— 兼容老代码
 *
 * 已经带前缀的名字（如 'erp_银行'）不会被重复加前缀；projectName 为空或
 * 「未分类」时原样传，与后端规则一致。
 *
 * ─────────────────────────────────────────────────────────────
 * 错误约定（重要）
 * ─────────────────────────────────────────────────────────────
 * 1) 网络/HTTP 层失败 → 抛 DCLinkorError，带 status 与 code。
 * 2) HTTP 200 但业务失败（success=false）→ 抛 DCLinkorError，
 *    其中 code 来自响应体，例如 EMPTY_DATA / REQUIRED_FIELD_MISSING。
 * 3) 「存」接口是逐个数据判定的：部分成功时**不抛异常**，
 *    而是返回 { savedata, errdata }，调用方必须自己检查 errdata。
 *    若加 { throwOnPartial: true }，则会抛异常（不推荐用于批量）。
 */

class DCLinkorError extends Error {
  constructor(message, options = {}) {
    super(message);
    this.name = 'DCLinkorError';
    this.code = options.code || 'UNKNOWN';
    this.status = options.status || 0;
    this.details = options.details || null;
    this.response = options.response || null;
  }
}

/* ============================================================
 * 条件编译辅助（模块内私有）
 * ============================================================ */

/** 是否老格式的单条规则：{field, op, value} */
function _isLegacyRule(x) {
  return (
    x && typeof x === 'object' && !Array.isArray(x) &&
    typeof x.field === 'string' && x.field !== '' &&
    typeof x.op === 'string' && x.op !== ''
  );
}

/** 是否空条件容器（空对象 / 空数组 / 全被忽略） */
function _isEmptyNode(node) {
  if (node == null) return true;
  if (Array.isArray(node)) return node.length === 0;
  if (typeof node === 'object') return Object.keys(node).length === 0;
  return false;
}

/**
 * 用 AND 合并若干「条件数组」。
 * 约定：所有编译函数都返回**条件数组**，这里只做扁平化与合并。
 */
function _asAnd(children) {
  // 扁平化：把子数组展开一层，去掉空项
  const list = [];
  children.forEach((c) => {
    if (c == null) return;
    if (Array.isArray(c)) {
      c.forEach((one) => { if (one != null) list.push(one); });
    } else {
      list.push(c);
    }
  });
  if (!list.length) return [];
  if (list.length === 1) return [list[0]];
  return [{ logic: 'and', children: list }];
}

/** 用 OR 合并若干「条件数组」 */
function _asOr(children) {
  const list = [];
  children.forEach((c) => {
    if (c == null) return;
    if (Array.isArray(c)) {
      c.forEach((one) => { if (one != null) list.push(one); });
    } else {
      list.push(c);
    }
  });
  if (!list.length) return [];
  if (list.length === 1) return [list[0]];
  return [{ logic: 'or', children: list }];
}

/** 单条规则：field op value */
function _rule(field, op, value) {
  return { field: field, op: op, value: value };
}

/** 操作符别名，统一到服务端认识的写法 */
const _OP_ALIAS = {
  '==': '=',
  '!=': '<>',
  '<>': '<>',
  '=': '=',
  '>': '>',
  '>=': '>=',
  '<': '<',
  '<=': '<=',
  in: 'in',
  notin: 'notIn',
  notIn: 'notIn',
  like: 'like',
  likeleft: 'likeLeft',
  likeLeft: 'likeLeft',
  between: 'between',
  null: 'null',
  isNull: 'null',
  notnull: 'notNull',
  notNull: 'notNull',
  isNotNull: 'notNull',
};

function _normOp(op) {
  if (_OP_ALIAS[op] !== undefined) return _OP_ALIAS[op];
  const low = String(op).toLowerCase();
  if (_OP_ALIAS[low] !== undefined) return _OP_ALIAS[low];
  throw new DCLinkorError(
    '不支持的操作符「' + op + '」',
    { code: 'BAD_OPERATOR' }
  );
}

/** 空值类操作符不需要 value */
const _NULL_OPS = { null: true, notNull: true };

/**
 * 编译单个字段的条件值。
 *   标量           → 相等
 *   数组           → 该字段内部 OR（每个元素各自编译）
 *   对象           → 操作符映射
*       {   '>': 0 }                    → 收入 > 0
 *      { in: ['a','b'] }               → 分类 in (a,b)
 *      { like: ['a','b'] }             → like a OR like b
 *      { notNull: true }               → IS NOT NULL
 *      { between: ['a','b'] }          → between
 *      { $or: [...] }                  → 嵌套（字段级或）
 */
function _compileFieldValue(field, raw) {
  // null / undefined → 忽略
  if (raw === undefined || raw === null) return [];

  // 数组：该字段内部 OR
  if (Array.isArray(raw)) {
    return _asOr(raw.map((v) => _compileFieldValue(field, v)));
  }

  // 标量：相等
  if (typeof raw !== 'object') {
    return [_rule(field, '=', raw)];
  }

  // 对象：操作符映射（也可能是 $or / $and）
  const keys = Object.keys(raw);
  if (!keys.length) return [];

  const parts = [];
  keys.forEach((k) => {
    const v = raw[k];

    // 允许字段级嵌套分组
    if (k === '$or') {
      parts.push(_compileArrayGroup(v, 'or'));
      return;
    }
    if (k === '$and') {
      parts.push(_compileArrayGroup(v, 'and'));
      return;
    }

    const op = _normOp(k);

    // 空值判断：值取什么都可以，只要是真值
    if (_NULL_OPS[op]) {
      if (v === false || v === null || v === undefined) return; // {notNull:false} = 忽略
      parts.push(_rule(field, op, null));
      return;
    }

    // 值本身为 null → 忽略
    if (v === undefined || v === null) return;

    // like / in 等支持「值给数组」→ 内部 OR
    if (Array.isArray(v) && op !== 'in' && op !== 'notIn' && op !== 'between') {
      parts.push(
        _asOr(v.map((one) => _rule(field, op, one)))
      );
      return;
    }

    parts.push(_rule(field, op, v));
  });

  return _asAnd(parts);
}

/** 编译 $or / $and 的分组值（数组或对象） */
function _compileArrayGroup(v, logic) {
  let children = [];
  if (Array.isArray(v)) {
    // 数组：每个元素是独立条件块
    children = v.map((item) => DCLinkor.compileWhere(item));
  } else if (v && typeof v === 'object') {
    // 对象形式：{ $or: { a:1, b:2 } } 视为「每个字段是 or 的一个分支」
    const keys = Object.keys(v);
    children = keys.map((k) => _compileFieldValue(k, v[k]));
  } else {
    return [];
  }
  return logic === 'or' ? _asOr(children) : _asAnd(children);
}

/** 编译一个 where 对象 */
function _compileObject(obj) {
  const parts = [];

  Object.keys(obj).forEach((key) => {
    const val = obj[key];

    // 显式分组
    if (key === '$or') {
      parts.push(_compileArrayGroup(val, 'or'));
      return;
    }
    if (key === '$and') {
      parts.push(_compileArrayGroup(val, 'and'));
      return;
    }
    // 忽略未知的 $ 指令
    if (key.charAt(0) === '$') return;

    // 老格式混在对象里：{field:'x', op:'>', value:1}
    if (_isLegacyRule(obj) && key === 'field') {
      // 交给外层整体处理
      return;
    }

    parts.push(_compileFieldValue(key, val));
  });

  return _asAnd(parts);
}

class DCLinkor {
  /**
   * 项目名常量：实体名 = 「项目名_接口名」。
   *
   * 业务代码里只写「接口本名」，由本类自动补上项目前缀；
   * 想整体切到另一个项目（如调试用的镜像项目），只改这一个值即可。
   *
   *   dc.projectName = 'erp';        // 调 erp_银行
   *   await dc.query('银行');        // → 实际请求 erp_银行
   *
   * 换项目不发版：页面里可用 window.DC_PROJECT_NAME 覆盖，例如
   *   <script>window.DC_PROJECT_NAME = 'erp_debug';</script>
   * 构造时会优先取该全局值（库里没有下划线约定，项目名不能含下划线）。
   */
  static get projectName() {
    return DCLinkor._projectName;
  }

  static set projectName(value) {
    DCLinkor._projectName = String(value == null ? '' : value).trim();
  }

  /**
   * @param {Object}  config
   * @param {string}  [config.baseURL]       DataCentor 根地址；不传则用配置区的 window.DC_BASE_URL
   * @param {string}  [config.projectName]   项目名；不传则用配置区的 window.DC_PROJECT_NAME
   * @param {number}  [config.timeout]       超时毫秒，默认 30000
   * @param {Object}  [config.defaultHeaders] 额外请求头
   * @param {Function} [config.transformRequest]  请求体变换（默认原样返回）
   * @param {Function} [config.transformResponse] 响应体变换（默认原样返回）
   * @param {Function} [config.onLog]        调试回调 (level, msg, payload)
   */
  constructor(config = {}) {
    const hasWindow = typeof window !== 'undefined';

    // 服务地址优先级：构造参数 > 配置区 window.DC_BASE_URL
    const base = config.baseURL !== undefined
      ? config.baseURL
      : (hasWindow ? window.DC_BASE_URL : '');
    this.baseURL = String(base || '').replace(/\/+$/, '');

    this.timeout = config.timeout || 30000;
    this.defaultHeaders = {
      'Content-Type': 'application/json; charset=utf-8',
      ...(config.defaultHeaders || {}),
    };
    this.transformRequest = config.transformRequest || ((d) => d);
    this.transformResponse = config.transformResponse || ((d) => d);
    this.onLog = config.onLog || null;

    // 项目名优先级：构造参数 > window.DC_PROJECT_NAME（配置区）> 静态常量
    if (config.projectName !== undefined) {
      this.projectName = config.projectName;
    } else if (hasWindow && window.DC_PROJECT_NAME) {
      this.projectName = window.DC_PROJECT_NAME;
    } else {
      this.projectName = DCLinkor.projectName;
    }
  }

  /**
   * 把「接口名」规范成「项目名_接口名」。
   *
   * 规则（项目切换的唯一定义）：
   * - **带下划线**：下划线之前的部分视为项目名，整段替换成当前 projectName。
   *     其他项目_银行 + erp  →  erp_银行
   *     erp_银行      + erp2 →  erp2_银行
   *     erp_银行日志  + erp2 →  erp2_银行日志（只替换第一段）
   * - **不带下划线**：在前面拼接当前 projectName。
   *     银行 + erp  →  erp_银行
   * - 项目名为空（或「未分类」）时不加前缀，接口名原样使用。
   *
   * 这样切换项目只需要改 projectName 一处：业务代码始终写 `dc.save('银行', ...)`，
   * 传入带旧前缀的完整名也会被自动改成新项目。
   * 注意：项目名本身不允许含下划线（后端起名时已校验）。
   */
  _qualify(entity) {
    const name = String(entity == null ? '' : entity).trim();
    if (!name) return name;
    const project = String(this.projectName || '').trim();
    const hasProject = !!project && project !== '未分类';
    const cut = name.indexOf('_');
    if (cut >= 0) {
      // 带下划线：替换第一段（项目名），保留其后的接口本名
      const bare = name.slice(cut + 1);
      if (!bare) return name;                      // 「项目_」这种不完整名原样返回
      return hasProject ? project + '_' + bare : bare;
    }
    return hasProject ? project + '_' + name : name;
  }

  /* ============================================================
   * 一、底层请求
   * ============================================================ */

  async request(endpoint, options = {}) {
    const controller = new AbortController();
    const timeoutId = setTimeout(
      () => controller.abort(),
      options.timeout || this.timeout
    );

    const url = this.baseURL + endpoint;
    const body = options.data === undefined ? undefined : this.transformRequest(options.data);

    this._log('debug', `→ ${options.method || 'GET'} ${url}`, body);

    let response;
    try {
      response = await fetch(url, {
        method: options.method || 'GET',
        headers: { ...this.defaultHeaders, ...(options.headers || {}) },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
      });
    } catch (err) {
      clearTimeout(timeoutId);
      if (err.name === 'AbortError') {
        throw new DCLinkorError(`请求超时（${options.timeout || this.timeout}ms）`, {
          code: 'TIMEOUT',
        });
      }
      throw new DCLinkorError(`网络错误：${err.message}`, { code: 'NETWORK_ERROR' });
    }
    clearTimeout(timeoutId);

    // 解析响应体（即便状态码非 2xx，DataCentor 也会返回 JSON 错误结构）
    let payload = null;
    const text = await response.text();
    if (text) {
      try {
        payload = JSON.parse(text);
      } catch (e) {
        payload = null;
      }
    }

    this._log('debug', `← ${response.status} ${url}`, payload);

    if (!response.ok) {
      throw new DCLinkorError(
        (payload && payload.message) || `HTTP ${response.status}`,
        {
          code: (payload && payload.code) || 'HTTP_' + response.status,
          status: response.status,
          details: payload && payload.details,
          response: payload,
        }
      );
    }

    return this.transformResponse(payload);
  }

  _log(level, msg, payload) {
    if (this.onLog) this.onLog(level, msg, payload);
  }

  /** 业务失败（success === false）时统一抛错 */
  _assertSuccess(payload) {
    if (payload && payload.success === false) {
      throw new DCLinkorError(payload.message || '操作失败', {
        code: payload.code || 'BUSINESS_ERROR',
        details: payload.details,
        response: payload,
      });
    }
    return payload;
  }

  /* ============================================================
   * 条件简写 → 服务端标准格式
   *
   * 服务端只认：[{field, op, value}, {logic:'or', children:[...]}]
   * 这里把更好写的简写翻译过去，服务端零改动。
   *
   * 简写规则
   * ─────────────────────────────────────────────
   * 1) 对象默认 AND
   *      { 状态: '待审', 收入: {'>': 0} }
   *
   * 2) 数组表示 OR
   *      { $or: [ {A:1}, {B:2} ] }  或  where 直接给数组
   *
   * 3) 字段值给数组 = 该字段内部 OR
   *      { 对方账户名: { like: ['医疗','科技'] } }
   *      → 对方账户名 like 医疗 OR 对方账户名 like 科技
   *
   * 4) 标量 = 相等
   *      { 状态: '待审' }  →  status = '待审'
   *
   * 5) 操作符写在对象里
   *      { 收入: {'>': 0} }           比较
   *      { 分类: {in: ['转账','取现']} }
   *      { 备注: {notNull: true} }     空值判断（值取 true 即可）
   *
   * 6) $and / $or 显式分组，可任意嵌套
   *      { $or: [ {A:1, B:2}, {$and:[{C:3},{D:4}]} ] }
   *
   * 7) value 为 null / undefined 的条件**整条忽略**
   *      { 状态: null } 不产生任何条件
   *
   * 8) 老格式（{field, op, value} 组成的数组）照常可用
   * ============================================================ */

  /**
   * 把简写条件编译成服务端格式。
   * @param {*} where 用户写的条件（对象 / 数组 / 老格式数组）
   * @returns {Array} 服务端接受的 where 数组
   */
  static compileWhere(where) {
    if (where === undefined || where === null) return [];

    // 已经是老格式：[{field, op, value}, ...]
    if (Array.isArray(where) && where.length && _isLegacyRule(where[0])) {
      return where;
    }

    // 数组（顶层）：默认 AND —— 与「对象默认 AND」保持一致的直觉
    if (Array.isArray(where)) {
      return _asAnd(where.map((w) => DCLinkor.compileWhere(w)));
    }

    if (typeof where !== 'object') {
      throw new DCLinkorError(
        'where 必须是对象或数组',
        { code: 'BAD_WHERE' }
      );
    }

    return _compileObject(where);
  }

  /* ============================================================
   * 二、三个业务方法：查 / 存 / 删
   * ============================================================ */

  /**
   * 查：按条件分页取数。
   *
   * @param {string} entity 数据表接口名，如 'erp_银行日志'
   * @param {Object} [opts]
   * @param {Object|Array} [opts.where] 条件（简写，见下）
   * @param {string} [opts.orderBy]    '交易时间 DESC, id DESC'
   * @param {number} [opts.page]       页码，1 起
   * @param {number} [opts.pageSize]   每页条数，上限 500
   * @param {Array}  [opts.select]     只取这些列
   * @param {boolean}[opts.returnTotal]
   * @returns {Promise<{success:boolean,data:Array,total:number,page:number,pageSize:number}>}
   *
   * ── 条件写法（核心：对象 = AND，数组 = OR）──────────────
   *
   *   相等      { 状态: '待审' }
   *   比较      { 收入: { '>': 0 } }
   *   集合      { 分类: { in: ['转账', '取现'] } }
   *   模糊      { 账户名: { like: '医疗' } }        // 两端通配
   *             { 账户名: { likeLeft: '科技' } }   // 右端通配
   *   空值      { 备注: { notNull: true } } / { 备注: { null: true } }
   *   区间      { 日期: { between: ['2026-09-01','2026-09-30'] } }
   *
   *   同字段多值（内部 OR）
   *             { 账户名: { like: ['医疗', '科技'] } }
   *             { 状态: ['待审', '已审'] }          // 标量数组 = in 语义
   *
   *   跨字段 OR
   *             { $or: [ { 账户名: { like: '医疗' } },
   *                      { 备注:   { like: '医疗' } } ] }
   *
   *   任意嵌套
   *             { $or: [ { $and: [ {A:1}, {B:2} ] }, { C: 3 } ] }
   *
   *   忽略条件  value 写 null / undefined 即忽略该条件
   *             { 状态: null, 收入: { '>': 0 } }   // 只有 收入>0 生效
   *
   * ── 也支持老格式（照常可用）──────────────────────────
   *   [{ field:'状态', op:'=', value:'待审' }]
   *
   * @example
   *   // 9 月内收入大于 0、备注非空，账户名含「医疗」或「科技」
   *   const r = await dc.query('erp_银行日志', {
   *     where: {
   *       交易时间: { '>=': '2026-09-01', '<': '2026-10-01' },
   *       收入: { '>': 0 },
   *       备注: { notNull: true },
   *       $or: [
   *         { 对方账户名: { like: '医疗' } },
   *         { 对方账户名: { likeLeft: '科技' } },
   *       ],
   *     },
   *     orderBy: '交易时间 DESC',
   *     page: 1, pageSize: 50,
   *   });
   */
  async query(entity, opts = {}) {
    if (!entity) throw new DCLinkorError('query 缺少 entity', { code: 'BAD_ARGUMENT' });

    const body = {
      // 补上项目前缀：业务代码只写接口本名，切换项目时无需改调用点
      entity: this._qualify(entity),
      // 简写条件在这里编译成服务端格式
      where: DCLinkor.compileWhere(opts.where),
      orderBy: opts.orderBy || null,
      page: opts.page || null,
      pageSize: opts.pageSize || null,
      select: opts.select || null,
      returnTotal: opts.returnTotal !== undefined ? opts.returnTotal : true,
    };

    const payload = await this.request('/api/query', { method: 'POST', data: body });
    return this._assertSuccess(payload);
  }

  /**
   * 存：单条或批量写入。
   *
   * @param {string} entity 数据表接口名
   * @param {Object|Array} data 单条对象或对象数组（批量上限 1000）
   * @param {'新增'|'更新'|'新增或更新'} [primitive] 工作原语，默认 '新增'
   * @param {Object} [options]
   * @param {boolean} [options.throwOnPartial] 有失败项时是否抛异常，默认 false
   * @returns {Promise<{
   *   success:boolean, savedata:Array, errdata:Array,
   *   inserted:number, updated:number, skipped:number,
   *   total:number, saved:number, failed:number
   * }>}
   *
   * 注意：**部分成功不抛异常**。必须检查 errdata：
   *   errdata 每项形如 { index, data, code, message }
   *
   * @example
   *   const r = await dc.save('erp_银行日志', rows, '新增');
   *   if (r.errdata.length) {
   *     console.warn('有 ' + r.errdata.length + ' 条失败', r.errdata);
   *   }
   */
  async save(entity, data, primitive = '新增', options = {}) {
    if (!entity) throw new DCLinkorError('save 缺少 entity', { code: 'BAD_ARGUMENT' });
    if (!data) throw new DCLinkorError('save 缺少 data', { code: 'BAD_ARGUMENT' });

    const payload = await this.request('/api/save', {
      method: 'POST',
      data: { entity: this._qualify(entity), data, primitive },
    });

    if (options.throwOnPartial && payload && payload.failed) {
      throw new DCLinkorError(
        `保存有 ${payload.failed} 条失败，成功 ${payload.saved} 条`,
        { code: 'PARTIAL_FAILURE', response: payload }
      );
    }
    return payload;
  }

  /**
   * 删：按联合主键删除一条。
   *
   * @param {string} entity 数据表接口名
   * @param {any} key 单列主键给标量；联合主键给对象
   * @returns {Promise<{success:boolean, deleted:number}>}
   *
   * @example
   *   await dc.delete('erp_银行日志', 123);                       // 单列
   *   await dc.delete('erp_出库调拨_申请', { 单号: 'A001', 行号: 2 }); // 联合键
   */
  async delete(entity, key) {
    if (!entity) throw new DCLinkorError('delete 缺少 entity', { code: 'BAD_ARGUMENT' });
    if (key === undefined || key === null || key === '') {
      throw new DCLinkorError('delete 缺少 key', { code: 'BAD_ARGUMENT' });
    }

    // 后端约定：单列主键直接给标量；联合主键给 {列名:值, ...}
    const payload = await this.request('/api/delete', {
      method: 'POST',
      data: { entity: this._qualify(entity), key },
    });
    return this._assertSuccess(payload);
  }

  /* ============================================================
   * 三、便捷方法（基于三个基础方法）
   * ============================================================ */

  /**
   * 取一条：查不到返回 null。
   * @example const row = await dc.findOne('erp_银行日志', [条件]);
   */
  async findOne(entity, where = [], opts = {}) {
    const r = await this.query(entity, { ...opts, where, page: 1, pageSize: 1 });
    return r.data && r.data.length ? r.data[0] : null;
  }

  /** 计数：只取总数，不拉数据 */
  async count(entity, where = []) {
    const r = await this.query(entity, { where, page: 1, pageSize: 1, select: [] });
    return r.total || 0;
  }

  /** 自动翻页取全部（注意数据量大时慎用，可用 maxPages 限制） */
  async queryAll(entity, opts = {}, maxPages = 50) {
    const out = [];
    let page = 1;
    for (;;) {
      const r = await this.query(entity, { ...opts, page, pageSize: opts.pageSize || 500 });
      const rows = r.data || [];
      out.push(...rows);
      if (rows.length === 0 || page >= (r.pageSize ? Math.ceil(r.total / r.pageSize) : 1)) break;
      if (page >= maxPages) break;
      page += 1;
    }
    return out;
  }

  /** 健康检查：排除配置错误导致的「看起来没反应」 */
  async health() {
    return this.request('/api/health', { method: 'GET' });
  }
}

/* 同时支持浏览器全局与 CommonJS/ESM 引用 */
if (typeof module !== 'undefined' && module.exports) {
  module.exports = { DCLinkor, DCLinkorError };
}
if (typeof window !== 'undefined') {
  window.DCLinkor = DCLinkor;
  window.DCLinkorError = DCLinkorError;

  /* ============================================================================
   * 项目级单例：页面直接使用 window.dc，不必自己 new。
   * 项目名与服务地址取自本文件顶部的配置区。
   * ========================================================================== */
  window.dc = new DCLinkor({
    baseURL: window.DC_BASE_URL,
    projectName: window.DC_PROJECT_NAME,
  });
}
