/**
 * sql-console.js —— SQL 控制台
 *
 * 三件事：
 *   1. 自然语言 → SQL（本地千问，只生成不执行）
 *   2. 脚本执行（需目标连接勾选「允许执行 SQL」）
 *   3. Tab 补全：SQL 关键字 + 表名 / 视图名 + 列名
 *
 * 补全的触发：输入一个词后按 Tab（或输入时自动弹出候选）。
 * 候选来源 = SQL 关键字常量 + 后端 /admin/api/sql/catalog 返回的库结构。
 */
(function () {
  'use strict';

  // SQL 常用关键字（补全用）。按「子句 / 函数 / 类型」分组，便于阅读与扩展。
  var KEYWORDS = [
    // 子句
    'SELECT', 'FROM', 'WHERE', 'GROUP BY', 'ORDER BY', 'HAVING', 'LIMIT', 'OFFSET',
    'JOIN', 'LEFT JOIN', 'RIGHT JOIN', 'INNER JOIN', 'OUTER JOIN', 'FULL JOIN',
    'ON', 'AS', 'AND', 'OR', 'NOT', 'IN', 'EXISTS', 'BETWEEN', 'LIKE', 'IS NULL',
    'IS NOT NULL', 'DISTINCT', 'TOP', 'UNION', 'UNION ALL', 'INSERT', 'INTO',
    'VALUES', 'UPDATE', 'SET', 'DELETE', 'CREATE', 'ALTER', 'DROP', 'TABLE',
    'VIEW', 'INDEX', 'WITH', 'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'ASC', 'DESC',
    // 聚合与函数
    'COUNT', 'SUM', 'AVG', 'MAX', 'MIN', 'ROUND', 'CAST', 'COALESCE', 'ISNULL',
    'NULLIF', 'CONVERT', 'CONCAT', 'SUBSTRING', 'LEN', 'TRIM', 'UPPER', 'LOWER',
    'DATEADD', 'DATEDIFF', 'DATEPART', 'YEAR', 'MONTH', 'DAY', 'NOW', 'GETDATE',
    // 关键字
    'PRIMARY KEY', 'FOREIGN KEY', 'UNIQUE', 'DEFAULT', 'NULL'
  ];

  var dc = null;                  // 延迟创建，等拿到连接名
  // objects：表与视图；routines：存储过程与函数（名字 + 参数，不含定义正文）
  var CATALOG = { objects: [], routines: [] };
  // 用户勾选/写过说明的表：{ 表短名: {pinned, note} }
  var NOTES = {};
  var CONNECTIONS = [];

  var el = {};
  var EL_IDS = ['sel-conn', 'btn-refresh-catalog', 'exec-flag', 'chk-allow-execute',
   'exec-warn', 'inp-question', 'btn-generate', 'ai-hint', 'obj-tree', 'sql-editor',
   'btn-run', 'btn-clear-sql', 'run-hint', 'sql-result',
   'ac-box-editor', 'ac-box-q', 'code-layer', 'editor-wrap'];

  /** 收集元素引用。延后到 DOM 就绪时调用，避免脚本先于元素加载时拿到 null。 */
  function collectElements() {
    EL_IDS.forEach(function (id) { el[id] = document.getElementById(id); });
  }
  collectElements();

  /** 补全提示框跟着哪个输入框走（两个输入框各一个，互不干扰） */
  var AC_BOX_OF = {};   // input 元素 → 提示框元素
  function acBoxFor(input) { return AC_BOX_OF[input.id] || null; }

  function esc(s) {
    return String(s === null || s === undefined ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function currentConn() {
    return el['sel-conn'].value || '';
  }

  /* ---------------- 连接列表 ---------------- */

  async function loadConnections() {
    var sel = el['sel-conn'];
    if (!sel) return;
    sel.innerHTML = '<option value="">加载中…</option>';
    try {
      var res = await DC.api('/admin/api/connection/list');
      CONNECTIONS = res.items || [];
      if (!CONNECTIONS.length) {
        // 空列表也要给明确提示，否则下拉看着像坏了
        sel.innerHTML = '<option value="">（尚未配置连接）</option>';
        el['obj-tree'].innerHTML =
          '<div class="muted">还没有数据库连接，请先到「数据库连接」页添加。</div>';
        return;
      }
      sel.innerHTML = CONNECTIONS.map(function (c) {
        var extra = c.is_default ? '（默认）' : '';
        return '<option value="' + esc(c.name) + '">' + esc(c.name) + extra + '</option>';
      }).join('');
      // 选中默认连接；没有默认就选第一个（不能留空，否则后续接口全部无连接）
      var wanted = res['default'] || '';
      var exists = CONNECTIONS.some(function (c) { return c.name === wanted; });
      sel.value = exists ? wanted : CONNECTIONS[0].name;

      updateExecFlag();
      await loadCatalog();
    } catch (e) {
      sel.innerHTML = '<option value="">（连接加载失败）</option>';
      el['obj-tree'].innerHTML =
        '<div class="muted">连接加载失败：' + esc(e.message || '') + '</div>';
      DC.toast('连接列表加载失败：' + (e.message || ''), 'error');
    }
  }

  /** 根据当前连接的 allow_execute 刷新勾选框、状态标签与执行按钮 */
  function updateExecFlag() {
    var c = CONNECTIONS.filter(function (x) { return x.name === currentConn(); })[0];
    var on = !!(c && (c.allow_execute === 1 || c.allow_execute === true));
    if (el['chk-allow-execute']) el['chk-allow-execute'].checked = on;
    if (el['exec-warn']) el['exec-warn'].hidden = !on;
    if (el['exec-flag']) {
      el['exec-flag'].className = 'tag ' + (on ? 'tag--ok' : 'tag--off');
      el['exec-flag'].textContent = on ? '允许执行' : '仅只读';
    }
    if (el['btn-run']) el['btn-run'].disabled = !on;
    if (el['run-hint']) {
      el['run-hint'].textContent = on ? '' :
        '该连接未开启「允许执行 SQL」，请勾选左侧的复选框。';
    }
  }

  /** 勾选/取消「允许执行 SQL」→ 调后端保存，并同步本地状态 */
  async function toggleAllowExecute(allow) {
    var conn = currentConn();
    if (!conn) return;
    var chk = el['chk-allow-execute'];
    if (chk) chk.disabled = true;
    try {
      var res = await DC.api(
        '/admin/api/connection/' + encodeURIComponent(conn) +
          '/allow-execute?allow=' + (allow ? 'true' : 'false'),
        { method: 'POST' }
      );
      // 更新本地缓存，避免刷新页面后状态不一致
      CONNECTIONS.forEach(function (c) {
        if (c.name === conn) c.allow_execute = res.allow_execute ? 1 : 0;
      });
      DC.toast(res.message || '已更新', 'ok');
    } catch (e) {
      // 失败要回滚勾选状态，不能让界面显示"已开启"实则没开
      if (chk) chk.checked = !allow;
      DC.toast(e.message || '设置失败', 'error');
    } finally {
      if (chk) chk.disabled = false;
      updateExecFlag();
    }
  }

  /* ---------------- 库结构 ---------------- */

  async function loadCatalog() {
    var conn = currentConn();
    if (!conn) return;
    el['obj-tree'].innerHTML = '<div class="muted">加载中…</div>';
    try {
      var res = await DC.api(
        '/admin/api/sql/catalog?connection=' + encodeURIComponent(conn)
      );
      // routines：库里的存储过程与函数（后端一并返回）
      CATALOG = res || { objects: [], routines: [] };
      // 先读回已保存的勾选与说明，再渲染（否则勾选状态会丢）
      await loadTableNotes();
      renderTree();
    } catch (e) {
      el['obj-tree'].innerHTML =
        '<div class="muted">' + esc(e.message || '加载失败') + '</div>';
    }
  }

  /**
   * 表/视图面板。
   *
   * 不做「点击插入脚本框」——补全（Tab）已经能插入表名，再给一个点击插入只会误触。
   * 这里改成两件真正有用的事：
   *   ① 勾选常用表（优先参与自然语言取数时的表选择）；
   *   ② 给表写说明（AI 可先生成，再由用户修改）。
   */
  /* ---------------- 左侧对象列表：全部 / 表 / 视图 / 函数 / 存储过程 ---------------- */

  // 当前 tab：'all' | 'table' | 'view' | 'function' | 'procedure'
  // 初始值必须与模板里标了 active 的按钮一致，否则首屏显示错的内容
  // （实测：模板激活「全部」，这里写 'table'，首次只显示 122 张表）。
  var OBJ_TAB = 'all';
  var OBJ_FILTER = '';       // 名称搜索关键字

  (function initObjTabs() {
    var box = document.getElementById('obj-tabs');
    if (!box) return;
    box.querySelectorAll('.obj-tab').forEach(function (btn) {
      btn.addEventListener('click', function () {
        OBJ_TAB = btn.dataset.kind;
        box.querySelectorAll('.obj-tab').forEach(function (b) {
          b.classList.toggle('active', b.dataset.kind === OBJ_TAB);
        });
        renderTree();
      });
    });
    var filter = document.getElementById('obj-filter');
    if (filter) {
      filter.addEventListener('input', function () {
        OBJ_FILTER = this.value.trim().toLowerCase();
        renderTree();
      });
    }
  })();

  /** 当前 tab 下要显示的对象（已过滤） */
  function visibleObjects() {
    // 函数 / 存储过程是另一份数据（CATALOG.routines），不是表。
    // 两者分开成两个 tab：函数多用在内联表达式里（可出现在 SELECT 中），
    // 存储过程要 EXEC 调用，用途和写法都不同，混在一起反而难找。
    if (OBJ_TAB === 'function' || OBJ_TAB === 'procedure') {
      return (CATALOG.routines || []).filter(function (r) {
        var isProc = r.kind === 'procedure';
        if (OBJ_TAB === 'procedure' ? !isProc : isProc) return false;
        if (!OBJ_FILTER) return true;
        return String(r.name || '').toLowerCase().indexOf(OBJ_FILTER) >= 0;
      });
    }
    // 「全部」= 表 + 视图（函数/存储过程各有独立 tab，不混进来）
    var list = (CATALOG.objects || []).filter(function (o) {
      var isView = o.kind === 'view';
      if (OBJ_TAB === 'view' && !isView) return false;
      if (OBJ_TAB === 'table' && isView) return false;
      if (OBJ_FILTER && shortName(o.name).toLowerCase().indexOf(OBJ_FILTER) < 0) {
        return false;
      }
      return true;
    });
    return list;
  }

  /** 更新各 tab 上的数量徽标 */
  function updateObjTabCounts() {
    var objects = CATALOG.objects || [];
    var routines = CATALOG.routines || [];
    var tables = objects.filter(function (o) { return o.kind !== 'view'; }).length;
    var views = objects.length - tables;
    var funcs = routines.filter(function (r) { return r.kind !== 'procedure'; }).length;
    var procs = routines.length - funcs;
    var set = function (id, n) {
      var el2 = document.getElementById(id);
      if (el2) el2.textContent = String(n);
    };
    set('cnt-table', tables);
    set('cnt-view', views);
    set('cnt-function', funcs);
    set('cnt-procedure', procs);
    // 「全部」只算表 + 视图（与 all tab 的显示范围一致）
    set('cnt-all', objects.length);
  }

  /**
   * 渲染函数 / 存储过程列表。
   *
   * 与表一样的交互：勾选（优先给 AI 看）+ ✎ 写说明（告诉 AI 什么时候该用它）。
   * 区别：它们的说明**不参与定表**——函数不能 FROM，混进"该查哪张表"会选错。
   * 点击 ✎ 旁的名称仍可展开参数，便于照着手写调用。
   */
  function renderRoutineTree() {
    var list = visibleObjects();
    var kindLabel = OBJ_TAB === 'procedure' ? '存储过程' : '函数';
    if (!list.length) {
      var empty = OBJ_FILTER
        ? '没有匹配「' + esc(OBJ_FILTER) + '」的' + kindLabel
        : '该库没有' + kindLabel;
      el['obj-tree'].innerHTML = '<div class="muted">' + empty + '</div>';
      return;
    }

    var notes = NOTES;   // 与表共用同一份标注（按名字索引）

    el['obj-tree'].innerHTML = list.map(function (r, i) {
      var meta = notes[r.name] || {};
      var checked = meta.pinned ? ' checked' : '';
      var hasNote = (meta.note || '').trim() ? ' has-note' : '';
      var params = (r.params || []).map(function (p) {
        return (p.name ? p.name + ' ' : '') + (p.type || '');
      }).join('，');
      var tableFlag = r.returns === 'table'
        ? '<span class="ac-kind" style="margin-left:4px">返回表</span>' : '';
      return (
        '<div class="obj-row' + hasNote + '" data-routine="' + i + '">' +
        '<input type="checkbox" class="obj-pin" data-rpin="' + esc(r.name) + '"' + checked +
        ' title="勾选：优先展示给 AI">' +
        '<span class="obj-main" title="展开/收起参数">' +
        '<span class="ac-name">' + esc(r.name) + '</span>' + tableFlag +
        ((meta.note || '').trim()
          ? '<span class="obj-note-mini">' + esc(meta.note.slice(0, 20)) +
            (meta.note.length > 20 ? '…' : '') + '</span>'
          : '') +
        '</span>' +
        '<button type="button" class="obj-edit" data-rinsert="' + i +
        '" title="插入到脚本框">⌨</button>' +
        '<button type="button" class="obj-edit" data-rnote="' + esc(r.name) +
        '" title="编辑说明">✎</button>' +
        '</div>' +
        '<div class="obj-cols" data-rparams="' + i + '" hidden>' +
        (params ? esc(params) : '（无参数）') +
        '</div>'
      );
    }).join('');

    // 勾选：优先给 AI 看
    el['obj-tree'].querySelectorAll('[data-rpin]').forEach(function (box) {
      box.addEventListener('change', function () {
        var name = box.dataset.rpin;
        saveTableNote(name, box.checked, (NOTES[name] || {}).note || '', 'routine');
      });
    });
    // 点名称 = 展开/收起参数
    el['obj-tree'].querySelectorAll('[data-routine] .obj-main').forEach(function (node) {
      node.addEventListener('click', function () {
        var row = node.closest('[data-routine]');
        var p = el['obj-tree'].querySelector(
          '[data-rparams="' + row.dataset.routine + '"]');
        if (p) p.hidden = !p.hidden;
      });
    });
    // ⌨ = 把名字插入脚本框
    el['obj-tree'].querySelectorAll('[data-rinsert]').forEach(function (btn) {
      btn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        var r = list[Number(btn.dataset.rinsert)];
        if (r) insertIntoEditor(r.name + '(');
      });
    });
    // ✎ = 编辑说明
    el['obj-tree'].querySelectorAll('[data-rnote]').forEach(function (btn) {
      btn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        openNoteEditor(btn.dataset.rnote, 'routine');
      });
    });
  }

  /** 在脚本框光标处插入文本（函数名补全用） */
  function insertIntoEditor(text) {
    var ta = el['sql-editor'];
    if (!ta) return;
    var start = ta.selectionStart || 0;
    var end = ta.selectionEnd || 0;
    var val = ta.value || '';
    ta.value = val.slice(0, start) + text + val.slice(end);
    var pos = start + text.length;
    ta.setSelectionRange(pos, pos);
    ta.focus();
    if (typeof highlightSql === 'function') highlightSql();
  }

  function renderTree() {
    updateObjTabCounts();

    // 函数 / 存储过程：只展示名字、参数、是否返回表。
    // **不提供勾选与说明编辑**——它们不是数据表，不参与"定表"；
    // 提供给 AI 的那份清单由后端统一带上（见 build_schema_text 的 routines）。
    if (OBJ_TAB === 'function' || OBJ_TAB === 'procedure') {
      renderRoutineTree();
      return;
    }

    var list = visibleObjects();
    if (!list.length) {
      var empty = OBJ_FILTER
        ? '没有匹配「' + esc(OBJ_FILTER) + '」的' + (OBJ_TAB === 'view' ? '视图' : '表')
        : (OBJ_TAB === 'view' ? '该库没有视图' : '该库没有表');
      el['obj-tree'].innerHTML = '<div class="muted">' + empty + '</div>';
      return;
    }

    var pinned = NOTES;   // { 表短名: {pinned, note} }

    el['obj-tree'].innerHTML = list.map(function (o, i) {
      // 「全部」标签里用徽标区分表/视图；单个标签下徽标可以省略
      var isView = o.kind === 'view';
      var badgeHtml = OBJ_TAB === 'all'
        ? '<span class="ac-kind">' + (isView ? '视图' : '表') + '</span>' : '';
      var short = shortName(o.name);
      var meta = pinned[short] || {};
      var checked = meta.pinned ? ' checked' : '';
      var hasNote = (meta.note || '').trim() ? ' has-note' : '';
      return (
        '<div class="obj-row' + hasNote + '" data-obj="' + i + '">' +
        '<input type="checkbox" class="obj-pin" data-pin="' + esc(short) + '"' + checked +
        ' title="勾选：自然语言取数时优先使用这张表">' +
        '<span class="obj-main" data-expand="' + i + '" title="展开/收起列">' +
        badgeHtml +
        '<span class="ac-name">' + esc(short) + '</span>' +
        ((meta.note || '').trim()
          ? '<span class="obj-note-mini">' + esc(meta.note.slice(0, 24)) +
            (meta.note.length > 24 ? '…' : '') + '</span>'
          : '') +
        '</span>' +
        '<button type="button" class="obj-edit" data-edit="' + esc(short) +
        '" title="编辑说明">✎</button>' +
        '</div>' +
        '<div class="obj-cols" data-cols="' + i + '" hidden>' +
        (o.columns || []).map(function (c) { return esc(c); }).join(' · ') +
        '</div>'
      );
    }).join('');

    // 勾选常用表
    el['obj-tree'].querySelectorAll('[data-pin]').forEach(function (box) {
      box.addEventListener('change', function () {
        saveTableNote(box.dataset.pin, box.checked, (NOTES[box.dataset.pin] || {}).note || '');
      });
    });
    // 展开/收起列（点表名，不再插入脚本框）
    el['obj-tree'].querySelectorAll('[data-expand]').forEach(function (node) {
      node.addEventListener('click', function () {
        var cols = el['obj-tree'].querySelector('[data-cols="' + node.dataset.expand + '"]');
        if (cols) cols.hidden = !cols.hidden;
      });
    });
    // 编辑说明
    el['obj-tree'].querySelectorAll('[data-edit]').forEach(function (btn) {
      btn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        openNoteEditor(btn.dataset.edit);
      });
    });
  }

  /**
   * 打开说明编辑器：面板内嵌一个输入框 + AI 生成按钮，编辑后保存。
   *
   * @param kind  'table'（默认）或 'routine'（函数/存储过程）。
   *              函数/存储过程的说明不参与定表，只告诉 AI 什么时候该调用，
   *              所以占位文字也不同。
   */
  function openNoteEditor(table, kind) {
    kind = kind === 'routine' ? 'routine' : 'table';
    var meta = NOTES[table] || {};
    var box = el['obj-tree'].querySelector('[data-note-editor="' + table + '"]');
    if (box) {
      // 已展开 → 收起
      box.remove();
      return;
    }

    var isRoutine = kind === 'routine';
    var wrap = document.createElement('div');
    wrap.className = 'note-editor';
    wrap.dataset.noteEditor = table;
    wrap.innerHTML =
      '<textarea rows="2" placeholder="' +
      (isRoutine
        ? '这个函数/存储过程做什么？什么时候该调用？（会告诉 AI）'
        : '这张表装什么数据？典型用途？（可点 ✨ 让 AI 先写）') + '">' +
      esc(meta.note || '') + '</textarea>' +
      '<div class="note-actions">' +
      (isRoutine ? ''
        : '<button type="button" class="btn btn-sm" data-ai="1">✨ AI 生成</button>') +
      '<button type="button" class="btn btn-sm btn--primary" data-save="1">保存</button>' +
      '<span class="muted note-status"></span>' +
      '</div>';

    // 挂在对应行下面：表的按钮是 data-edit，函数的是 data-rnote
    var anchor = null;
    el['obj-tree'].querySelectorAll('[data-edit],[data-rnote]').forEach(function (b) {
      var name = b.dataset.edit || b.dataset.rnote;
      if (name === table) anchor = b.closest('.obj-row');
    });
    if (anchor && anchor.parentNode) anchor.parentNode.insertBefore(wrap, anchor.nextSibling);
    else el['obj-tree'].appendChild(wrap);

    var ta = wrap.querySelector('textarea');
    var status = wrap.querySelector('.note-status');
    ta.focus();

    // AI 生成说明只对表开放（函数/存储过程的用途要看实现，模型猜不准）
    var aiBtn = wrap.querySelector('[data-ai]');
    if (aiBtn) aiBtn.addEventListener('click', async function () {
      var btn = this;
      btn.disabled = true;
      if (status) status.textContent = 'AI 生成中…';
      try {
        var res = await DC.api(
          '/admin/api/table-notes/suggest?table=' + encodeURIComponent(table) +
            '&connection=' + encodeURIComponent(currentConn()),
          { method: 'POST' }
        );
        ta.value = res.note || '';
        if (status) status.textContent = '已生成，可修改后保存';
      } catch (e) {
        if (status) status.textContent = e.message || '生成失败';
      } finally {
        btn.disabled = false;
      }
    });

    wrap.querySelector('[data-save]').addEventListener('click', function () {
      saveTableNote(
        table,
        !!(NOTES[table] || {}).pinned,
        (ta.value || '').trim(),
        kind
      );
    });
  }

  /** 保存收藏/说明（kind='routine' 时是函数/存储过程） */
  async function saveTableNote(table, pinned, note, kind) {
    try {
      await DC.api(
        '/admin/api/table-notes?connection=' + encodeURIComponent(currentConn()),
        {
          method: 'POST',
          body: { table: table, pinned: pinned, note: note, kind: kind || 'table' },
        }
      );
      var entry = NOTES[table] || {};
      entry.pinned = pinned;
      entry.note = note;
      if (!pinned && !note) delete NOTES[table];
      else NOTES[table] = entry;
      renderTree();
      DC.toast('已保存', 'ok');
    } catch (e) {
      DC.toast(e.message || '保存失败', 'error');
    }
  }

  /** 读回该连接下已收藏/已有说明的表 */
  async function loadTableNotes() {
    var conn = currentConn();
    NOTES = {};
    if (!conn) return;
    try {
      var res = await DC.api(
        '/admin/api/table-notes?connection=' + encodeURIComponent(conn)
      );
      (res.items || []).forEach(function (it) {
        NOTES[shortName(it.table_name)] = {
          pinned: !!it.pinned,
          note: it.note || '',
        };
      });
    } catch (e) {
      // 读失败不阻断页面，只是没有已保存的勾选
    }
  }

  /* ---------------- 脚本框：补全 ---------------- */

  // 注：原来的 insertText（点表名插入脚本框）已移除——
  // Tab 补全已经能插入表名，再留一个点击插入只会误触。

  /** 找出文本里已经提到的表 / 视图（返回对象列表）。
   *
   * 用「表名出现在文本里」判断，表名与全名都认：
   *   `公司内部管理.银行日志` → 文本里写「银行日志」或「公司内部管理.银行日志」都算命中。
   * 这样列补全就能跟着用户提到的表走，而不是把全库列名一股脑列出来。
   */
  function mentionedObjects(text) {
    var lower = String(text || '').toLowerCase();
    if (!lower) return [];
    return (CATALOG.objects || []).filter(function (o) {
      var full = String(o.name || '').toLowerCase();
      var short = shortName(o.name || '').toLowerCase();
      return (short && lower.indexOf(short) >= 0) || (full && lower.indexOf(full) >= 0);
    });
  }

  /**
   * 生成候选。
   *
   * @param {string} prefix  光标前的当前词
   * @param {string} mode    'sql' | 'nl'
   * @param {string} context 输入框全文，用来判断"提到了哪些表"
   *
   * 规则：
   * - 表名 / 视图名：只推**一种**写法（短名），避免「银行日志视图」和
   *   「dbo.银行日志视图」这种重复候选；需要全名时用户自己敲库名/架构名即可。
   * - 列名：只在「已被提到的表」下出现。没提任何表时不列列名——
   *   否则 80 张表的列会把候选刷成几百条，等于没用。
   * - 匹配用 **contains**（不只是开头），因为中文描述里关键词常出现在词中间。
   */
  function buildCandidates(prefix, mode, context) {
    var p = (prefix || '').toLowerCase();
    var ctx = String(context || '');
    var probe = ctx + ' ' + (prefix || '');
    var mentioned = mentionedObjects(probe);

    var out = [];
    var seen = {};
    function push(name, kind, hint, fromTable) {
      if (!name) return;
      var key = kind + '|' + name;
      if (seen[key]) return;
      if (p && String(name).toLowerCase().indexOf(p) < 0) return;
      seen[key] = 1;
      out.push({ name: name, kind: kind, hint: hint || '', fromTable: fromTable || '' });
    }

    // 1) 表 / 视图名：只推短名一种写法
    (CATALOG.objects || []).forEach(function (o) {
      var kind = o.kind === 'view' ? 'view' : 'table';
      push(shortName(o.name), kind, '', '');
    });

    // 2) 列名：只取「已被提到的表」的列
    mentioned.forEach(function (o) {
      var short = shortName(o.name);
      (o.columns || []).forEach(function (c) { push(c, 'col', short, short); });
    });

    // 3) SQL 关键字（自然语言框不需要）
    if (mode !== 'nl') {
      KEYWORDS.forEach(function (k) { push(k, 'kw', ''); });
    }

    if (p) {
      out.sort(function (a, b) {
        var ia = a.name.toLowerCase().indexOf(p);
        var ib = b.name.toLowerCase().indexOf(p);
        if (ia !== ib) return ia - ib;
        var ra = { col: 0, table: 1, view: 1, kw: 2 }[a.kind] || 9;
        var rb = { col: 0, table: 1, view: 1, kw: 2 }[b.kind] || 9;
        if (ra !== rb) return ra - rb;
        return a.name.length - b.name.length;
      });
    } else {
      out.sort(function (a, b) {
        var rank = { col: 0, table: 1, view: 1, kw: 2 };
        return (rank[a.kind] || 9) - (rank[b.kind] || 9);
      });
    }
    return out.slice(0, 80);
  }

  /** 取纯表名：一律只保留最后一段。
   *
   * `公司内部管理.银行日志`   → `银行日志`
   * `公司内部管理.dbo.表`     → `表`
   *
   * 补全候选只推这一种写法，避免出现「银行日志」和「dbo.银行日志」两条重复候选。
   * 少数同名跨 schema 的表会重名，但 SAME 场景下由后端限定连接与默认 schema，
   * 实际几乎不会冲突；真需要限定名时用户自己敲前缀即可。
   */
  function shortName(full) {
    var text = String(full || '');
    if (text.indexOf('.') < 0) return text;
    var parts = text.split('.').filter(Boolean);
    return parts[parts.length - 1] || text;
  }

  /* ---------------- Cisco 风格补全状态（两个输入框共用） ---------------- */

  // target=当前输入框，token=匹配用的前缀，
  // insertStart/span=上一次插入的区间（Tab 循环时据此原地替换，不按光标重算）
  var AC = {
    items: [], index: 0, target: null,
    token: null, insertStart: 0, span: 0
  };

  /**
   * 取「补全用的前缀」。
   *
   * 自然语言里表名前面往往粘着中文动词（「查询出库」「我要看银行日志」），
   * 若把整串当一个词去匹配表名，永远匹配不上。
   * 这里同时返回两级：
   *   - tail：光标前的连续"标识符字符"（含中文），作为首选匹配前缀；
   *   - 若 tail 一个候选都没有，再退化为「包含匹配」：
   *     取 tail 的**后缀切片**去匹配（如「查询出库」→ 试「出库」）。
   */
  function prefixAt(input) {
    var pos = input.selectionStart;
    var value = input.value;
    var start = pos;
    while (start > 0 && /[A-Za-z0-9_.\u4e00-\u9fa5]/.test(value[start - 1])) start--;
    return { start: start, end: pos, word: value.slice(start, pos) };
  }

  /**
   * 在 tail 中找一个「能匹配到候选」的子串。
   *
   * 思路：从整段开始，逐步砍掉最前面的字符去试。
   *   「查询出库」→ 试「查询出库」「询出库」「出库」→「出库」命中。
   * 命中即停止，返回 { token, wordStart }。
   */
  function resolveToken(input, mode) {
    var w = prefixAt(input);
    var tail = w.word;
    if (!tail) return { token: '', wordStart: w.start, word: '' };

    // 1) 整段直接能匹配 → 用它
    if (buildCandidates(tail, mode, input.value).length) {
      return { token: tail, wordStart: w.start, word: w.word };
    }
    // 2) 逐级砍前缀，用后缀切片试
    for (var i = 1; i < tail.length; i++) {
      var slice = tail.slice(i);
      if (slice.length < 1) break;
      if (buildCandidates(slice, mode, input.value).length) {
        return { token: slice, wordStart: w.start + i, word: w.word };
      }
    }
    return { token: tail, wordStart: w.start, word: w.word };
  }

  /* ---------------- Cisco 风格补全（原地补全，不弹菜单） ----------------
   *
   * 交互（与思科路由器/交换机的 Tab 补全一致）：
   *   输入前缀 → 按 Tab  → 补成第一个候选；
   *   再按 Tab           → 原地切换到下一个候选（替换刚补上的那一段）；
   *   按任意其它键或移动光标 → 收敛当前候选，退出循环。
   * 状态栏（ac-box）只显示"当前补的是什么 / 共几个"，不再列出菜单。
   */

  function hideAC() {
    var box = AC.target ? acBoxFor(AC.target) : null;
    if (box) box.hidden = true;
    // 兜底：两个框都收起来
    ['ac-box-editor', 'ac-box-q'].forEach(function (k) {
      if (el[k]) el[k].hidden = true;
    });
    AC.items = [];
    AC.index = 0;
    AC.target = null;
    AC.token = null;
    AC.insertStart = 0;
    AC.span = 0;
  }

  /**
   * 把 [from, to) 这一段替换成 candidate，并把光标放到替换后末尾。
   *
   * 只在调用方明确给出区间时使用区间替换；循环切换时用 AC.insertStart/AC.span
   * 这两个「上一次插入」记录的区间，绝不按光标位置重新推算——
   * 之前就是按光标算区间，导致 Tab 循环时越插越乱。
   */
  function replaceSpan(input, from, to, candidate) {
    var value = input.value;
    var safeFrom = Math.max(0, Math.min(from, value.length));
    var safeTo = Math.max(safeFrom, Math.min(to, value.length));
    input.value = value.slice(0, safeFrom) + candidate + value.slice(safeTo);
    var caret = safeFrom + candidate.length;
    input.setSelectionRange(caret, caret);

    // 程序化赋值**不会**触发 input 事件，底下的高亮层不会自动重绘。
    // 而 textarea 文字是透明的（靠高亮层显示），不刷新就会"看起来没补上"。
    highlightSql();
  }

  /** Tab：首次补全 or 循环到下一个候选 */
  function completeNext(input, mode) {
    // 判断"是否正在循环"只看内部状态，不看提示框是否可见——
    // 提示框可能因失焦/重绘被隐藏，但补全循环不该因此中断。
    if (AC.target === input && AC.items.length && AC.span > 0) {
      AC.index = (AC.index + 1) % AC.items.length;
      var nextItem = AC.items[AC.index];
      replaceSpan(input, AC.insertStart, AC.insertStart + AC.span, nextItem.name);
      AC.span = nextItem.name.length;
      showStatus(input, nextItem, AC.index, AC.items.length);
      return true;
    }

    var resolved = resolveToken(input, mode);

    // 光标前面没有可补全的词（如刚敲完空格、或在行首按 Tab）：
    // 不补全。否则会拿空前缀去匹配，把第一个候选（可能是完全无关的表名）
    // 硬塞进去——实测就出现过「公司 」+Tab 变成「公司 AiPrompts」。
    if (!resolved.token) {
      AC.items = [];
      AC.span = 0;
      AC.target = null;
      var emptyBox = acBoxFor(input);
      if (emptyBox) {
        emptyBox.hidden = false;
        emptyBox.textContent = '请输入要补全的字符';
        emptyBox.className = 'ac-status muted';
        positionStatus(input);
      }
      return false;
    }

    var items = buildCandidates(resolved.token, mode, input.value);
    if (!items.length) {
      // 没有候选：清掉循环状态，避免下次 Tab 误判为"还在循环"
      AC.target = input;
      AC.items = [];
      AC.span = 0;
      var box = acBoxFor(input);
      if (box) {
        box.hidden = false;
        box.textContent = '没有匹配项';
        box.className = 'ac-status muted';
        positionStatus(input);
      }
      return false;
    }

    AC.items = items;
    AC.index = 0;
    AC.target = input;
    AC.token = resolved.token;
    // 被替换的是「匹配到的那个前缀」（如「查询出库」里的「出库」）
    AC.insertStart = resolved.wordStart;
    AC.span = resolved.token.length;
    var first = items[0];
    replaceSpan(input, AC.insertStart, AC.insertStart + AC.span, first.name);
    AC.span = first.name.length;
    showStatus(input, first, 0, items.length);
    return true;
  }

  var KIND_LABEL = { kw: '关键字', table: '表', view: '视图', col: '列' };

  function showStatus(input, item, index, total) {
    var box = acBoxFor(input);
    if (!box) return;
    box.className = 'ac-status';
    box.innerHTML =
      '<b>' + esc(item.name) + '</b>' +
      '<span class="muted"> · ' + (KIND_LABEL[item.kind] || '') +
      (item.hint ? '（' + esc(item.hint) + '）' : '') + '</span>' +
      '<span class="ac-count">' + (index + 1) + '/' + total + '  Tab 切换</span>';
    box.hidden = false;
    positionStatus(input);
  }

  /** 提示框紧贴**对应输入框**下方（AI 框与 SQL 框各一个，互不串位） */
  function positionStatus(input) {
    var box = acBoxFor(input);
    if (!box) return;
    var rect = input.getBoundingClientRect();
    var host = input.offsetParent || document.body;
    var hostRect = host.getBoundingClientRect();
    box.style.left = Math.max(0, rect.left - hostRect.left) + 'px';
    box.style.top = (rect.bottom - hostRect.top + 2) + 'px';
    box.style.minWidth = Math.min(Math.max(240, rect.width), 720) + 'px';
  }

  /**
   * 给输入框挂上 Cisco 风格补全。
   *
   * @param {object} opts
   *   mode        'sql' | 'nl'
   *   boxId       对应提示框的元素 id
   *   onEnter     Enter（无补全候选时）要做什么 —— AI 框用于发送
   *   onCtrlEnter Ctrl+Enter 要做什么 —— SQL 框用于执行；AI 框用于换行
   *   enterNewline true 表示 Enter 换行（AI 框配合 onCtrlEnter 提交时用不到）
   */
  function attachAutocomplete(input, opts) {
    if (!input) {
      // 元素没找到时明确报错，避免"绑定了但没生效"这种静默失败
      console.error('[sql-console] 补全绑定失败：输入框不存在', opts && opts.boxId);
      return;
    }
    var mode = opts.mode || 'sql';
    var box = document.getElementById(opts.boxId);
    if (box) AC_BOX_OF[input.id] = box;

    // 用**捕获阶段**监听：某些浏览器/扩展会在冒泡前处理 Tab，
    // 放在捕获阶段 + stopPropagation 才能确保 Tab 一定被我们接管。
    input.addEventListener('keydown', function (ev) {
      var ctrl = ev.ctrlKey || ev.metaKey;

      // Tab：补全 / 循环。必须拦截，否则浏览器会把焦点移走或在框内插入制表符。
      if (ev.key === 'Tab' || ev.keyCode === 9) {
        ev.preventDefault();
        ev.stopPropagation();
        completeNext(input, mode);
        return;
      }

      // 有补全循环在进行时，Enter 先用于采纳候选
      var active = box && !box.hidden && AC.target === input && AC.items.length;
      if (active && ev.key === 'Enter' && !ctrl) {
        ev.preventDefault();
        // 已补上第一个候选，Enter 视为"确认"并退出循环
        hideAC();
        return;
      }

      if (ev.key === 'Escape') { hideAC(); return; }

      // Ctrl+Enter
      if (ctrl && ev.key === 'Enter') {
        if (opts.onCtrlEnter) {
          ev.preventDefault();
          opts.onCtrlEnter();
        }
        return;  // 未指定时交给默认（AI 框里即换行）
      }

      // 裸 Enter
      if (ev.key === 'Enter' && !ctrl && !ev.shiftKey) {
        if (opts.onEnter) {
          ev.preventDefault();
          opts.onEnter();
        }
        return;
      }

      hideAC();
    }, true);   // capture=true：在冒泡前就接管 Tab，防止浏览器插入制表符

    // 用户手动改了内容 → 结束当前补全循环，下次 Tab 重新计算候选
    input.addEventListener('input', function () {
      AC.items = [];
      AC.span = 0;
      AC.target = null;
      hideAC();
    });
    input.addEventListener('click', function () { hideAC(); });
    input.addEventListener('blur', function () { hideAC(); });
  }



  /* ---------------- 绑定两个输入框的补全 ---------------- */

  function bindAutocompletes() {
    // 绑定前再收集一次：确保拿到的都是真实元素（DOM 可能晚于脚本就绪）
    collectElements();
    // SQL 脚本框：关键字 + 表名 + 列名；Ctrl+Enter 执行
    attachAutocomplete(el['sql-editor'], {
      mode: 'sql',
      boxId: 'ac-box-editor',
      onCtrlEnter: runSql,
    });
    // AI 输入框：表名 + 视图名 + 列名（不弹 SQL 关键字）；
    // Enter 直接发送，Ctrl+Enter 换行
    attachAutocomplete(el['inp-question'], {
      mode: 'nl',
      boxId: 'ac-box-q',
      onEnter: generateSql,
      // 不传 onCtrlEnter → 交给 textarea 默认行为，即插入换行
    });
  }

  // DOM 已就绪时直接绑；否则等 DOMContentLoaded（脚本若被前置加载也能工作）
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bindAutocompletes);
  } else {
    bindAutocompletes();
  }

  /*
   * 补全自检：把运行状态暴露到 window.__DC_AC，便于在控制台排查
   * 「按 Tab 没反应」这类问题。
   *   __DC_AC.check()  →  { bound, lastKey, lastResult }
   *   __DC_AC.focus('sql-editor') 手动聚焦
   */
  window.__DC_AC = {
    // 暴露给排查/测试：验证 AI 回答的 HTML 安全过滤
    sanitizeAnswerHtml: sanitizeAnswerHtml,
    // 暴露给排查/测试：判断一条 SQL 是否只读（决定能否自动执行）
    isReadOnlySql: isReadOnlySql,
    bound: {
      sql: !!(AC_BOX_OF[el['sql-editor'] && el['sql-editor'].id]),
      nl: !!(AC_BOX_OF[el['inp-question'] && el['inp-question'].id]),
    },
    lastKey: null,
    lastResult: null,
    check: function () {
      return {
        bound: this.bound,
        lastKey: this.lastKey,
        lastResult: this.lastResult,
        items: AC.items.length,
        span: AC.span,
        target: AC.target ? AC.target.id : null,
      };
    },
  };

  // 记录每一次 Tab 按键的结果，便于定位"Tab 被吞掉"的场景
  ['sql-editor', 'inp-question'].forEach(function (id) {
    var node = document.getElementById(id);
    if (!node) return;
    node.addEventListener('keydown', function (ev) {
      if (!(ev.key === 'Tab' || ev.keyCode === 9)) return;
      window.__DC_AC.lastKey = {
        input: id,
        key: ev.key,
        keyCode: ev.keyCode,
        defaultPrevented: ev.defaultPrevented,
      };
      setTimeout(function () {
        window.__DC_AC.lastResult = {
          value: id === 'sql-editor' ? el['sql-editor'].value : el['inp-question'].value,
          items: AC.items.length,
        };
      }, 0);
    }, false);
  });

  /* ---------------- AI 生成（无对话记录，结果直接进脚本框） ---------------- */

  /**
   * 把 AI 生成的 SQL 放进右侧脚本框，并同步高亮。
   *
   * **直接替换**原内容而不是追加：脚本框里残留的旧 SQL 常被误当成
   * 这次生成的一部分（选中后一起执行会报错），每次生成应该是一份干净的语句。
   */
  function putSqlIntoEditor(sql) {
    var ta = el['sql-editor'];
    ta.value = String(sql || '');
    highlightSql();
    // 结束任何进行中的补全循环，避免残留状态影响后续 Tab
    AC.items = [];
    AC.span = 0;
    AC.target = null;
    ta.focus();
    // 光标放到末尾，可直接按 Ctrl+Enter 执行
    var end = ta.value.length;
    if (ta.setSelectionRange) ta.setSelectionRange(end, end);
  }

  /* ---------------- AI 生成：可随时取消 + 耗时统计 ---------------- */

  var AI_RUN = { ctrl: null, started: 0, timer: null, canAutoRun: false };

  /** 秒表文本：0.8s / 12.3s */
  function _secs(ms) {
    return (ms / 1000).toFixed(1) + 's';
  }

  /** 当前连接是否已授权执行 SQL（决定生成后要不要自动跑） */
  function canExecuteNow() {
    var c = CONNECTIONS.filter(function (x) { return x.name === currentConn(); })[0];
    return !!(c && (c.allow_execute === 1 || c.allow_execute === true));
  }

  /** 进入"生成中"状态：按钮变取消，提示里跑一个实时计时 */
  function enterGenerating() {
    var btn = el['btn-generate'];
    var hint = el['ai-hint'];
    AI_RUN.ctrl = new AbortController();
    AI_RUN.started = Date.now();
    AI_RUN.canAutoRun = canExecuteNow();

    if (btn) {
      btn.disabled = false;
      btn.textContent = '取消';
      btn.classList.add('btn--danger');
      btn.classList.remove('btn--primary');
      btn.dataset.mode = 'cancel';
    }
    if (hint) {
      hint.className = '';
      hint.textContent = '生成中… 0.0s（可点「取消」）';
    }
    if (AI_RUN.timer) clearInterval(AI_RUN.timer);
    AI_RUN.timer = setInterval(function () {
      if (!hint) return;
      hint.textContent =
        '生成中… ' + _secs(Date.now() - AI_RUN.started) + '（可点「取消」）';
    }, 100);
  }

  /** 退出"生成中"状态：恢复按钮与提示 */
  function exitGenerating() {
    var btn = el['btn-generate'];
    if (AI_RUN.timer) {
      clearInterval(AI_RUN.timer);
      AI_RUN.timer = null;
    }
    if (btn) {
      btn.disabled = false;
      btn.textContent = '发送（Enter）';
      btn.classList.add('btn--primary');
      btn.classList.remove('btn--danger');
      btn.dataset.mode = 'send';
    }
  }

  /** 取消当前生成 */
  function cancelGenerate() {
    if (AI_RUN.ctrl) {
      AI_RUN.ctrl.abort();
      AI_RUN.ctrl = null;
    }
  }

  async function generateSql() {
    // 生成中再按一次 = 取消
    if (AI_RUN.ctrl) {
      cancelGenerate();
      return;
    }

    var q = (el['inp-question'].value || '').trim();
    if (!q) { DC.toast('请先描述你想查什么', 'error'); return; }

    var hint = el['ai-hint'];
    enterGenerating();
    RUN.cloudTried = false;   // 新生成 = 新的 SQL，允许再次云端兜底

    try {
      var res = await DC.api(
        '/admin/api/sql/generate?question=' + encodeURIComponent(q) +
          '&connection=' + encodeURIComponent(currentConn()),
        { method: 'POST', signal: AI_RUN.ctrl.signal }
      );

      // 多步查询交给云端模型（本地模型不可靠）→ 用户无感地继续。
      if (res && res.code === 'NEED_CLOUD') {
        // 先停掉"生成中…"的计时器：它每 100ms 刷新提示，
        // 会一直盖住下面云端流程要显示的消息（实测：结果都出来了，
        // 提示栏还停在"生成中…4.8s"）。
        if (AI_RUN.timer) {
          clearInterval(AI_RUN.timer);
          AI_RUN.timer = null;
        }
        if (hint) {
          hint.className = '';
          hint.textContent = '正在生成…（复杂查询会使用云端模型）';
        }
        // 把本地这一轮已备好的**原始资料**带过去：
        // 主要是值映射（「长征」在 仓库 列），云端直接复用、不重新扫库。
        // 不带的话云端会重新猜，把「长征埃普特」当成一个厂家名（实测踩过）。
        var rawHint = (res.details && res.details.hint_block) || '';
        var cloudOk = await generateByCloud(q, rawHint);
        if (!cloudOk && hint) {
          hint.className = 'err';
          hint.textContent = '云端模型也不可用，请改用更具体的问法';
        }
        return;
      }
      if (res && res.success === false) {
        throw new Error(res.message || '生成失败');
      }

      var elapsed = Date.now() - AI_RUN.started;
      var sql = res.sql || '';
      if (!sql) throw new Error('AI 没有返回 SQL');
      // 生成结果直接填入脚本框，不保留对话记录
      putSqlIntoEditor(sql);

      // 生成后**立即执行**：AI 对话的常见流程，省一次点击。
      //
      // 但**只有查询语句才自动执行**，这是安全底线：
      //   AI 可能生成 `DELETE FROM 表`（连 WHERE 都没有）、`UPDATE ... SET 单价=1`；
      //   连接一旦开了「允许执行 SQL」，自动执行就等于把这些真跑一遍。
      //   写操作一律只填入脚本框，由用户看过、确认后**手动**执行。
      // 同时仍需连接已授权——没授权时自动跑只会白弹 403。
      // 输入框**不清空**：提问是用户的输入，便于改一个字重问（双击才清空）。
      var readOnly = isReadOnlySql(sql);
      if (AI_RUN.canAutoRun && readOnly) {
        if (hint) {
          hint.className = '';
          hint.textContent = '已生成（' + _secs(elapsed) + '），正在执行…';
        }
        await runSql({ fromAi: true, question: q });
        if (hint) {
          hint.className = '';
          // 明确告诉用户"哪个模型写的"——本地千问和云端 DeepSeek 的可信度不同
          hint.textContent = '由 ' + (res.engine_label || '本地模型') +
            ' 生成并执行完成（耗时 ' + _secs(elapsed) + '）';
        }
      } else if (!readOnly) {
        // 写操作：绝不自动执行
        if (hint) {
          hint.className = 'err';
          hint.textContent = '生成的是写操作（不是查询），已填入脚本框但**不会自动执行**，' +
            '请确认无误后手动点「执行」';
        }
        DC.toast('这是写操作，需要你确认后手动执行', 'error');
      } else {
        if (hint) {
          hint.className = '';
          hint.textContent = '已生成并替换脚本框内容（耗时 ' + _secs(elapsed) +
            '）。该连接未开启「允许执行 SQL」，只填入不执行';
        }
      }
    } catch (e) {
      var used = Date.now() - AI_RUN.started;
      if (e && e.aborted) {
        // 用户取消：不算失败，安静地告知
        if (hint) {
          hint.className = 'muted';
          hint.textContent = '已取消（生成 ' + _secs(used) + '）';
        }
      } else {
        if (hint) {
          hint.className = 'err';
          hint.textContent = '生成失败：' + (e.message || '未知错误') +
            '（耗时 ' + _secs(used) + '）';
        }
        DC.toast(e.message || 'AI 生成失败', 'error');
      }
    } finally {
      AI_RUN.ctrl = null;
      exitGenerating();
    }
  }

  /* ---------------- SQL 语法高亮（叠层方案） ----------------
   *
   * 做法：textarea 文字透明、光标可见，底下放一个 <pre> 上色并同步滚动。
   * 比 contenteditable 简单得多，也不会破坏输入法/撤销。
   *
   * 关键字按 SQL Server（T-SQL）风格着色，覆盖 SELECT/FROM/WHERE/JOIN/TOP/
   * OFFSET-FETCH/GETDATE() 等常用词。
   */

  // 关键字：按词长降序拼接，保证 "LEFT JOIN" 先于 "JOIN" 匹配
  var SQL_KEYWORDS = [
    'LEFT OUTER JOIN', 'RIGHT OUTER JOIN', 'FULL OUTER JOIN', 'INNER JOIN',
    'LEFT JOIN', 'RIGHT JOIN', 'CROSS JOIN', 'FULL JOIN', 'OUTER APPLY', 'CROSS APPLY',
    'GROUP BY', 'ORDER BY', 'UNION ALL', 'IS NOT NULL', 'NOT IN', 'NOT LIKE',
    'FETCH NEXT', 'ROWS ONLY', 'PRIMARY KEY', 'FOREIGN KEY', 'CREATE TABLE',
    'ALTER TABLE', 'DROP TABLE', 'IF EXISTS', 'DELETE FROM', 'INSERT INTO',
    'SELECT', 'FROM', 'WHERE', 'JOIN', 'ON', 'AS', 'AND', 'OR', 'NOT', 'IN',
    'EXISTS', 'BETWEEN', 'LIKE', 'UNION', 'DISTINCT', 'TOP', 'OFFSET', 'FETCH',
    'HAVING', 'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'ASC', 'DESC', 'NULL',
    'IS', 'INSERT', 'INTO', 'VALUES', 'UPDATE', 'SET', 'DELETE', 'CREATE',
    'ALTER', 'DROP', 'TABLE', 'VIEW', 'INDEX', 'WITH', 'EXEC', 'EXECUTE',
    'BEGIN', 'COMMIT', 'ROLLBACK', 'TRANSACTION', 'DECLARE', 'PRINT', 'USE'
  ];
  // 函数：T-SQL 常用内置函数
  var SQL_FUNCTIONS = [
    'GETDATE', 'DATEADD', 'DATEDIFF', 'DATEPART', 'CONVERT', 'CAST', 'ISNULL',
    'COALESCE', 'NULLIF', 'LEN', 'SUBSTRING', 'CHARINDEX', 'REPLACE', 'TRIM',
    'LTRIM', 'RTRIM', 'UPPER', 'LOWER', 'ROUND', 'FLOOR', 'CEILING', 'ABS',
    'COUNT', 'SUM', 'AVG', 'MAX', 'MIN', 'NOW', 'YEAR', 'MONTH', 'DAY',
    'FORMAT', 'STUFF', 'STRING_AGG', 'ROW_NUMBER', 'RANK', 'DENSE_RANK'
  ];

  /** 转义 HTML（高亮层用） */
  function escHtml(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  /**
   * 把 SQL 文本转成带 span 的 HTML。
   *
   * 用**单次扫描**而不是「多轮 replace + 占位符」：
   * 占位符方案很脆弱——数字着色那轮会把占位符里的数字再包一层 span，
   * 关键字那轮也可能匹配到占位符字母（实测确实踩了这两个坑）。
   * 单次扫描一次读完，注释/字符串里的内容天然不会被再处理。
   */
  function highlightToHtml(sql) {
    var text = String(sql || '');
    if (!text) return '&nbsp;';

    var out = [];
    var i = 0;
    var n = text.length;

    function isWordChar(ch) {
      return /[A-Za-z0-9_\u4e00-\u9fa5]/.test(ch);
    }

    while (i < n) {
      var ch = text[i];

      // 块注释 /* ... */
      if (text.startsWith('/*', i)) {
        var endBlock = text.indexOf('*/', i + 2);
        endBlock = endBlock < 0 ? n : endBlock + 2;
        out.push('<span class="tok-cmt">' + escHtml(text.slice(i, endBlock)) + '</span>');
        i = endBlock;
        continue;
      }
      // 行注释 -- ...
      if (text.startsWith('--', i)) {
        var endLine = text.indexOf('\n', i);
        endLine = endLine < 0 ? n : endLine;
        out.push('<span class="tok-cmt">' + escHtml(text.slice(i, endLine)) + '</span>');
        i = endLine;
        continue;
      }
      // 字符串 '...'
      if (ch === "'") {
        var j = i + 1;
        while (j < n) {
          if (text[j] === "'") {
            if (text[j + 1] === "'") { j += 2; continue; }
            j += 1;
            break;
          }
          j += 1;
        }
        out.push('<span class="tok-str">' + escHtml(text.slice(i, j)) + '</span>');
        i = j;
        continue;
      }
      // 数字
      if (/[0-9]/.test(ch) && (i === 0 || !isWordChar(text[i - 1]))) {
        var k = i;
        while (k < n && /[0-9.]/.test(text[k])) k++;
        out.push('<span class="tok-num">' + escHtml(text.slice(i, k)) + '</span>');
        i = k;
        continue;
      }
      // 标识符 / 关键字 / 函数：连续取一个词
      if (/[A-Za-z_\u4e00-\u9fa5]/.test(ch)) {
        var w = i;
        while (w < n && /[A-Za-z0-9_\u4e00-\u9fa5]/.test(text[w])) w++;
        var word = text.slice(i, w);
        var upper = word.toUpperCase();

        // 多词关键字（GROUP BY / LEFT JOIN / IS NOT NULL …）：看后续是否紧跟
        var multi = matchMultiKeyword(text, i);
        if (multi) {
          out.push('<span class="tok-kw">' + escHtml(multi.text) + '</span>');
          i = multi.end;
          continue;
        }
        if (SQL_KEYWORDS.indexOf(upper) >= 0) {
          out.push('<span class="tok-kw">' + escHtml(word) + '</span>');
          i = w;
          continue;
        }
        if (SQL_FUNCTIONS.indexOf(upper) >= 0) {
          // 后面（跳过空白）紧跟左括号才按函数着色
          var p = w;
          while (p < n && /\s/.test(text[p])) p++;
          if (text[p] === '(') {
            out.push('<span class="tok-fn">' + escHtml(word) + '</span>');
            i = w;
            continue;
          }
        }
        out.push(escHtml(word));
        i = w;
        continue;
      }

      out.push(escHtml(ch));
      i += 1;
    }
    return out.join('') + '\n';
  }

  // 多词关键字清单（长的在前，避免 "JOIN" 先吃掉 "LEFT JOIN"）
  var MULTI_KEYWORDS = [
    'LEFT OUTER JOIN', 'RIGHT OUTER JOIN', 'FULL OUTER JOIN',
    'LEFT JOIN', 'RIGHT JOIN', 'CROSS JOIN', 'FULL JOIN', 'INNER JOIN',
    'GROUP BY', 'ORDER BY', 'UNION ALL', 'IS NOT NULL', 'NOT IN', 'NOT LIKE',
    'FETCH NEXT', 'ROWS ONLY', 'PRIMARY KEY', 'FOREIGN KEY',
    'CREATE TABLE', 'ALTER TABLE', 'DROP TABLE', 'DELETE FROM', 'INSERT INTO',
  ].sort(function (a, b) { return b.length - a.length; });

  /** 从 pos 开始尝试匹配多词关键字，返回 { text, end } 或 null */
  function matchMultiKeyword(text, pos) {
    for (var m = 0; m < MULTI_KEYWORDS.length; m++) {
      var kw = MULTI_KEYWORDS[m];
      var re = new RegExp('^' + kw.replace(/\s+/g, '\\s+') + '\\b', 'i');
      var hit = re.exec(text.slice(pos, pos + kw.length + 8));
      if (hit) return { text: hit[0], end: pos + hit[0].length };
    }
    return null;
  }

  /** 刷新高亮层（每次输入/滚动/赋值后调用） */
  function highlightSql() {
    var layer = el['code-layer'];
    var ta = el['sql-editor'];
    if (!layer || !ta) return;
    layer.innerHTML = highlightToHtml(ta.value);
    layer.scrollTop = ta.scrollTop;
    layer.scrollLeft = ta.scrollLeft;
  }

  /* ---------------- 执行 ---------------- */

  // cloudTried：本次执行是否已经走过云端兜底，防止反复请求云端
  var RUN = { ctrl: null, started: 0, cloudTried: false };

  /* 结果行数 ≤ 这个值时，AI 自动执行会让 AI 用文字总结结果（更像"问答"）。
   * 超过则直接展示表格（数据多时文字总结没有意义）。
   * 仅对 **AI 自动执行** 生效；用户手动点「执行」永远是表格。 */
  var AI_ANSWER_MAX_ROWS = 12;

  /**
   * @param opts.fromAi    是否由 AI 自动执行触发
   * @param opts.question  用户的原始提问（用于让 AI 结合问题作答）
   * @param opts.internal  内部递归调用（如云端重写后重新执行）：
   *                       此时不能走"再点一次=取消"的判定，否则会被误当作取消
   */
  async function runSql(opts) {
    var fromAi = !!(opts && opts.fromAi);
    var question = (opts && opts.question) || '';
    var internal = !!(opts && opts.internal);

    // 执行中再点一次 = 取消。
    // 内部递归调用不算"再点一次"——它的父调用还持有 RUN.ctrl，
    // 若在这里 abort 会把刚写好的 SQL 直接丢掉、界面停在"执行中"（实测踩过）。
    if (RUN.ctrl && !internal) {
      RUN.ctrl.abort();
      return;
    }

    var sql = (el['sql-editor'].value || '').trim();
    if (!sql) { DC.toast('请先输入 SQL', 'error'); return; }

    var btn = el['btn-run'];
    RUN.ctrl = new AbortController();
    RUN.started = Date.now();
    btn.disabled = false;
    btn.textContent = '取消执行';
    btn.classList.add('btn--danger');
    btn.classList.remove('btn--primary');
    el['run-hint'].textContent = '执行中…（可点「取消执行」）';
    el['sql-result'].innerHTML = '';

    try {
      var res = await DC.api(
        '/admin/api/sql/execute?connection=' + encodeURIComponent(currentConn()),
        { method: 'POST', body: { sql: sql }, signal: RUN.ctrl.signal }
      );
      // DC.api 对业务错误（400/403）是**返回**对象而不是抛异常，
      // 必须自己判 success，否则会把错误当成"空结果"渲染出来（实测踩过）。
      if (res && res.success === false) {
        throw new Error(res.message || '执行失败');
      }
      var elapsed = Date.now() - RUN.started;

      // AI 自动执行 + 结果行数少 → 让 AI 用文字回答
      var onlyQuery = (res.results || []).filter(function (r) { return r.kind === 'query'; });
      var totalRows = onlyQuery.reduce(function (n, r) { return n + (r.row_count || 0); }, 0);

      // 结果为空 → 先交给云端重做一次。
      // 空结果多半不是"确实没有数据"，而是表/列/条件写错了
      // （实测：本地千问把「申请人」当成「仓库」用，查出来自然全空）。
      // 但只有 AI 自动执行、且没兜底过、且确实有查询结果集时才触发。
      if (fromAi && question && !RUN.cloudTried && onlyQuery.length && totalRows === 0) {
        RUN.cloudTried = true;
        var redone = await retryWithCloud(question, '上一次生成的 SQL 执行成功，但结果为空（查不到数据），很可能是表、列或条件写错了。');
        if (redone) return;
        // 兜底失败就照常展示空结果
      }

      var canAnswer = fromAi && question && onlyQuery.length
        && totalRows > 0 && totalRows <= AI_ANSWER_MAX_ROWS;

      if (canAnswer) {
        el['run-hint'].textContent =
          res.statement_count + ' 条语句 · ' + totalRows + ' 行 · 服务端耗时 ' +
          res.elapsed_ms + ' ms · 总耗时 ' + _secs(elapsed) + ' · AI 正在解读结果…';
        try {
          await renderAiAnswer(question, sql, onlyQuery);
        } catch (e) {
          // AI 解读失败就退回表格，不影响用户看到数据
          renderResult(res);
        }
        el['run-hint'].textContent =
          res.statement_count + ' 条语句 · ' + totalRows + ' 行 · 服务端耗时 ' +
          res.elapsed_ms + ' ms · 总耗时 ' + _secs(elapsed);
      } else {
        renderResult(res);
        el['run-hint'].textContent =
          res.statement_count + ' 条语句 · 服务端耗时 ' + res.elapsed_ms +
          ' ms · 总耗时 ' + _secs(elapsed);
      }
    } catch (e) {
      var used = Date.now() - RUN.started;
      if (e && e.aborted) {
        // 注意：取消只是前端不等了，服务端可能仍在执行完这条语句
        el['sql-result'].innerHTML =
          '<div class="res-err"><b>已取消</b>' +
          '<div class="muted">前端已停止等待（' + _secs(used) + '）；' +
          '服务端可能仍在执行该语句，请稍后刷新数据确认结果。</div></div>';
        el['run-hint'].textContent = '已取消（' + _secs(used) + '）';
      } else if (fromAi && !RUN.cloudTried) {
        // AI 自动执行失败 → 交给云端 DeepSeek 重做（本地千问搞不定的复杂查询）。
        // 只兜底一次（RUN.cloudTried 标记），避免反复请求云端烧钱。
        RUN.cloudTried = true;
        var done = await retryWithCloud(
          question,
          '上一次的执行报错了：' + (e.message || '').slice(0, 300)
        );
        if (done) return;
        el['sql-result'].innerHTML =
          '<div class="res-err"><b>执行失败</b>' +
          '<div>' + esc(e.message || '') + '</div>' +
          '<div class="muted" style="margin-top:4px">云端兜底也没成功，' +
          '可手动改脚本后重试（耗时 ' + _secs(used) + '）</div></div>';
        el['run-hint'].textContent = '';
      } else {
        el['sql-result'].innerHTML =
          '<div class="res-err"><b>执行失败</b>' +
          '<div>' + esc(e.message || '') + '</div>' +
          '<div class="muted" style="margin-top:4px">耗时 ' + _secs(used) + '</div></div>';
        el['run-hint'].textContent = '';
      }
    } finally {
      RUN.ctrl = null;
      btn.disabled = false;
      btn.textContent = '执行（Ctrl+Enter）';
      btn.classList.add('btn--primary');
      btn.classList.remove('btn--danger');
    }
  }

  /**
   * 直接用云端模型生成（多步查询走这里）。
   *
   * 与 retryWithCloud 的区别：这个用于"一开始就交给云端"，
   * 不涉及本地已生成内容；生成后同样按只读规则决定是否自动执行。
   *
   * @return true 表示拿到了 SQL
   */
  async function generateByCloud(question, rawHint) {
    var hint = el['ai-hint'];
    try {
      var res = await DC.api(
        '/admin/api/sql/generate-cloud?question=' + encodeURIComponent(question) +
          '&connection=' + encodeURIComponent(currentConn()) +
          '&hint=' + encodeURIComponent(rawHint || ''),
        { method: 'POST' }
      );
      if (!res || res.success === false) {
        throw new Error((res && res.message) || '云端生成失败');
      }
      var sql = (res.sql || '').trim();
      if (!sql) throw new Error('云端没有返回 SQL');

      putSqlIntoEditor(sql);
      var modelName = res.engine_label || 'deepseek-flash';
      var readOnly = isReadOnlySql(sql);
      if (AI_RUN.canAutoRun && readOnly) {
        if (hint) {
          hint.className = '';
          hint.textContent = '由 ' + modelName + ' 生成，正在执行…';
        }
        await runSql({ fromAi: true, question: question, internal: true });
        // 执行完必须**再写一次最终提示**：runSql 内部会改提示，
        // 不写回的话界面会停在"正在执行…"（实测踩过）。
        // 耗时用「用户点发送」为起点——他关心的是**总共等了多久**，
        // 不是云端那一段花了多久（本地 + 云端 + 执行都算进去）。
        if (hint) {
          hint.className = '';
          hint.textContent = '由 ' + modelName + ' 生成并执行完成（总耗时 ' +
            _secs(Date.now() - AI_RUN.started) + '）';
        }
      } else {
        if (hint) {
          hint.className = readOnly ? '' : 'err';
          hint.textContent = readOnly
            ? '由 ' + modelName + ' 生成并填入脚本框（该连接未开启执行授权，不执行）'
            : modelName + ' 生成的是写操作，已填入脚本框但不会自动执行';
        }
      }
      return true;
    } catch (e) {
      if (hint) {
        hint.className = 'err';
        hint.textContent = '云端生成失败：' + (e.message || '未知错误');
      }
      return false;
    }
  }

  /**
   * 云端兜底：把同样的活交给 DeepSeek 重做。
   *
   * 触发条件（只在 AI 自动执行时）：
   *   - 本地千问生成的 SQL 执行报错；
   *   - 或者执行成功但结果为空（查不到数据，多半是 SQL 写错了表/列/条件）。
   * 本地千问对复杂查询（多表 JOIN、CTE、同比对比）能力有限，
   * 这时候换个强一点的模型比反复调提示词有效。
   *
   * @param hint  告诉云端"上一次为什么不满意"（报错信息 / 结果为空）
   * @return true 表示云端生成了新 SQL 并已重新执行
   */
  async function retryWithCloud(question, hint) {
    var aiHint = el['ai-hint'];
    if (aiHint) {
      aiHint.className = '';
      aiHint.textContent = '正在重新生成…';
    }
    try {
      var res = await DC.api(
        '/admin/api/sql/generate-cloud?question=' + encodeURIComponent(question) +
          '&connection=' + encodeURIComponent(currentConn()) +
          '&hint=' + encodeURIComponent(hint || ''),
        { method: 'POST' }
      );
      if (!res || res.success === false) {
        throw new Error((res && res.message) || '云端生成失败');
      }
      var sql = (res.sql || '').trim();
      if (!sql) throw new Error('云端没有返回 SQL');

      putSqlIntoEditor(sql);
      if (aiHint) {
        aiHint.className = '';
        aiHint.textContent = '已由 DeepSeek 重写，正在执行…';
      }
      // 重新执行（cloudTried 已置位，不会再兜底一次）
      await runSql({ fromAi: true, question: question, internal: true });
      if (aiHint) {
        aiHint.className = '';
        aiHint.textContent = '由 ' + (res.engine_label || 'deepseek-flash') + ' 生成并执行完成';
      }
      return true;
    } catch (e) {
      if (aiHint) {
        aiHint.className = 'err';
        aiHint.textContent = '云端兜底失败：' + (e.message || '未知错误');
      }
      return false;
    }
  }

  /**
   * 数字显示格式：**按数据库的列类型决定**，不靠列名猜、也不逐值判断。
   *
   * 为什么必须看列类型：`规格型号` 是文本列，但值恰好全是数字（60172302），
   * 若按"值长得像数字"来判断，就会被显示成 `60,172,302` —— 完全错的读法。
   * 只有数据库知道这一列是数字还是文本，所以类型由后端随结果一起返回。
   *
   * 数字列：保留 2 位小数 + 千位分隔（中文财务习惯，三位一组，万位后必有逗号）。
   * 文本列：**原样显示**，绝不加分隔、不补小数。
   */

  /** 该列类型是否数值型（决定能不能加千分位） */
  function isNumericType(typeName) {
    var t = String(typeName || '').toLowerCase();
    if (!t) return false;
    // pyodbc 给的是 Python 类型名；pymysql/其它给 SQL 类型名
    return /int|float|double|decimal|numeric|money|real|number|long|short|byte/.test(t);
  }

  /** 该列类型是否文本型 */
  function isTextType(typeName) {
    var t = String(typeName || '').toLowerCase();
    if (!t) return false;
    return /str|char|text|varchar|nvarchar|nchar|clob|enum|json|xml/.test(t);
  }

  /** 把数字值格式化成 1,234,567.89 */
  function formatNumber(v, decimals) {
    var n = typeof v === 'number' ? v : Number(String(v).trim());
    if (!Number.isFinite(n)) return String(v);
    var d = (decimals === undefined) ? 2 : decimals;
    return n.toLocaleString('en-US', {
      minimumFractionDigits: d,
      maximumFractionDigits: d,
    });
  }

  /** 数值列里的整数类型（bigint/int 等）不补小数 */
  function isIntegerType(typeName) {
    var t = String(typeName || '').toLowerCase();
    return /^(int|bigint|smallint|tinyint|long|short|byte|integer)$/.test(t);
  }

  /**
   * 该列是否来自聚合函数（SUM/AVG/COUNT/MAX/MIN）。
   *
   * 判断依据：执行过的 SQL 里用 `AS 别名` 定义了这一列，且定义式中含聚合函数。
   * 这样「销量」这种别名也能识别为汇总列——它的 NULL 表示"没有匹配行"，
   * 显示 0 比显示 NULL 直观。
   */
  function isAggregateColumn(result, column) {
    var sql = String(result.sql || '');
    if (!sql || !column) return false;
    var name = String(column).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    // 形如 SUM(...) AS 别名 / AS [别名] / AS `别名`
    var re = new RegExp(
      '(SUM|AVG|COUNT|MAX|MIN)\\s*\\([^)]*\\)\\s+AS\\s+[\\[`"]?' + name + '[\\]`"]?',
      'i'
    );
    return re.test(sql);
  }

  /**
   * 把查询结果交给 AI，用文字回答用户提问（仅 AI 自动执行且行数少时用）。
   *
   * 失败时由调用方退回表格显示，所以这里只管成功路径。
   */
  async function renderAiAnswer(question, sql, queryResults) {
    var first = queryResults[0] || {};
    var columns = first.columns || [];
    var rows = (first.rows || []).slice(0, AI_ANSWER_MAX_ROWS);

    var res = await DC.api(
      '/admin/api/sql/answer?connection=' + encodeURIComponent(currentConn()),
      { method: 'POST', body: { question: question, sql: sql, columns: columns, rows: rows } }
    );
    var answer = (res.answer || '').trim();
    if (!answer) throw new Error('AI 没有返回内容');

    el['sql-result'].innerHTML =
      '<div class="ai-answer">' +
      '<div class="ai-answer-head">AI 回答 <span class="muted">（基于 ' +
      rows.length + ' 行查询结果）</span></div>' +
      '<div class="ai-answer-body">' + sanitizeAnswerHtml(answer) + '</div>' +
      '</div>';
  }

  /* AI 回答允许用少量 HTML 排版（表格、加粗、高亮），但**必须过安全白名单**：
   * 模型输出是不可信内容，直接用 innerHTML 等于敞开 XSS。
   * 做法：用一个不挂到文档的 <template> 解析，遍历节点，
   * 只保留白名单标签（丢弃 script/style/iframe/事件属性/行内样式/外链）。
   */
  var AI_HTML_TAGS = {
    B: 1, STRONG: 1, BR: 1, SPAN: 1, DIV: 1, P: 1,
    UL: 1, OL: 1, LI: 1, CODE: 1, EM: 1, I: 1,
    TABLE: 1, THEAD: 1, TBODY: 1, TR: 1, TH: 1, TD: 1, CAPTION: 1,
  };
  // 只允许这一个 class（高亮数字用），其它 class 一律丢弃
  var AI_HTML_CLASSES = { hl: 1, num: 1, ok: 1, warn: 1 };

  function sanitizeAnswerHtml(html) {
    var tpl = document.createElement('template');
    tpl.innerHTML = String(html || '');

    (function walk(node) {
      var children = Array.prototype.slice.call(node.childNodes || []);
      children.forEach(function (child) {
        if (child.nodeType === 3) return;           // 文本节点：保留
        if (child.nodeType !== 1) {                  // 注释等：丢弃
          node.removeChild(child);
          return;
        }
        var tag = child.tagName;
        if (!AI_HTML_TAGS[tag]) {
          // 不认识的标签：内容留下、标签丢掉（避免整段内容消失）
          var text = document.createTextNode(child.textContent || '');
          node.replaceChild(text, child);
          return;
        }
        // 清理属性：只留白名单里的 class
        Array.prototype.slice.call(child.attributes).forEach(function (attr) {
          if (attr.name === 'class') {
            var kept = String(attr.value || '').split(/\s+/).filter(function (c) {
              return AI_HTML_CLASSES[c];
            });
            if (kept.length) child.setAttribute('class', kept.join(' '));
            else child.removeAttribute('class');
          } else {
            child.removeAttribute(attr.name);       // 去掉 onclick/href/style 等
          }
        });
        walk(child);
      });
    })(tpl.content);

    return tpl.innerHTML;
  }

  /** 把数据库返回的消息渲染成可折叠区块（STATISTICS TIME 计时、PRINT、警告） */
  function renderMessages(r) {
    var msgs = r.messages || [];
    if (!msgs.length) return '';
    var body = msgs.map(function (m) {
      // 去掉驱动的冗长前缀，只留 SQL Server 自己说的话。
      // 实际形如：[Microsoft][ODBC Driver 18 for SQL Server][SQL Server]SQL Server 分析...
      var text = String(m)
        .replace(/^(?:\[[^\]]*\])+/g, '')
        .trim();
      return '<div>' + esc(text) + '</div>';
    }).join('');
    return '<div class="res-msgs">' +
      '<div class="res-msgs-title">数据库消息（' + msgs.length + '）</div>' +
      body + '</div>';
  }

  /**
   * 判断一条 SQL 是否**只读**（可以自动执行）。
   *
   * 规则极简：**只要出现任何写操作关键字，就拦截**，不管它出现在
   * 引号里、注释里还是别的地方。不做剥离、不做语法分析。
   *
   * 为什么这么粗：
   *   - 自动执行只是"省一次点击"的便利，**误拦的代价只是多点一次按钮**；
   *     漏放的代价是数据被改甚至被删。两边代价完全不对等。
   *   - 任何"先剥离字符串/注释再判断"的做法都要写解析器，
   *     解析一旦有漏洞就是绕过，不如根本不做。
   *
   * 因此 `WHERE 备注 = 'delete'` 这种"其实只读但含关键字"的查询也会被拦——
   * 这是**刻意接受**的：用户点一下「执行」即可，数据安全优先。
   */
  var WRITE_KEYWORDS = [
    'INSERT', 'UPDATE', 'DELETE', 'DROP', 'ALTER', 'CREATE', 'TRUNCATE',
    'MERGE', 'REPLACE', 'GRANT', 'REVOKE', 'EXEC', 'EXECUTE', 'CALL',
    'SET', 'INTO', 'BACKUP', 'RESTORE', 'RENAME', 'DECLARE', 'WAITFOR',
    'OPENROWSET', 'OPENQUERY', 'BULK', 'SHUTDOWN', 'DBCC', 'KILL',
  ];

  function isReadOnlySql(sql) {
    var text = String(sql || '').trim();
    if (!text) return false;

    // 去掉**首尾**的分号：SQL Server 里 `;WITH ...` 是常见写法
    // （避免上一条语句少分号导致解析失败），末尾带分号也很正常。
    // 它们都还是同一条语句，不能算多语句（实测踩过：`;WITH ...` 被误判成写操作）。
    var body = text.replace(/^[;\s]+/, '').replace(/[;\s]+$/, '');
    if (!body) return false;

    // ① 只要出现写操作关键字就拦截（引号内外一视同仁）
    var upper = body.toUpperCase();
    for (var i = 0; i < WRITE_KEYWORDS.length; i++) {
      if (new RegExp('(^|[^A-Z0-9_])' + WRITE_KEYWORDS[i] + '([^A-Z0-9_]|$)').test(upper)) {
        return false;
      }
    }

    // ② 多语句也拦截（`SELECT 1; <任何东西>`）
    var parts = body.split(';').filter(function (p) { return p.trim(); });
    if (parts.length > 1) return false;

    // ③ 必须以 SELECT / WITH 开头（允许前置括号）
    return /^\s*\(*\s*(SELECT|WITH)\b/.test(upper);
  }

  function renderResult(res) {
    var parts = (res.results || []).map(function (r) {
      var head = '<div class="res-head"><span>#' + r.index + ' · ' +
        (r.kind === 'query' ? '查询' : '执行') + '</span><span>' +
        (r.kind === 'query'
          ? (r.row_count + ' 行' + (r.truncated ? '（已截断）' : ''))
          : ('影响 ' + (r.affected === null || r.affected === undefined ? '—' : r.affected) + ' 行')) +
        ' · ' + r.elapsed_ms + ' ms</span></div>';

      if (r.kind !== 'query') {
        return '<div class="res-set">' + head + renderMessages(r) + '</div>';
      }
      var cols = r.columns || [];
      var colTypes = r.column_types || [];
      var thead = '<tr>' + cols.map(function (c) { return '<th>' + esc(c) + '</th>'; }).join('') + '</tr>';

      // 每列的类型（由后端随结果返回，来自 cursor.description）
      var typeOf = {};
      cols.forEach(function (c, i) { typeOf[c] = colTypes[i] || ''; });

      // 统计整个结果集里是否有 NULL
      var hasNull = false;

      var tbody = (r.rows || []).map(function (row) {
        return '<tr>' + cols.map(function (c) {
          var v = row[c];
          var type = typeOf[c];

          // ① NULL 处理
          if (v === null || v === undefined) {
            hasNull = true;
            // 数值列或聚合列为 NULL → 显示 0（通常是"没有匹配行"）
            if (isNumericType(type) || isAggregateColumn(r, c)) {
              return '<td class="num">0</td>';
            }
            return '<td class="muted">NULL</td>';
          }

          // ② 文本列：**原样显示**，绝不做千分位/补小数
          //    （「规格型号 60172302」被格式化成 60,172,302 就是这里出过的问题）
          if (isTextType(type)) {
            return '<td>' + esc(String(v)) + '</td>';
          }

          // ③ 数值列：整数类型不补小数，其余保留 2 位 + 千分位
          if (isNumericType(type)) {
            var txt = isIntegerType(type) ? formatNumber(v, 0) : formatNumber(v, 2);
            return '<td class="num">' + esc(txt) + '</td>';
          }

          // ④ 类型未知（某些驱动不给类型）：保守原样显示，不猜
          return '<td>' + esc(String(v)) + '</td>';
        }).join('') + '</tr>';
      }).join('');
      if (!tbody) {
        tbody = '<tr><td colspan="' + (cols.length || 1) + '" class="muted">没有数据</td></tr>';
      }
      // 汇总类查询（单行 + 含 NULL）时提示"可能是没有匹配数据"
      var note = '';
      if (hasNull && (r.rows || []).length === 1) {
        note = '<div class="res-note">该结果含空值：通常是**条件没有匹配到任何数据**' +
          '（如统计的月份/厂家不在库里），不是查询出错。</div>';
      }
      return '<div class="res-set">' + head +
        '<div class="res-scroll"><table class="res-table"><thead>' + thead +
        '</thead><tbody>' + tbody + '</tbody></table></div>' + note +
        renderMessages(r) + '</div>';
    });
    el['sql-result'].innerHTML = parts.join('') ||
      '<div class="muted" style="margin-top:12px">没有返回结果</div>';
  }

  /* ---------------- 事件绑定 ----------------
   *
   * 这里的每一步都做空值保护：只要有一个元素缺失就抛异常，
   * 后面的初始化（包括 loadConnections）就全都不执行，
   * 表现成"页面是空的但没报错"。宁可少绑一个，也不能整体中断。
   */

  function on(id, event, handler) {
    var node = el[id] || document.getElementById(id);
    if (!node) {
      console.error('[sql-console] 缺少元素 #' + id + '，跳过 ' + event + ' 绑定');
      return null;
    }
    el[id] = node;
    node.addEventListener(event, handler);
    return node;
  }

  on('sel-conn', 'change', function () {
    updateExecFlag();
    loadCatalog();
  });
  on('btn-refresh-catalog', 'click', loadCatalog);

  // 「允许执行 SQL」勾选：直接在控制台里开关，不必回连接页
  on('chk-allow-execute', 'change', function () {
    toggleAllowExecute(this.checked);
  });

  on('btn-generate', 'click', generateSql);

  // 双击提问框清空。
  // 生成后不再自动清空（提问是用户的输入，便于改一个字重问），
  // 需要清空时双击即可——避免误触，也比额外的"清空"按钮省地方。
  on('inp-question', 'dblclick', function () {
    if (!this.value) return;
    this.value = '';
    this.focus();
  });

  // 注意：Enter 发送已由 attachAutocomplete 处理，这里不再重复绑定，
  // 否则一次回车会触发两次生成。
  on('btn-run', 'click', function () {
    // 用户手动执行：重置"已修正过"标记，允许 AI 再次帮忙修正
    RUN.cloudTried = false;
    runSql();
  });
  on('btn-clear-sql', 'click', function () {
    if (el['sql-editor']) el['sql-editor'].value = '';
    if (el['sql-result']) el['sql-result'].innerHTML = '';
    if (el['run-hint']) el['run-hint'].textContent = '';
    highlightSql();
  });

  /* ---------------- 语法高亮绑定 ---------------- */

  (function initHighlight() {
    var ta = el['sql-editor'];
    var layer = el['code-layer'];
    if (!ta || !layer) return;
    // 输入、滚动都要同步（两层叠在一起，错位就会看起来像重影）
    ta.addEventListener('input', highlightSql);
    ta.addEventListener('scroll', function () {
      layer.scrollTop = ta.scrollTop;
      layer.scrollLeft = ta.scrollLeft;
    });
    // 窗口尺寸变化时行宽会变，重算一次
    window.addEventListener('resize', highlightSql);
    highlightSql();
  })();

  /* ---------------- 表结构点击插入（左侧树） ---------------- */

  loadConnections();

  /*
   * 启动自检：页面加载后立刻验证两个输入框的 Tab 补全是否真的挂上了。
   * 有问题就把结论直接显示在页面顶部，不必开 F12。
   */
  (function selfTest() {
    setTimeout(function () {
      var report = [];
      var sqlInput = document.getElementById('sql-editor');
      var aiInput = document.getElementById('inp-question');
      if (!sqlInput) report.push('缺少 #sql-editor');
      if (!aiInput) report.push('缺少 #inp-question');
      if (sqlInput && !AC_BOX_OF['sql-editor']) report.push('SQL 框补全未绑定');
      if (aiInput && !AC_BOX_OF['inp-question']) report.push('AI 框补全未绑定');
      if (report.length) {
        var bar = document.createElement('div');
        bar.style.cssText =
          'position:fixed;top:0;left:0;right:0;z-index:9999;padding:8px 12px;' +
          'background:#fdecea;color:#a4262c;font:13px/1.5 monospace;';
        bar.textContent = '【SQL 控制台自检】' + report.join('；');
        document.body.appendChild(bar);
        console.error('[sql-console] 自检失败：', report);
      } else {
        console.log('[sql-console] 自检通过：两个输入框的 Tab 补全已绑定');
      }
    }, 400);
  })();
})();
