/* 实体配置页：预览表 → 从唯一索引点选防重键 → 保存即校验 */
(function () {
  "use strict";
  var esc = DC.esc;
  var form = document.getElementById("entity-form");
  var indexPicker = document.getElementById("index-picker");
  var indexList = document.getElementById("index-list");
  var issueBox = document.getElementById("issue-box");
  var currentColumns = [];

  /* ---------------- 勾选组 ---------------- */

  function summary(elId, label) {
    return function (values) {
      var box = document.getElementById(elId);
      if (!box) return;
      if (!values.length) {
        box.innerHTML = '<span class="muted">' + label + "：未选择</span>";
        return;
      }
      box.innerHTML =
        label + "：" +
        values
          .map(function (v) {
            return "<code>" + esc(v) + "</code>";
          })
          .join("");
    };
  }

  var pickIdentity = DC.createPicker(document.getElementById("pick-identity"), {
    onChange: summary("sum-identity", "联合主键")
  });
  var pickDedup = DC.createPicker(document.getElementById("pick-dedup"), {
    onChange: summary("sum-dedup", "防重键")
  });
  var pickReadable = DC.createPicker(document.getElementById("pick-readable"), {
    onChange: summary("sum-readable", "可读字段")
  });
  var pickWritable = DC.createPicker(document.getElementById("pick-writable"), {
    onChange: function (values) {
      summary("sum-writable", "可改写字段")(values);
      // 可改写字段缩减时，把不再合法的不可为空字段一并剔除
      var drop = pickRequired.getSelected().filter(function (c) {
        return values.indexOf(c) === -1;
      });
      if (drop.length) {
        pickRequired.setSelected(
          pickRequired.getSelected().filter(function (c) {
            return values.indexOf(c) !== -1;
          })
        );
        DC.toast("已同步移除不可为空字段：" + drop.join(", "), "error");
      }
    }
  });
  var pickRequired = DC.createPicker(document.getElementById("pick-required"), {
    onChange: function (values) {
      // 不可为空字段必须是可改写字段的子集：不合法的选择立即回退
      var writable = pickWritable.getSelected();
      var invalid = values.filter(function (c) {
        return writable.indexOf(c) === -1;
      });
      if (invalid.length) {
        pickRequired.setSelected(
          values.filter(function (c) { return writable.indexOf(c) !== -1; })
        );
        DC.toast(
          "不可为空字段必须是可改写字段的子集，已忽略：" + invalid.join(", "),
          "error"
        );
        return;
      }
      summary("sum-required", "不可为空字段")(values);
    }
  });

  var PICKERS = {
    identity_key: pickIdentity,
    dedup_key: pickDedup,
    readable_columns: pickReadable,
    writable_columns: pickWritable,
    required_columns: pickRequired
  };

  function setColumns(columns, selected) {
    currentColumns = columns.slice();
    var options = columns.map(function (name) {
      return { name: name };
    });

    // 回填时必须静默（第二个参数 true）。
    // 否则「可改写字段」先被设成新接口的值，而「不可为空字段」还留着
    // 上一个接口的残留值，中间这一刻会触发「必须是子集」的校验，
    // 让用户看到莫名其妙的「已同步移除不可为空字段」提示。
    Object.keys(PICKERS).forEach(function (key) {
      PICKERS[key].setOptions(options);
      var initial = selected && selected[key];
      PICKERS[key].setSelected(initial || [], true);
    });

    // 回填完成后统一刷新各摘要
    refreshSummaries();
  }

  /** 按当前勾选状态刷新所有摘要文本（不触发校验回调） */
  function refreshSummaries() {
    summary("sum-identity", "联合主键")(pickIdentity.getSelected());
    summary("sum-dedup", "防重键")(pickDedup.getSelected());
    summary("sum-readable", "可读字段")(pickReadable.getSelected());
    summary("sum-writable", "可改写字段")(pickWritable.getSelected());
    summary("sum-required", "不可为空字段")(pickRequired.getSelected());
  }

  function selectedOf(key) {
    return PICKERS[key].getSelected();
  }

  /* ---------------- 连接切换判定 ----------------
   *
   * 换连接是「同结构迁移」，不是换一张表：配置里的每一列都要在新连接上
   * 原样成立才允许保存。旧做法是用新连接重新渲染勾选区，列对不上时
   * 用户已配好的联合主键 / 防重键 / 可读写字段就被直接抹掉了——默认清除
   * 用户的配置是错的。
   *
   * 现在的做法：
   *   - 打开接口：用已存的连接判定一次；
   *   - 切换连接：用候选连接判定一次；
   *   - 判定不通过 → 锁定「保存配置」，列配置一个都不动；
   *   - 切回原连接 → 用快照原样恢复（用户没点保存，配置从没被改过）。
   */

  var connCheckBox = document.getElementById("conn-check-box");
  var saveBtn = document.getElementById("btn-save");
  // 当前这条配置「已保存的连接」与打开时的勾选快照
  var savedConnName = "";
  var savedSnapshot = null;
  // 打开时的列清单与数据来源标识，用于判断能否恢复快照 / 补列
  var savedColumns = [];
  var savedMode = "table";
  var savedObject = "";
  var savedSql = "";
  // 列类型清单（由 inspect 带回），供「换连接后类型变了」的提示比对
  var COLUMN_TYPES = [];
  // 最近一次判定结果（null = 未判定 / 新建，不锁定）
  var connCheck = null;
  // 防止慢请求回头覆盖新结果
  var connCheckSeq = 0;
  // 已经渲染过字段的列（新的候选连接若列出了更多列，才需要补进勾选项）
  var baseColumns = [];
  // 表结构是否已加载完（打开接口后的判定要等它）
  var inspectDone = false;

  function takeSnapshot() {
    var snap = {};
    Object.keys(PICKERS).forEach(function (key) {
      snap[key] = (PICKERS[key].getSelected() || []).slice();
    });
    return snap;
  }

  function setConnCheck(result) {
    connCheck = result;
    var lock = !!(result && result.ok === false);
    if (saveBtn) {
      saveBtn.disabled = lock;
      saveBtn.title = lock
        ? "连接校验未通过，请先切换连接或修正后再保存"
        : "";
    }
    if (!connCheckBox) return;
    if (!result) {
      connCheckBox.innerHTML = "";
      return;
    }
    var issues = result.issues || [];
    var errs = issues.filter(function (i) { return i.level === "error"; });
    var warns = issues.filter(function (i) { return i.level !== "error"; });
    var html = "";
    if (lock) {
      html +=
        '<div class="banner banner--danger"><strong>连接校验未通过，已锁定保存</strong>' +
        "<div>当前配置无法直接迁到连接「" + esc(result.connection || "") +
        "」，已保留原有列配置不做改动。请切换连接重新判定，或修正表结构后再试。</div>" +
        (errs.length
          ? "<ul>" + errs.map(function (i) {
              return "<li><code>" + esc(i.code) + "</code> " + esc(i.message) + "</li>";
            }).join("") + "</ul>"
          : "") +
        "</div>";
    } else {
      html +=
        '<div class="banner banner--ok"><strong>连接校验通过</strong> ' +
        "「" + esc(result.connection || "") + "」上的结构与配置一致，可原样保存。" +
        "</div>";
    }
    if (result.extra && result.extra.length) {
      html +=
        '<div class="banner banner--info">目标对象另有 ' + result.extra.length +
        " 列未参与配置（不影响保存）：" +
        result.extra.slice(0, 20).map(function (c) {
          return "<code>" + esc(c) + "</code>";
        }).join("") +
        (result.extra.length > 20 ? " …" : "") +
        "</div>";
    }
    if (warns.length) {
      html +=
        '<div class="banner banner--warn"><strong>提示</strong><ul>' +
        warns.map(function (i) {
          return "<li><code>" + esc(i.code) + "</code> " + esc(i.message) + "</li>";
        }).join("") + "</ul></div>";
    }
    connCheckBox.innerHTML = html;
  }

  /** 收集当前表单里「这份配置用到了哪些列」的说明，交给后端比对。 */
  function expectedTypesHint() {
    // 当前列清单里已知的类型（打开接口时由 inspect 带回），用于「类型变了只提示」
    var map = {};
    var types = COLUMN_TYPES || [];
    types.forEach(function (c) {
      if (c && c.name && c.type_name) map[c.name] = String(c.type_name);
    });
    return map;
  }

  function currentConnValue() {
    var el = form.elements.connection_name;
    return el ? String(el.value || "") : "";
  }

  /** 界面当前的数据来源模式（以 tab 状态为准，而不是 SQL 框里有没有字）。 */
  function isSqlMode() {
    var active = document.querySelector("#src-mode-tabs .object-tab.active");
    if (active) return active.dataset.src === "sql";
    var box = document.getElementById("field-sql");
    return !!(box && !box.hidden);
  }

  /**
   * 表单的「数据来源标识」是否与已保存配置一致（表名 + SQL + 连接）。
   * 只用来判断能否把勾选恢复成快照：用户正在改表名 / 改 SQL 时不能动他的勾选。
   */
  function isFormPristineComparedToSaved() {
    if (!savedSnapshot) return false; // 新建接口没有快照可恢复
    if (currentConnValue() !== savedConnName) return false;
    var obj = (form.elements.physical_object.value || "").trim();
    var sql = (document.getElementById("inp-sql").value || "").trim();
    // 模式看 tab 状态，避免 SQL 框残留文字把物理表误判成 SQL 视图
    var mode = isSqlMode() ? "sql" : "table";
    if (mode !== savedMode) return false;
    if (mode === "sql") return sql === savedSql;
    return obj === savedObject;
  }

  /** 把勾选与列清单恢复成打开接口时的原样（切回原连接时用）。 */
  function restoreSnapshot() {
    if (!savedSnapshot) return;
    // 安全阀：快照里一个勾选都没有，说明快照没拍好（inspect 未完成就取了）。
    // 这时恢复等于把用户现有配置清空 —— 宁可什么都不做。
    var hasAny = Object.keys(savedSnapshot).some(function (k) {
      return (savedSnapshot[k] || []).length > 0;
    });
    if (!hasAny && currentColumns.length) return;
    // 先重建列清单：中途可能点过「解析列」，currentColumns 已被换成
    // 另一个连接解析出的列。只恢复勾选而不恢复列清单，恢复出来的勾选
    // 会指向不存在的选项，保存时被悄悄丢掉。
    if (savedColumns && savedColumns.length) {
      currentColumns = savedColumns.slice();
      setColumns(currentColumns, savedSnapshot);
      baseColumns = savedColumns.slice();
      return;
    }
    Object.keys(PICKERS).forEach(function (key) {
      PICKERS[key].setSelected((savedSnapshot[key] || []).slice(), true);
    });
    refreshSummaries();
  }

  /** 用候选连接判定当前配置能否原样迁移过去。 */
  async function runConnCheck(connName) {
    var seq = ++connCheckSeq;
    try {
      var payload = collect();
      payload.connection_name = connName || payload.connection_name || "";
      payload.expected_types = expectedTypesHint();
      // 可读字段为空表示「全部列可读」：把打开时原连接上的完整列清单带上，
      // 后端才知道目标表少掉的未勾选列也算不一致。
      if (!payload.readable_columns && savedColumns && savedColumns.length) {
        payload.baseline_columns = savedColumns.slice();
      }
    } catch (err) {
      setConnCheck({
        ok: false,
        connection: connName,
        issues: [{ code: "FORM_INVALID", level: "error", message: err.message }]
      });
      return null;
    }

    if (connCheckBox) {
      connCheckBox.innerHTML =
        '<div class="banner banner--info">正在用连接「' + esc(payload.connection_name) +
        "」校验表结构与列配置…</div>";
    }

    var res;
    try {
      res = await DC.api("/admin/api/entity/check-connection", {
        method: "POST",
        body: payload
      });
    } catch (err) {
      if (seq !== connCheckSeq) return null;
      // 请求本身失败：宁可锁定让用户重试，也不放行一次没有校验过的保存
      setConnCheck({
        ok: false,
        connection: payload.connection_name,
        issues: [{
          code: "CHECK_FAILED",
          level: "error",
          message: "连接校验请求失败：" + (err.message || "未知错误")
        }]
      });
      return null;
    }
    if (seq !== connCheckSeq) return null; // 已有更新的判定，丢弃这次结果
    setConnCheck(res);
    return res;
  }

  /**
   * 连接下拉框变化：用新连接判定，通过才解锁保存。
   * 绝不因为换了连接就去重绘勾选区——列配置始终保留用户的原样。
   */
  async function onConnectionChanged() {
    var connSel = form.elements.connection_name;
    var target = connSel ? connSel.value : "";
    if (!String(target || "").trim()) {
      setConnCheck(null);
      return;
    }

    // 切回原连接：用户没点保存，配置从没被改过 → 原样恢复，不落库
    if (savedConnName && target === savedConnName) {
      var res0 = await runConnCheck(target);
      if (!res0) return;
      if (res0.ok) {
        restoreSnapshot();
        DC.toast("已切回原连接「" + target + "」，配置保持原样", "ok");
      } else {
        // 原连接本身现在就不通了（库被改过 / 连接失效）：锁定但不改配置
        DC.toast("原连接「" + target + "」校验未通过，已锁定保存", "error");
      }
      return;
    }

    var res = await runConnCheck(target);
    if (!res) return;

    // SQL 视图换了连接：跑得通且列一致时，顺手把解析出的列补进勾选项
    // （只是补，不删——不一致的情况上面已经锁定了）
    if (res.ok && res.sql_columns && res.sql_columns.length) {
      mergeColumns(res.sql_columns);
    }

    // 实时输入的表名 / SQL 与已保存配置不同时，判定的是「用户正在编的内容」，
    // 这时不做快照恢复——用户自己还没保存的编辑不能被抹掉。
    var isPristine = isFormPristineComparedToSaved();
    if (!isPristine) return;

    if (res.ok) {
      DC.toast("连接「" + target + "」校验通过", "ok");
    } else {
      DC.toast("连接「" + target + "」校验未通过，已锁定保存", "error");
    }
  }

  /** SQL 视图解析出的列补进勾选项（只补不改已有选择）。 */
  function mergeColumns(names) {
    var add = names.filter(function (c) { return currentColumns.indexOf(c) === -1; });
    if (!add.length) return;
    // 以打开接口时的列清单为基准重建，避免反复切换连接时列越积越多、
    // 把前一个库的列名残留在勾选区里。
    var base = (baseColumns && baseColumns.length ? baseColumns : currentColumns).slice();
    var seed = isSqlMode() && savedColumns && savedColumns.length ? savedColumns : base;
    var merged = seed.slice();
    add.forEach(function (c) { if (merged.indexOf(c) === -1) merged.push(c); });
    currentColumns = merged;
    reapplyOptions();
    baseColumns = merged.slice();
  }

  /* ---------------- 唯一索引 ---------------- */

  function renderIndexes(indexes) {
    indexList.innerHTML = "";
    if (!indexes || !indexes.length) {
      indexPicker.hidden = false;
      indexList.innerHTML =
        '<li class="muted">该对象没有唯一索引。防重键仍可配置，写入将依靠串行锁兜底。</li>';
      return;
    }
    indexPicker.hidden = false;
    indexes.forEach(function (idx) {
      var li = document.createElement("li");
      li.className = "pickable";
      li.dataset.name = idx.name;
      li.dataset.columns = JSON.stringify(idx.columns || []);
      li.innerHTML =
        '<code>' + esc(idx.name) + "</code> " +
        (idx.is_primary_key ? '<span class="tag tag--key">主键</span> ' : "") +
        '<span class="tag tag--dedup">唯一</span> (' +
        esc((idx.columns || []).join(", ")) + ")";
      li.addEventListener("click", function () {
        Array.prototype.forEach.call(indexList.children, function (c) {
          c.classList.remove("picked");
        });
        li.classList.add("picked");

        var cols = JSON.parse(li.dataset.columns || "[]");
        // 列可能还不在选项里（视图列名不同），先补进去
        var missing = cols.filter(function (c) {
          return currentColumns.indexOf(c) === -1;
        });
        if (missing.length) {
          currentColumns = currentColumns.concat(missing);
          reapplyOptions();
        }

        pickDedup.setSelected(cols);
        document.getElementById("inp-dedup-index").value = idx.name;

        var actionEl = document.getElementById("sel-dedup-action");
        if (actionEl.value === "拒绝" && cols.length > 1) {
          // 联合唯一索引通常用于"导入去重"，给更贴切的默认，仍可改
          actionEl.value = "收集返回";
        }
        DC.toast("已填入防重键：" + cols.join(", "), "ok");
      });
      indexList.appendChild(li);
    });
  }

  function reapplyOptions() {
    var options = currentColumns.map(function (name) {
      return { name: name };
    });
    Object.keys(PICKERS).forEach(function (key) {
      // setOptions 会剔除已不存在的列；随后用保留的选择重新设一次
      var keep = PICKERS[key].getSelected();
      PICKERS[key].setOptions(options);
      PICKERS[key].setSelected(keep, true);
    });
  }

  /* ---------------- 预览 ---------------- */

  async function inspect(objectName, selected) {
    if (!objectName) {
      DC.toast("请先填写物理对象", "error");
      return null;
    }
    inspectDone = false;
    var hint = document.getElementById("inspect-hint");
    hint.textContent = "正在读取字段与唯一索引…";
    try {
      // 必须带上「本接口配置的连接」：不传的话后端会退回默认连接，
      // 一旦默认连接被改成别的库，读到的是另一张同名表的表结构，
      // 多选框按错误的列渲染，保存时就会把原有配置冲掉。
      var conn = (form.elements.connection_name && form.elements.connection_name.value) || "";
      var res = await DC.api(
        "/admin/api/object/inspect?physical_object=" + encodeURIComponent(objectName) +
          "&top=5" + (conn ? "&connection=" + encodeURIComponent(conn) : ""),
        { method: "POST" }
      );
      if (!res.success) {
        hint.textContent = res.message || "预览失败";
        return null;
      }
      var names = res.columns.map(function (c) { return c.name; });
      // 记住列类型，供「换连接后类型变了」的提示比对（只提示，不锁定）
      COLUMN_TYPES = res.columns.slice();
      setColumns(names, selected || {});
      baseColumns = names.slice();
      renderIndexes(res.indexes);

      // 未指定防重键时，把索引名空着，交给用户点选
      hint.textContent =
        "共 " + names.length + " 列，" + (res.indexes ? res.indexes.length : 0) +
        " 个唯一索引，约 " +
        (res.row_count === null || res.row_count === undefined ? "未知" : res.row_count) + " 行。";
      return res;
    } catch (err) {
      hint.textContent = "";
      DC.toast(err.message, "error");
      return null;
    } finally {
      // 无论成功失败都算「这次加载结束」：打开接口后的判定要等它
      inspectDone = true;
    }
  }

  /* ---------------- 列表 ---------------- */

  async function loadList() {
    try {
      var res = await DC.api("/admin/api/entity/list");
      var tbody = document.querySelector("#entity-list tbody");
      var all = res.items || [];
      // 每个项目标签下只显示属于该项目的接口
      var items = ACTIVE_PROJECT
        ? all.filter(function (e) { return (e.project || "未分类") === ACTIVE_PROJECT; })
        : all;
      // 再按「模块」下拉筛选（空 = 全部模块）
      renderModuleFilter(items);
      if (ACTIVE_MODULE) {
        items = items.filter(function (e) { return moduleOf(e) === ACTIVE_MODULE; });
      }
      ENTITY_ITEMS = items;
      if (!items.length) {
        tbody.innerHTML =
          '<tr><td colspan="7" class="muted" style="padding:20px;text-align:center">' +
          (ACTIVE_MODULE
            ? "模块「" + esc(ACTIVE_MODULE) + "」下没有接口。" +
              '<button type="button" class="picker-link" id="btn-clear-module">显示全部模块</button>'
            : "该项目下还没有接口。点上方「+ 新建接口」添加。") +
          "</td></tr>";
        var clr = document.getElementById("btn-clear-module");
        if (clr) {
          clr.addEventListener("click", function () {
            ACTIVE_MODULE = "";
            loadList();
          });
        }
        updateBatchBar();
        return;
      }
      tbody.innerHTML = items
        .map(function (e) {
          var checked = SELECTED[e.name] ? " checked" : "";
          var rowSel = SELECTED[e.name] ? " class='row-selected'" : "";
          return "<tr" + rowSel + " data-row='" + esc(e.name) + "'>" +
            "<td class='col-check'><input type='checkbox' class='row-check' data-check='" +
              esc(e.name) + "'" + checked + "></td>" +
            "<td><a href='#' data-name='" + esc(e.name) + "' class='edit-link'><strong>" + esc(e.name) + "</strong></a></td>" +
            "<td>" + esc(e.module) + "</td>" +
            "<td>" + (e.connection_name ? '<span class="tag tag--key">' + esc(e.connection_name) + "</span>" : '<span class="muted">—</span>') + "</td>" +
            "<td>" + (e.identity_key.length ? esc(e.identity_key.join(", ")) : '<span class="muted">无</span>') + "</td>" +
            "<td>" + (e.allow_save ? '<span class="tag tag--ok">开</span>' : '<span class="tag tag--off">关</span>') + "</td>" +
            "<td><button class='btn btn-sm' data-edit='" + esc(e.name) + "'>编辑</button></td>" +
            "</tr>";
        })
        .join("");
      tbody.querySelectorAll("[data-row]").forEach(function (tr) {
        // 勾选后可直接把整行拖到项目标签上完成迁移
        bindRowDrag(tr, tr.dataset.row);
      });
      tbody.querySelectorAll("[data-edit], .edit-link").forEach(function (el) {
        el.addEventListener("click", function (ev) {
          ev.preventDefault();
          loadEntity(el.dataset.edit || el.dataset.name);
        });
      });
      tbody.querySelectorAll("[data-check]").forEach(function (cb) {
        cb.addEventListener("change", function () {
          var name = cb.dataset.check;
          if (cb.checked) {
            SELECTED[name] = true;
          } else {
            delete SELECTED[name];
          }
          cb.closest("tr").classList.toggle("row-selected", cb.checked);
          updateBatchBar();
        });
      });
      updateBatchBar();
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  /* ---------------- 配置面板显隐 ---------------- */

  /* ---------------- 字段设置折叠区 ---------------- */

  /** 展开/收起字段明细设置（联合主键、字段权限、排序、自动填等）。 */
  function setAdvanced(open) {
    var box = document.getElementById("advanced-fields");
    var btn = document.getElementById("btn-toggle-adv");
    if (!box || !btn) return;
    box.hidden = !open;
    btn.setAttribute("aria-expanded", open ? "true" : "false");
    btn.title = open ? "收起字段明细设置" : "展开字段明细设置";
  }

  function isAdvancedOpen() {
    var box = document.getElementById("advanced-fields");
    return !!(box && !box.hidden);
  }

  function showFormPanel() {
    var card = document.getElementById("form-card");
    var ph = document.getElementById("form-placeholder");
    if (card) card.hidden = false;
    if (ph) ph.hidden = true;
  }

  function hideFormPanel() {
    var card = document.getElementById("form-card");
    var ph = document.getElementById("form-placeholder");
    if (card) card.hidden = true;
    if (ph) ph.hidden = false;
  }

  /* ---------------- 项目 Tab ---------------- */

  var PROJECTS = [];          // [{name, count}]
  var OPEN_TABS = [];         // 已打开的项目 tab（按打开顺序）
  var ACTIVE_PROJECT = null;  // 当前项目

  /* ---------------- 项目标签持久化 ----------------
   * 打开哪些项目标签、当前停在哪个，要跨刷新/重开浏览器保留。
   * 存在 localStorage（每个浏览器各自记住），不写服务端：
   * 这是"我这台机器上次看到哪"的偏好，不该影响别人。
   * 存的是项目名数组 + 当前项目名；项目被删/改名后由 loadProjects() 校正。
   */
  var LS_TABS = "dc.entity.tabs";
  var LS_ACTIVE = "dc.entity.activeProject";

  function readLS(key) {
    try { return localStorage.getItem(key); } catch (e) { return null; }
  }
  function writeLS(key, value) {
    try { localStorage.setItem(key, value); } catch (e) { /* 隐私模式等忽略 */ }
  }

  /** 读取上次打开的项目标签；非法/空返回 null */
  function loadTabsFromStorage() {
    var raw = readLS(LS_TABS);
    if (!raw) return null;
    try {
      var arr = JSON.parse(raw);
      if (!Array.isArray(arr)) return null;
      arr = arr.filter(function (n) { return typeof n === "string" && n; });
      return arr.length ? arr : null;
    } catch (e) {
      return null;
    }
  }

  /** 把当前标签状态写回本地存储（每次开/关/切都调用） */
  function persistTabs() {
    writeLS(LS_TABS, JSON.stringify(OPEN_TABS));
    if (ACTIVE_PROJECT) writeLS(LS_ACTIVE, ACTIVE_PROJECT);
  }

  function projectTabsBox() { return document.getElementById("project-tabs"); }

  function projectPrefix(project) {
    return project && project !== "未分类" ? project + "_" : "";
  }

  function updateProjectNamePreview() {
    var proj = (document.getElementById("inp-project").value || "").trim();
    var name = (form.elements.name.value || "").trim();
    var hint = document.getElementById("name-preview-hint");
    if (!hint) return;
    if (!proj || !name) {
      hint.textContent = "";
      return;
    }
    // 「未分类」是兜底项目，不加前缀
    var finalName =
      proj === "未分类" || name.indexOf(proj + "_") === 0 ? name : proj + "_" + name;
    hint.innerHTML = "保存后名称：" + "<code>" + esc(finalName) + "</code>";
  }

  function renderProjectTabs() {
    var box = projectTabsBox();
    if (!box) return;
    if (!OPEN_TABS.length) {
      box.innerHTML = '<span class="muted" style="padding:8px">请从右侧「＋ 项目」打开一个项目</span>';
      return;
    }
    box.innerHTML = OPEN_TABS.map(function (name) {
      var info = PROJECTS.filter(function (p) { return p.name === name; })[0];
      var count = info ? info.count : 0;
      var active = name === ACTIVE_PROJECT ? " active" : "";
      var closable = OPEN_TABS.length > 1;
      return (
        '<div class="project-tab' + active + '" data-tab="' + esc(name) + '" title="双击可重命名">' +
        '<span class="tab-name">' + esc(name) + "</span>" +
        '<span class="tab-count">' + count + "</span>" +
        (closable
          ? '<button type="button" class="tab-close" data-close="' + esc(name) + '" title="关闭">×</button>'
          : "") +
        "</div>"
      );
    }).join("");

    box.querySelectorAll(".project-tab").forEach(function (tab) {
      var name = tab.dataset.tab;
      tab.addEventListener("click", function (ev) {
        if (ev.target.dataset && ev.target.dataset.close) return;
        switchProject(name);
      });
      tab.addEventListener("dblclick", function (ev) {
        if (ev.target.dataset && ev.target.dataset.close) return;
        renameProjectDialog(name);
      });
    });
    box.querySelectorAll("[data-close]").forEach(function (btn) {
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        closeTab(btn.dataset.close);
      });
    });
    // 标签渲染完后重新挂拖放目标（勾选接口拖过来即迁移）
    bindTabDropTargets();
  }

  async function loadProjects() {
    try {
      var res = await DC.api("/admin/api/project/list");
      PROJECTS = res.items || [];
      var known = {};
      PROJECTS.forEach(function (p) { known[p.name] = true; });

      // 1) 从未打开过：用上次保存在本地的标签，过滤掉已被删除/改名的项目
      if (!OPEN_TABS.length) {
        var saved = loadTabsFromStorage();
        var restored = saved ? saved.filter(function (n) { return known[n]; }) : [];
        OPEN_TABS = restored;
      }

      // 2) 仍然没有：打开上次停留的项目，再不行才退回第一个
      if (!OPEN_TABS.length) {
        var savedActive = readLS(LS_ACTIVE);
        if (savedActive && known[savedActive]) OPEN_TABS = [savedActive];
        else OPEN_TABS = [PROJECTS[0] ? PROJECTS[0].name : "未分类"];
      }

      // 3) 当前项目：优先恢复上次停留的那个
      var savedActive2 = readLS(LS_ACTIVE);
      if (savedActive2 && OPEN_TABS.indexOf(savedActive2) >= 0) {
        ACTIVE_PROJECT = savedActive2;
      }
      // 当前 tab 不在已打开列表里（项目被删/保存值失效）时回退到第一个
      if (!ACTIVE_PROJECT || OPEN_TABS.indexOf(ACTIVE_PROJECT) < 0) {
        ACTIVE_PROJECT = OPEN_TABS[0] || null;
      }
      persistTabs();
      renderProjectTabs();
      renderPickerList();
      renderBatchProjects();
    } catch (err) {
      var box = projectTabsBox();
      if (box) box.innerHTML = '<span class="muted" style="padding:8px">' + esc(err.message) + "</span>";
    }
  }

  function renderPickerList() {
    var list = document.getElementById("project-picker-list");
    if (!list) return;
    var kw = (document.getElementById("project-search").value || "").trim().toLowerCase();
    var items = PROJECTS.filter(function (p) {
      return !kw || p.name.toLowerCase().indexOf(kw) !== -1;
    });
    if (!items.length) {
      list.innerHTML = '<div class="muted" style="padding:10px;text-align:center">没有匹配的项目</div>';
      return;
    }
    list.innerHTML = items.map(function (p) {
      var opened = OPEN_TABS.includes(p.name) ? " ✓" : "";
      return (
        '<div class="project-option" data-open="' + esc(p.name) + '">' +
        '<span class="po-name">' + esc(p.name) + opened + "</span>" +
        '<span class="po-count">' + p.count + " 个接口</span>" +
        "</div>"
      );
    }).join("");
    list.querySelectorAll("[data-open]").forEach(function (el) {
      el.addEventListener("click", function () {
        openTab(el.dataset.open);
        closePicker();
      });
    });
  }

  function openTab(name) {
    if (!OPEN_TABS.includes(name)) OPEN_TABS.push(name);
    switchProject(name);
  }

  function closeTab(name) {
    if (OPEN_TABS.length <= 1) {
      DC.toast("最后一个项目标签不能关闭", "error");
      return;
    }
    OPEN_TABS = OPEN_TABS.filter(function (n) { return n !== name; });
    if (ACTIVE_PROJECT === name) {
      ACTIVE_PROJECT = OPEN_TABS[OPEN_TABS.length - 1];
      persistTabs();
      renderProjectTabs();
      loadList();
      resetForm();
      return;
    }
    persistTabs();
    renderProjectTabs();
  }

  function switchProject(name) {
    ACTIVE_PROJECT = name;
    persistTabs();
    SELECTED = {};
    ENTITY_ITEMS = [];
    // 模块筛选只在当前项目内有效：切项目必须重置，
    // 否则会带着上个项目的模块名去筛新项目，结果必然为空
    ACTIVE_MODULE = "";
    renderProjectTabs();
    // 切换项目后：收起配置面板、清空表单、只显示该项目的接口
    hideFormPanel();
    resetForm();
    loadList();
    renderBatchProjects();
    var title = document.getElementById("project-title");
    if (title) title.textContent = "项目：" + name + " · 接口列表";
  }

  async function renameProjectDialog(oldName) {
    var newName = window.prompt(
      "重命名项目「" + oldName + "」\n\n" +
      "该项目下所有接口的名称前缀会同步更新。\n" +
      "若改名后出现重名，将整批拒绝，不做任何修改。",
      oldName
    );
    if (newName === null) return;
    newName = newName.trim();
    if (!newName || newName === oldName) return;

    try {
      var res = await DC.api(
        "/admin/api/project/rename?old=" + encodeURIComponent(oldName) +
          "&new=" + encodeURIComponent(newName),
        { method: "POST" }
      );
      if (res.success) {
        DC.toast(res.message || "已改名", "ok");
        OPEN_TABS = OPEN_TABS.map(function (n) { return n === oldName ? newName : n; });
        if (ACTIVE_PROJECT === oldName) ACTIVE_PROJECT = newName;
        persistTabs();
        await loadProjects();
        switchProject(newName);
      } else {
        var conflicts = (res.details && res.details.conflicts) || [];
        if (conflicts.length) {
          var lines = conflicts.slice(0, 10).map(function (c) {
            return "  " + c.from + " → " + c.to + "（" + c.reason + "）";
          }).join("\n");
          window.alert("改名失败，未做任何修改。\n\n冲突：" + "\n" + lines);
        } else {
          DC.toast(res.message || "改名失败", "error");
        }
      }
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  async function createProjectDialog() {
    var name = window.prompt("新建项目\n\n项目名不能包含下划线（它是接口名的分隔符）", "");
    if (name === null) return;
    name = name.trim();
    if (!name) return;
    try {
      var res = await DC.api("/admin/api/project/create?name=" + encodeURIComponent(name), {
        method: "POST"
      });
      if (res.success) {
        DC.toast(res.message || "已创建", "ok");
        await loadProjects();
        openTab(name);
        closePicker();
      } else {
        DC.toast(res.message || "创建失败", "error");
      }
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  function closePicker() {
    var picker = document.getElementById("project-picker");
    if (picker) picker.hidden = true;
  }

  (function initProjectUI() {
    var btn = document.getElementById("btn-project-picker");
    var picker = document.getElementById("project-picker");
    if (btn && picker) {
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        picker.hidden = !picker.hidden;
        if (!picker.hidden) {
          document.getElementById("project-search").value = "";
          renderPickerList();
          document.getElementById("project-search").focus();
        }
      });
    }
    var search = document.getElementById("project-search");
    if (search) search.addEventListener("input", renderPickerList);
    var newBtn = document.getElementById("btn-new-project");
    if (newBtn) newBtn.addEventListener("click", createProjectDialog);
    document.addEventListener("click", function (ev) {
      if (!picker || picker.hidden) return;
      if (!picker.contains(ev.target) && ev.target.id !== "btn-project-picker") closePicker();
    });
  })();

  /* ---------------- 批量设置数据库连接 ---------------- */

  var ENTITY_ITEMS = [];
  var SELECTED = {};
  var BATCH_CONNS = [];

  /**
   * 当前生效的「模块」筛选值（空字符串 = 全部模块）。
   *
   * 模块（module）是项目内的业务区块标签，与 project 是两个层级：
   *   project = erp          ← 项目（顶部标签页）
   *   module  = 付款申请      ← 项目内的业务区块
   * 所以筛选只在**当前项目内**进行，切换项目时重置，避免出现"选着 A 项目的模块、
   * 却在 B 项目页面里看不到任何数据"的困惑。
   */
  var ACTIVE_MODULE = "";

  /** 取接口的模块名；空值统一归入「未分类」，与 /admin/api/modules 的口径一致。 */
  function moduleOf(e) {
    var m = (e && e.module ? String(e.module) : "").trim();
    return m || "未分类";
  }

  /**
   * 用当前项目下的接口重建「模块」下拉选项。
   *
   * 两个细节：
   *   · 只剩一个模块时隐藏整个下拉——没有筛选余地，留着只是占位；
   *   · 选项按模块名排序，并带上该模块的接口条数，方便判断筛选后的结果规模。
   * 选项来源是**当前项目的接口列表**而不是 /admin/api/modules：
   * 后者是全库维度，会把别的项目的模块也列进来，造成空筛选。
   */
  function renderModuleFilter(items) {
    var wrap = document.getElementById("module-filter-wrap");
    var sel = document.getElementById("sel-module-filter");
    if (!wrap || !sel) return;

    var counts = {};
    (items || []).forEach(function (e) {
      var m = moduleOf(e);
      counts[m] = (counts[m] || 0) + 1;
    });
    var mods = Object.keys(counts).sort(function (a, b) {
      return a.localeCompare(b, "zh-Hans-CN");
    });

    // 当前筛选值已不存在（模块被改名/删空，或换了项目）时回落到"全部"
    if (ACTIVE_MODULE && counts[ACTIVE_MODULE] === undefined) {
      ACTIVE_MODULE = "";
    }

    if (mods.length <= 1) {
      wrap.hidden = true;
      return;
    }
    wrap.hidden = false;
    sel.innerHTML =
      '<option value="">全部模块（' + (items || []).length + "）</option>" +
      mods.map(function (m) {
        return (
          '<option value="' + esc(m) + '">' + esc(m) +
          "（" + counts[m] + "）</option>"
        );
      }).join("");
    sel.value = ACTIVE_MODULE;
    // 正在筛选时给下拉加醒目样式，避免用户误以为列表就是全部
    sel.classList.toggle("is-filtering", !!ACTIVE_MODULE);
  }

(function bindModuleFilter() {
    var sel = document.getElementById("sel-module-filter");
    if (!sel) return;
    sel.addEventListener("change", function () {
      ACTIVE_MODULE = sel.value || "";
      loadList();
    });
  })();

  function selectedNames() {
    return Object.keys(SELECTED).filter(function (n) { return SELECTED[n]; });
  }

  function updateBatchBar() {
    var n = selectedNames().length;
    var countEl = document.getElementById("batch-count");
    if (countEl) countEl.textContent = String(n);
    var all = document.getElementById("chk-all");
    if (all) {
      all.checked = ENTITY_ITEMS.length > 0 && n === ENTITY_ITEMS.length;
      all.indeterminate = n > 0 && n < ENTITY_ITEMS.length;
    }
  }

  async function loadBatchConnections() {
    try {
      var res = await DC.api("/admin/api/connection/list");
      BATCH_CONNS = res.items || [];
      var sel = document.getElementById("sel-batch-conn");
      if (!sel) return;
      sel.innerHTML =
        '<option value="">（选择连接）</option>' +
        BATCH_CONNS.map(function (c) {
          var off = c.enabled ? "" : "（已停用）";
          return '<option value="' + esc(c.name) + '">' + esc(c.name) + off + "</option>";
        }).join("");
    } catch (e) { /* 忽略 */ }
  }

  async function applyBatchConnection() {
    var names = selectedNames();
    if (!names.length) {
      DC.toast("请先勾选要设置的数据表接口", "error");
      return;
    }
    var target = document.getElementById("sel-batch-conn").value;
    if (!target) {
      DC.toast("请先选择目标连接", "error");
      return;
    }
    var ok = window.confirm(
      "将 " + names.length + " 个接口切换到连接「" + target + "」？\n\n" +
      names.join("、")
    );
    if (!ok) return;

    var btn = document.getElementById("btn-batch-apply");
    btn.disabled = true;
    try {
      var res = await DC.api(
        "/admin/api/entity/set-connection?connection_name=" + encodeURIComponent(target),
        { method: "POST", body: names }
      );
      if (res.success) {
        DC.toast(res.message || "已切换", "ok");
        SELECTED = {};
        await loadList();
        await loadBatchConnections();
        // 当前编辑的接口也在受影响范围内：必须整条重载，
        // 让「已保存的连接」和打开时的快照都跟着更新。
        // 否则下次打开该接口会用旧连接判定，把按钮永久锁死。
        var cur = (form.elements.name.value || "").trim();
        if (cur && names.indexOf(cur) !== -1) {
          await loadEntity(cur);
        }
      } else {
        // 整批未改动：把失败清单摊开给用户看，不要只丢一句 toast
        DC.toast(res.message || "切换失败", "error");
        showBatchFailures(res.failures || []);
      }
    } catch (err) {
      DC.toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  /**
   * 批量切换失败：把每个接口的失败原因摊给用户看。
   * 整批未落库，所以要明确告知「一个都没改」。
   */
  function showBatchFailures(failures) {
    if (!failures.length) return;
    var lines = failures.map(function (f) {
      var msgs = (f.issues || []).map(function (i) { return i.message; });
      return "· " + f.name + (f.physical_object ? "（" + f.physical_object + "）" : "") +
        "：" + (msgs.join("；") || "校验未通过");
    });
    window.alert(
      "以下 " + failures.length + " 个接口无法切换到目标连接，整批未做任何改动：\n\n" +
      lines.join("\n")
    );
  }

  /* ---------------- 迁移接口到其他项目 ---------------- */
  /**
   * 把选中的接口迁移到目标项目。
   * 接口名前缀会随项目自动改写（如 erp_银行日志 → 付款管理_银行日志），
   * 撞名时后端整批拒绝，这里只负责提示。
   */
  async function moveSelectedToProject(target, names, copy) {
    names = names || selectedNames();
    if (!names.length) {
      DC.toast(copy ? "请先勾选要复制的数据接口" : "请先勾选要迁移的数据接口", "error");
      return;
    }
    if (!target) return;
    // 复制到当前项目没有意义（副本会与原名冲突）；移动则提示已在该项目
    if (target === ACTIVE_PROJECT && !copy) {
      DC.toast("接口已经在项目「" + target + "」下", "error");
      return;
    }
    var ok = window.confirm(
      copy
        ? "把 " + names.length + " 个接口「复制」到项目「" + target + "」？\n\n" +
          names.slice(0, 10).join("、") + (names.length > 10 ? " 等" : "") +
          "\n\n原接口保留不动，新项目下会生成一套带新前缀的副本；若撞名将整批不复制。"
        : "将 " + names.length + " 个接口迁移到项目「" + target + "」？\n\n" +
          names.slice(0, 10).join("、") + (names.length > 10 ? " 等" : "") +
          "\n\n接口名的项目前缀会同步改写；若撞名将整批不迁移。"
    );
    if (!ok) return;

    try {
      var url = "/admin/api/project/move?project=" + encodeURIComponent(target) +
        (copy ? "&copy=true" : "");
      var res = await DC.api(url, { method: "POST", body: names });
      if (res.success) {
        DC.toast(res.message || (copy ? "已复制" : "已迁移"), "ok");
        SELECTED = {};
        await loadProjects();
        if (OPEN_TABS.indexOf(target) === -1) OPEN_TABS.push(target);
        switchProject(target);
      }
    } catch (err) {
      var conflicts = (err.details && err.details.conflicts) || [];
      if (conflicts.length) {
        var lines = conflicts.slice(0, 10).map(function (c) {
          return "  " + c.from + " → " + c.to + "（" + c.reason + "）";
        }).join("\n");
        window.alert((copy ? "复制" : "迁移") + "失败，未做任何改动。\n\n冲突：\n" + lines);
      } else {
        DC.toast(err.message, "error");
      }
    }
  }

  /**
   * 给项目标签绑定拖放：把表格里勾选的接口拖到某个标签上完成迁移。
   * 拖拽体里放的是 label 自定义类型，避免与浏览器默认的文本拖拽混淆。
   */
  function bindTabDropTargets() {
    var box = projectTabsBox();
    if (!box) return;
    var tabs = box.querySelectorAll(".project-tab");
    tabs.forEach(function (tab) {
      var target = tab.dataset.tab;

      tab.addEventListener("dragover", function (ev) {
        if (target === ACTIVE_PROJECT) return; // 拖到自己身上无意义
        ev.preventDefault();
        ev.dataTransfer.dropEffect = "move";
        tab.classList.add("drop-hover");
      });
      tab.addEventListener("dragleave", function () {
        tab.classList.remove("drop-hover");
      });
      tab.addEventListener("drop", function (ev) {
        ev.preventDefault();
        tab.classList.remove("drop-hover");
        var names = [];
        try {
          names = JSON.parse(ev.dataTransfer.getData("text/plain") || "[]");
        } catch (e) {
          names = [];
        }
        if (!names.length) names = selectedNames();
        // 拖放同样遵循批量栏里的「复制」勾选状态
        var copyChk = document.getElementById("chk-copy");
        moveSelectedToProject(target, names, !!(copyChk && copyChk.checked));
      });
    });
  }

  /** 让勾选中的行可拖动；拖动时把已选接口名放进 dataTransfer。 */
  function bindRowDrag(tr, name) {
    tr.setAttribute("draggable", "true");
    tr.addEventListener("dragstart", function (ev) {
      var names = selectedNames();
      // 拖动未勾选的行时，自动把它纳入本次迁移
      if (names.indexOf(name) === -1) names = [name];
      SELECTED[name] = true;
      names = selectedNames();
      ev.dataTransfer.effectAllowed = "move";
      ev.dataTransfer.setData("text/plain", JSON.stringify(names));
    });
  }

  /** 批量栏的项目下拉：只列「除了当前项目以外」的项目，避免原地迁移。 */
  function renderBatchProjects() {
    var sel = document.getElementById("sel-batch-project");
    if (!sel) return;
    var opts = PROJECTS.filter(function (p) {
      return p.name !== ACTIVE_PROJECT;
    });
    sel.innerHTML =
      '<option value="">（选择项目）</option>' +
      opts.map(function (p) {
        return (
          '<option value="' + esc(p.name) + '">' + esc(p.name) +
          "（" + p.count + "）</option>"
        );
      }).join("");
  }

  (function initBatch() {
    var all = document.getElementById("chk-all");
    if (all) {
      all.addEventListener("change", function () {
        SELECTED = {};
        if (all.checked) {
          ENTITY_ITEMS.forEach(function (e) { SELECTED[e.name] = true; });
        }
        loadList();
      });
    }
    var selNone = document.getElementById("btn-select-none");
    if (selNone) {
      selNone.addEventListener("click", function () {
        SELECTED = {};
        loadList();
      });
    }
    var selAll = document.getElementById("btn-select-all");
    if (selAll) {
      selAll.addEventListener("click", function () {
        ENTITY_ITEMS.forEach(function (e) { SELECTED[e.name] = true; });
        loadList();
      });
    }
    var apply = document.getElementById("btn-batch-apply");
    if (apply) apply.addEventListener("click", applyBatchConnection);

    var moveBtn = document.getElementById("btn-batch-move");
    if (moveBtn) {
      moveBtn.addEventListener("click", function () {
        var sel = document.getElementById("sel-batch-project");
        var copyChk = document.getElementById("chk-copy");
        moveSelectedToProject(sel ? sel.value : "", null, !!(copyChk && copyChk.checked));
      });
    }
    // 勾选「复制」时按钮文案跟着变，避免误操作
    var copyChk2 = document.getElementById("chk-copy");
    if (copyChk2) {
      copyChk2.addEventListener("change", function () {
        if (moveBtn) moveBtn.textContent = copyChk2.checked ? "复制" : "迁移";
      });
    }
  })();

  /* ---------------- 表单 ---------------- */

  function setChecked(name, value) {
    var el = form.elements[name];
    if (el) el.checked = !!value;
  }

  /** 解析 SQL 视图的列：调后端执行一次查询语句，返回列名并刷新勾选区。 */
  async function parseSqlColumns(silent) {
    var sql = (document.getElementById("inp-sql").value || "").trim();
    var box = document.getElementById("sql-columns");
    var hint = document.getElementById("inspect-hint");
    if (!sql) {
      if (!silent) DC.toast("请先填写查询语句", "error");
      return null;
    }
    var connName = (form.elements.connection_name.value || "").trim();
    if (hint) hint.textContent = "正在解析列…";
    if (box) { box.hidden = true; box.className = "sql-columns"; }

    try {
      var res = await DC.api(
        "/admin/api/sql/parse?sql_text=" + encodeURIComponent(sql) +
          "&connection=" + encodeURIComponent(connName),
        { method: "POST" }
      );
      var cols = res.columns || [];
      if (box) {
        box.hidden = false;
        box.className = "sql-columns";
        box.innerHTML =
          "<div><b>解析出 " + cols.length + " 列</b>（" + esc(res.db_type || "") + "）</div>" +
          '<div style="margin-top:4px">' +
          cols.map(function (c) { return '<span class="col-chip">' + esc(c) + "</span>"; }).join("") +
          "</div>";
      }
      if (hint) hint.textContent = "已解析出 " + cols.length + " 列；保存时会再次校验。";
      // 把解析结果填进字段勾选区。
      // 可读字段默认「全部勾选」——SQL 视图的列就是这句查询产出的列，
      // 没有理由逐个去点；用户想排除敏感列时可以自己取消勾选。
      var prevReadable = currentSelected("readable_columns");
      var readable = cols.filter(function (c) { return prevReadable.indexOf(c) >= 0; });
      if (!readable.length) readable = cols.slice();
      setColumns(cols, {
        readable_columns: readable,
        writable_columns: currentSelected("writable_columns"),
        required_columns: currentSelected("required_columns"),
        identity_key: currentSelected("identity_key"),
        dedup_key: currentSelected("dedup_key")
      });
      return cols;
    } catch (err) {
      if (box) {
        box.hidden = false;
        box.className = "sql-columns err";
        box.textContent = "解析失败：" + (err.message || "未知错误");
      }
      if (hint) hint.textContent = "";
      if (!silent) DC.toast(err.message || "解析失败", "error");
      return null;
    }
  }

  /** 取某个多选区的当前选中项（用于解析后保留用户已做的调整）。 */
  function currentSelected(key) {
    try {
      return selectedOf(key) || [];
    } catch (e) {
      return [];
    }
  }

  /** 数据来源模式：table=物理表，sql=SQL 查询（只读临时表）。 */
  function setSourceMode(mode) {
    var isSql = mode === "sql";
    var fObj = document.getElementById("field-object");
    var fSql = document.getElementById("field-sql");
    if (fObj) fObj.hidden = isSql;
    if (fSql) fSql.hidden = !isSql;
    document.querySelectorAll("#src-mode-tabs .object-tab").forEach(function (btn) {
      btn.classList.toggle("active", btn.dataset.src === mode);
    });
    // SQL 模式才有「解析列」按钮；物理表靠选表自动加载
    var parseBtn = document.getElementById("btn-parse-sql");
    if (parseBtn) parseBtn.hidden = !isSql;
    var colsBox = document.getElementById("sql-columns");
    if (colsBox && !isSql) colsBox.hidden = true;
    // SQL 视图只读：把「存 / 删」强制关掉并禁用，避免用户以为能写
    ["allow_save", "allow_delete"].forEach(function (k) {
      var el = form.elements[k];
      if (!el) return;
      if (isSql) {
        el.checked = false;
        el.disabled = true;
      } else {
        el.disabled = false;
      }
    });
    var hint = document.getElementById("inspect-hint");
    if (hint && isSql) {
      hint.textContent = "填写查询语句后点「解析列」，保存时会再次校验。";
    }
  }

  (function initSourceMode() {
    var box = document.getElementById("src-mode-tabs");
    if (box) {
      box.querySelectorAll(".object-tab").forEach(function (btn) {
        btn.addEventListener("click", function () {
          setSourceMode(btn.dataset.src);
        });
      });
    }
    var parseBtn = document.getElementById("btn-parse-sql");
    if (parseBtn) parseBtn.addEventListener("click", function () { parseSqlColumns(false); });
    // SQL 框里 Ctrl+Enter 也能触发解析
    var sqlBox = document.getElementById("inp-sql");
    if (sqlBox) {
      sqlBox.addEventListener("keydown", function (ev) {
        if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
          ev.preventDefault();
          parseSqlColumns(false);
        }
      });
    }
  })();

  async function fillForm(e) {
    var el = form.elements;
    el.name.value = e.name || "";
    if (el.project) el.project.value = e.project || "未分类";
    el.module.value = e.module || "";
    el.connection_name.value = e.connection_name || "default";
    el.physical_object.value = e.physical_object || "";
    document.getElementById("inp-sql").value = e.sql_text || "";
    // SQL 视图：切到 SQL 模式；否则物理表模式
    setSourceMode(e.sql_text ? "sql" : "table");
    document.getElementById("inp-dedup-index").value = e.dedup_index || "";
    document.getElementById("sel-dedup-action").value = e.dedup_action || "拒绝";
    document.getElementById("inp-order").value = e.default_order || "";
    document.getElementById("inp-version").value = e.version_column || "";
    document.getElementById("inp-autofill").value =
      e.auto_fill && Object.keys(e.auto_fill).length ? JSON.stringify(e.auto_fill, null, 2) : "";
    el.description.value = e.description || "";
    setChecked("allow_query", e.allow_query);
    setChecked("allow_save", e.allow_save);
    setChecked("allow_delete", e.allow_delete);
    setChecked("enabled", e.enabled);
    document.getElementById("inp-id").value = e.id == null ? "" : String(e.id);
    document.getElementById("form-title").textContent = "编辑接口：" + e.name;

    // 记住「已保存的连接」与数据来源标识：只有用户真的换到别的连接，才算连接变更。
    savedConnName = e.connection_name || "default";
    savedObject = (e.physical_object || "").trim();
    savedSql = (e.sql_text || "").trim();
    // 与 setSourceMode 的判定保持一致（有 sql_text 就是 SQL 视图）
    savedMode = e.sql_text ? "sql" : "table";

    // 打开时的快照必须等 inspect() 真正跑完再拍：
    // inspect 是异步的，若在它之前就取，currentColumns 还是上一条接口的列
    // （甚至空数组），savedSnapshot 也会取到上一条接口的勾选。这样切连接时
    // 拿空快照去恢复，就会把本接口的勾选全部清空。
    await inspect(e.physical_object, {
      identity_key: e.identity_key,
      dedup_key: e.dedup_key,
      readable_columns: e.readable_columns,
      writable_columns: e.writable_columns,
      required_columns: e.required_columns
    });
    // 只有真的拿到了列才拍快照：inspect 失败（表不存在 / 连不上）时
    // currentColumns 可能是空的，拿空快照去恢复会把勾选清空。
    if (currentColumns.length) {
      savedSnapshot = takeSnapshot();
      savedColumns = currentColumns.slice();
    } else {
      savedSnapshot = null;
      savedColumns = [];
    }
  }

  async function loadEntity(name) {
    try {
      var res = await DC.api("/admin/api/entity/" + encodeURIComponent(name));
      if (!res.success) {
        DC.toast(res.message || "读取失败", "error");
        return;
      }
      showFormPanel();
      await fillForm(res.entity);
      // 查看已有配置：字段设置默认收起，需要时手动展开
      setAdvanced(false);
      // 打开接口就用已存的连接判定一次：表还在不在、列还对不对得上。
      // 不通过则锁定保存按钮，绝不清空用户的列配置。
      await checkOnOpen();
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  /**
   * 打开接口时判定一次。等表结构加载完（勾选区就是按它渲染的）再判，
   * 否则会把「还没加载出来的列」误报成缺失。
   */
  async function checkOnOpen() {
    await waitForInspect();
    if (!savedConnName) {
      setConnCheck(null);
      return;
    }
    await runConnCheck(savedConnName);
  }

  function waitForInspect(timeoutMs) {
    return new Promise(function (resolve) {
      var waited = 0;
      var step = 100;
      var limit = timeoutMs || 8000;
      if (inspectDone) return resolve();
      var timer = setInterval(function () {
        waited += step;
        if (inspectDone || waited >= limit) {
          clearInterval(timer);
          resolve();
        }
      }, step);
    });
  }

  function resetForm() {
    form.reset();

    // 全部可编辑字段逐一清空。form.reset() 对动态赋值的 textarea 无效，
    // 漏清会残留上一条配置的内容（自动填、排序、版本列、说明等）。
    ["name", "module", "physical_object", "default_order", "version_column",
     "description", "dedup_index"].forEach(function (k) {
      if (form.elements[k]) form.elements[k].value = "";
    });
    var sqlBox = document.getElementById("inp-sql");
    if (sqlBox) sqlBox.value = "";
    // 新建默认是物理表模式
    setSourceMode("table");
    document.getElementById("inp-id").value = "";
    document.getElementById("inp-dedup-index").value = "";
    document.getElementById("inp-order").value = "";
    document.getElementById("inp-version").value = "";
    document.getElementById("inp-autofill").value = "";
    document.getElementById("sel-dedup-action").value = "拒绝";

    // 项目：跟随当前 tab
    var projEl = document.getElementById("inp-project");
    if (projEl) projEl.value = ACTIVE_PROJECT || "";

    // 新建接口默认使用「默认连接」；未设置则退回第一个可用连接
    var connSel = form.elements.connection_name;
    if (DEFAULT_CONNECTION) {
      connSel.value = DEFAULT_CONNECTION;
    } else if (connSel.options.length) {
      connSel.selectedIndex = 0;
    }
    savedConnName = "";
    savedSnapshot = null;
    savedColumns = [];
    savedMode = "table";
    savedObject = "";
    savedSql = "";
    inspectDone = false;
    COLUMN_TYPES = [];

    document.getElementById("form-title").textContent = "新建接口";
    issueBox.innerHTML = "";
    setConnCheck(null);
    indexPicker.hidden = true;
    currentColumns = [];
    baseColumns = [];
    Object.keys(PICKERS).forEach(function (k) {
      PICKERS[k].clear();
    });
    document.getElementById("inspect-hint").textContent =
      "选择物理对象后自动加载字段与唯一索引。";
    ["sum-identity", "sum-dedup", "sum-readable", "sum-writable", "sum-required"].forEach(function (id) {
      document.getElementById(id).innerHTML = '<span class="muted">未选择</span>';
    });
    updateProjectNamePreview();

    // 关掉可能还开着的 AI 弹窗，避免下次新建时残留上次结果
    if (typeof closeAIModal === "function") closeAIModal();
  }

  /* ---------------- 保存 ---------------- */

  // 切换连接 = 判定 + 保留配置（一次性绑定，重置表单不会重复绑定）
  var connSelEl = form.elements.connection_name;
  if (connSelEl && !connSelEl.dataset.bound) {
    connSelEl.dataset.bound = "1";
    connSelEl.addEventListener("change", function () {
      onConnectionChanged();
    });
  }

  function collect() {
    var el = form.elements;
    var autoFillRaw = (document.getElementById("inp-autofill").value || "").trim();
    var autoFill = {};
    if (autoFillRaw) {
      try {
        autoFill = JSON.parse(autoFillRaw);
      } catch (e) {
        throw new Error("自动填不是合法 JSON");
      }
    }
    var readable = selectedOf("readable_columns");
    var idRaw = (document.getElementById("inp-id").value || "").trim();
    // 数据来源以「界面当前模式」为准，不能只看 SQL 框里有没有残留文字：
    // 用户在 SQL 模式写过语句后切回物理表，SQL 框只是被隐藏、内容还在，
    // 若照原样提交，后端会把这条物理表接口当成 SQL 视图来判定和保存。
    var sqlMode = isSqlMode();
    return {
      id: idRaw ? parseInt(idRaw, 10) : null,
      name: el.name.value.trim(),
      project: (el.project.value || "").trim() || ACTIVE_PROJECT || "未分类",
      module: el.module.value.trim(),
      connection_name: el.connection_name.value || "default",
      physical_object: el.physical_object.value.trim(),
      sql_text: sqlMode
        ? (document.getElementById("inp-sql").value || "").trim() || null
        : null,
      identity_key: selectedOf("identity_key"),
      dedup_key: selectedOf("dedup_key"),
      dedup_index: (document.getElementById("inp-dedup-index").value || "").trim() || null,
      dedup_action: document.getElementById("sel-dedup-action").value,
      allow_query: el.allow_query.checked,
      allow_save: el.allow_save.checked,
      allow_delete: el.allow_delete.checked,
      readable_columns: readable.length ? readable : null,
      writable_columns: selectedOf("writable_columns"),
      required_columns: selectedOf("required_columns"),
      default_order: el.default_order.value.trim() || null,
      auto_fill: autoFill,
      version_column: el.version_column.value.trim() || null,
      enabled: el.enabled.checked,
      description: el.description.value.trim() || null
    };
  }

  /* ---------------- 保存 ---------------- */

  /**
   * 保存成功后，把表单切到「编辑该条」状态。
   *
   * 后端按项目规则改写最终名（如 项目 erp + 名称 银行 → erp_银行），
   * 所以名称输入框要同步为最终名，标题也改成「编辑接口：<最终名>」。
   * 这样再次点保存就是更新这一条，而不是又建一条。
   */
  function afterSaveRemember(payload, res) {
    var project = (payload.project || "").trim() || ACTIVE_PROJECT || "未分类";
    var rawName = (payload.name || "").trim();
    // 以后端返回的最终名为准（只有它知道前缀规则）；老版本后端不返回时才本地补
    var finalName = (res && res.name) || "";
    if (!finalName) {
      finalName = projectPrefix(project) && rawName.indexOf(project + "_") !== 0
        ? project + "_" + rawName
        : rawName;
    }
    if (!finalName) return;
    if (finalName !== rawName) {
      form.elements.name.value = finalName;
      updateProjectNamePreview();
    }
    document.getElementById("form-title").textContent = "编辑接口：" + finalName;
  }

  function showIssues(issues) {
    if (!issues || !issues.length) {
      issueBox.innerHTML = "";
      return;
    }
    var errs = issues.filter(function (i) { return i.level === "error"; });
    var warns = issues.filter(function (i) { return i.level !== "error"; });
    var html = "";
    if (errs.length) {
      html += '<div class="banner banner--danger"><strong>配置未通过</strong><ul>' +
        errs.map(function (i) { return "<li><code>" + esc(i.code) + "</code> " + esc(i.message) + "</li>"; }).join("") +
        "</ul></div>";
    }
    if (warns.length) {
      html += '<div class="banner banner--warn"><strong>提示</strong><ul>' +
        warns.map(function (i) { return "<li><code>" + esc(i.code) + "</code> " + esc(i.message) + "</li>"; }).join("") +
        "</ul></div>";
    }
    issueBox.innerHTML = html;
  }

  // 保存进行中：防止连点导致并发保存（会出现重复记录 / 重复改名）
  var saving = false;

  form.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    // 连接校验没通过时保存按钮是禁用的；这里再兜一层，防止回车提交绕过
    if (connCheck && connCheck.ok === false) {
      DC.toast("连接校验未通过，请先切换连接或修正后再保存", "error");
      return;
    }
    if (saving) return; // 上一次保存还没回来，忽略重复提交
    saving = true;
    var btn = form.querySelector('button[type="submit"]');
    btn.disabled = true;
    try {
      var payload = collect();
      var res = await DC.api("/admin/api/entity/save", { method: "POST", body: payload });
      showIssues(res.issues);
      if (res.success) {
        DC.toast(res.message || "已保存", "ok");
        // 关键：记住"这次保存的是哪一条"。
        // 新建保存后必须把服务端返回的 id 回填进表单，否则表单仍处于"新建"状态，
        // 再次点保存（哪怕只改了名称）会被当成又一条新记录 —— 原本的 bug 就在这里。
        // 同时把名称同步为后端最终名（后端会给它加项目前缀，如 银行 → erp_银行），
        // 否则界面上显示的名字与库里不一致，用户再改一次就会改错对象。
        if (res.id != null) {
          document.getElementById("inp-id").value = String(res.id);
          afterSaveRemember(payload, res);
        }
        // SQL 视图：用后端解析出的列直接刷新字段勾选区，无需再查库
        if (res.parsed_columns && res.parsed_columns.length) {
          setColumns(res.parsed_columns, {
            readable_columns: payload.readable_columns,
            writable_columns: payload.writable_columns,
            required_columns: payload.required_columns,
            identity_key: payload.identity_key,
            dedup_key: payload.dedup_key,
          });
          var hint = document.getElementById("inspect-hint");
          if (hint) {
            hint.textContent =
              "已从 SQL 解析出 " + res.parsed_columns.length + " 列：" +
              res.parsed_columns.join("、");
          }
        }
        await loadList();
        // 保存成功后自动折叠字段设置区，回到简洁视图
        setAdvanced(false);
        // 连接变更已落库：把「已保存的连接」与快照刷新成当前状态，
        // 这样之后再切到别的连接，切回来恢复的就是刚保存的这份配置。
        if (payload.connection_name) savedConnName = payload.connection_name;
        savedObject = (form.elements.physical_object.value || "").trim();
        savedSql = (document.getElementById("inp-sql").value || "").trim();
        savedMode = isSqlMode() ? "sql" : "table";
        savedSnapshot = takeSnapshot();
        savedColumns = currentColumns.slice();
        setConnCheck(null);
      } else {
        DC.toast(res.message || "保存失败", "error");
        // 保存失败：若字段设置本来就没展开，说明错误在基本字段上，不必弹开；
        // 已展开的则保持展开，方便对照提示逐项修改。
      }
    } catch (err) {
      DC.toast(err.message, "error");
    } finally {
      saving = false;
      // 只在没被锁定（或校验已判定通过）时恢复可点击；
      // 连接校验不通过时按钮必须保持禁用，否则用户还能点进去触发保存。
      btn.disabled = !!(connCheck && connCheck.ok === false);
    }
  });

  /* 加载表结构（字段、类型、可空、唯一索引、行数）。
     物理对象一旦确定就自动加载，不再需要单独的按钮。 */
  var summaryLast = "";

  function loadSummary(objectName) {
    var obj = (objectName || "").trim();
    if (!obj) return;
    summaryLast = obj;
    inspect(obj, {
      identity_key: selectedOf("identity_key"),
      dedup_key: selectedOf("dedup_key"),
      readable_columns: selectedOf("readable_columns"),
      writable_columns: selectedOf("writable_columns"),
      required_columns: selectedOf("required_columns")
    });
  }

  // 手动输入表名：停止输入片刻后自动加载；回车立即加载
  var summaryTimer = null;
  var objInputEl = document.getElementById("inp-object");

  function scheduleSummary() {
    var obj = (objInputEl.value || "").trim();
    if (!obj || obj === summaryLast) return;
    if (summaryTimer) clearTimeout(summaryTimer);
    summaryTimer = setTimeout(function () {
      var latest = (objInputEl.value || "").trim();
      if (!latest || latest === summaryLast) return;
      loadSummary(latest);
    }, 600);
  }

  objInputEl.addEventListener("input", scheduleSummary);
  objInputEl.addEventListener("change", scheduleSummary);
  objInputEl.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter") {
      ev.preventDefault();
      if (summaryTimer) clearTimeout(summaryTimer);
      loadSummary(objInputEl.value);
    }
  });

  /* ---------------- 物理对象选择菜单 ---------------- */

  var objMenu = document.getElementById("object-menu");
  var objMenuList = document.getElementById("object-menu-list");
  var objMenuSearch = document.getElementById("object-menu-search");
  var objKind = "table";
  var objAll = { table: [], view: [] };
  var objLoaded = false;

  function closeObjMenu() {
    objMenu.hidden = true;
  }

  function renderObjMenu() {
    var kw = objMenuSearch.value.trim().toLowerCase();
    var list = (objAll[objKind] || []).filter(function (o) {
      return !kw || o.qualified.toLowerCase().indexOf(kw) !== -1;
    });
    if (!list.length) {
      objMenuList.innerHTML =
        '<div class="picker-empty">' +
        (objAll[objKind] && objAll[objKind].length ? "没有匹配的对象" : "该分类下没有对象") +
        "</div>";
      return;
    }
    objMenuList.innerHTML = list
      .slice(0, 300)
      .map(function (o) {
        return (
          '<div class="object-option" data-name="' + esc(o.qualified) + '">' +
          '<span class="opt-name" title="' + esc(o.qualified) + '">' + esc(o.name) + "</span>" +
          '<span class="opt-rows">' + (o.row_count >= 10000 ? (o.row_count / 10000).toFixed(1) + "万" : o.row_count) + "行</span>" +
          "</div>"
        );
      })
      .join("");
    objMenuList.querySelectorAll(".object-option").forEach(function (el) {
      el.addEventListener("click", function () {
        var name = el.dataset.name;
        document.getElementById("inp-object").value = name;
        closeObjMenu();
        // 选中即加载汇总信息，省一次点击
        loadSummary(name);
      });
    });
  }

  async function loadObjMenu() {
    if (objLoaded) return;
    objMenuList.innerHTML = '<div class="picker-empty">加载中…</div>';
    try {
      var res = await DC.api("/admin/api/object/list");
      if (res.error) {
        objMenuList.innerHTML = '<div class="picker-empty">' + esc(res.error) + "</div>";
        return;
      }
      objAll.table = (res.objects || []).filter(function (o) { return o.type === "table"; });
      objAll.view = (res.objects || []).filter(function (o) { return o.type === "view"; });
      objLoaded = true;
      renderObjMenu();
    } catch (err) {
      objMenuList.innerHTML = '<div class="picker-empty">' + esc(err.message) + "</div>";
    }
  }

  document.getElementById("btn-object-menu").addEventListener("click", function (ev) {
    ev.stopPropagation();
    if (objMenu.hidden) {
      objMenu.hidden = false;
      loadObjMenu();
    } else {
      closeObjMenu();
    }
  });

  document.querySelectorAll(".object-tab").forEach(function (tab) {
    tab.addEventListener("click", function () {
      document.querySelectorAll(".object-tab").forEach(function (t) {
        t.classList.remove("active");
      });
      tab.classList.add("active");
      objKind = tab.dataset.kind;
      renderObjMenu();
    });
  });

  objMenuSearch.addEventListener("input", renderObjMenu);

  document.addEventListener("click", function (ev) {
    if (objMenu.hidden) return;
    if (!objMenu.contains(ev.target) && ev.target.id !== "btn-object-menu") {
      closeObjMenu();
    }
  });

  // 新建接口：清空表单并展开配置面板（字段设置保持折叠）
  function startNewEntity() {
    resetForm();
    showFormPanel();
    setAdvanced(false);
    var nameInput = form.elements.name;
    if (nameInput) nameInput.focus();
  }

  document.getElementById("btn-new").addEventListener("click", startNewEntity);
  var newPh = document.getElementById("btn-new-placeholder");
  if (newPh) newPh.addEventListener("click", startNewEntity);

  // 收起配置面板
  var closeFormBtn = document.getElementById("btn-close-form");
  if (closeFormBtn) {
    closeFormBtn.addEventListener("click", function () {
      hideFormPanel();
    });
  }

  // 名称/项目变化时实时预览最终接口名
  ["inp-project"].forEach(function (id) {
    var elx = document.getElementById(id);
    if (elx) elx.addEventListener("input", updateProjectNamePreview);
  });
  form.elements.name.addEventListener("input", updateProjectNamePreview);
  document.getElementById("btn-reset").addEventListener("click", startNewEntity);

  // 字段设置：展开/收起
  var advBtn = document.getElementById("btn-toggle-adv");
  if (advBtn) {
    advBtn.addEventListener("click", function () {
      setAdvanced(!isAdvancedOpen());
    });
  }

  /* ---------------- AI 自动配置（对话弹窗） ---------------- */

  var aiModal = document.getElementById("ai-modal");
  var aiChat = document.getElementById("ai-chat");
  var aiFoot = document.getElementById("ai-modal-foot");
  var aiApplyFoot = document.getElementById("ai-apply-foot");
  var aiProjectInput = document.getElementById("ai-business");
  var aiBusinessInput = aiProjectInput;   // 语义别名：这个输入框填的是「业务名」，不是项目
  var aiNamePreview = document.getElementById("ai-name-preview");
  var aiProjectHint = document.getElementById("ai-project-hint");
  var aiBtn = document.getElementById("btn-ai");
  var aiPending = null;   // 最近一次 AI 建议
  var aiContext = null;   // { object, columns, indexes, rowCount }

  function aiBubble(role, html) {
    var wrap = document.createElement("div");
    wrap.className = "ai-msg ai-msg--" + role;
    var avatar = document.createElement("div");
    avatar.className = "ai-msg-avatar";
    avatar.textContent = role === "bot" ? "✦" : "我";
    var body = document.createElement("div");
    body.className = "ai-msg-body";
    body.innerHTML = html;
    wrap.appendChild(avatar);
    wrap.appendChild(body);
    aiChat.appendChild(wrap);
    aiChat.scrollTop = aiChat.scrollHeight;
    return body;
  }

  function aiTyping(label) {
    var body = aiBubble("bot", '<div class="ai-typing"><span></span><span></span><span></span></div>' +
      '<div class="hint" style="margin-top:4px">' + esc(label) + "</div>");
    return body;
  }

  function openAIModal() {
    aiModal.hidden = false;
    aiChat.innerHTML = "";
    aiApplyFoot.hidden = true;
    aiFoot.hidden = true;
    aiPending = null;
    aiContext = null;
  }

  function closeAIModal() {
    aiModal.hidden = true;
  }

  function renderColumnSpec(ctx) {
    var rows = ctx.columns.map(function (c) {
      var flags = "";
      if (c.identity) flags += '<span class="flag">自增</span>';
      if (!c.nullable) flags += '<span class="flag flag--nn">非空</span>';
      return "<tr><td><code>" + esc(c.name) + "</code>" + flags + "</td>" +
        "<td>" + esc(c.type) + "</td></tr>";
    }).join("");
    var idx = ctx.indexes.length
      ? ctx.indexes.map(function (i) {
          return "<li><code>" + esc(i.name) + "</code>（" +
            (i.is_primary_key ? "主键" : "唯一") + "：" + esc(i.columns.join(", ")) + "）</li>";
        }).join("")
      : "<li class='muted'>无唯一索引</li>";
    return '<div class="ai-table-spec"><table><tbody>' + rows + "</tbody></table></div>" +
      '<div class="hint" style="margin-top:8px"><strong>唯一索引：</strong><ul style="margin:4px 0 0 16px">' +
      idx + "</ul></div>";
  }

  /**
   * 命名预览：只展示「业务 → 模块 → 接口名」的关系，**不再展示拼接物理表名**。
   *
   * 接口名由 AI 按业务语义生成（如「付款单」），刻意不含物理表名——
   * 物理表名属于内部实现细节，不该出现在前端调用名里。
   * 这里只能预览"保存后最终会是什么样"（项目前缀 + AI 名），
   * 具体叫什么要等 AI 跑完才知道，所以预览文案保持克制、不说死。
   */
  function updateNamePreview() {
    var biz = (aiBusinessInput.value || "").trim();
    var proj = ACTIVE_PROJECT && ACTIVE_PROJECT !== "未分类" ? ACTIVE_PROJECT : "";
    if (!biz) {
      aiNamePreview.innerHTML = "";
      return;
    }
    var hint = "业务名：<code>" + esc(biz) + "</code> → 模块 <code>" + esc(biz) + "</code>";
    if (proj) hint += "；接口名由 AI 生成，保存时自动加项目前缀 <code>" + esc(proj) + "_</code>";
    else hint += "；接口名由 AI 生成（当前项目为「未分类」，不加前缀）";
    aiNamePreview.innerHTML = hint;
  }

  async function startAI() {
    var obj = (document.getElementById("inp-object").value || "").trim();
    if (!obj) {
      DC.toast("请先选择或填写物理对象", "error");
      return;
    }
    openAIModal();

    // 第一步：读取表结构并展示
    aiBubble("user", "请帮我配置物理表 <code>" + esc(obj) + "</code>");
    var body = aiTyping("正在读取表结构…");

    var ctx;
    try {
      // 同样必须用本接口配置的连接，不能用默认连接（见 inspect() 上的说明）
      var aiConn = (form.elements.connection_name && form.elements.connection_name.value) || "";
      var r = await DC.api(
        "/admin/api/object/inspect?physical_object=" + encodeURIComponent(obj) + "&top=3" +
          (aiConn ? "&connection=" + encodeURIComponent(aiConn) : ""),
        { method: "POST" }
      );
      if (!r.success) {
        body.innerHTML = '<span style="color:var(--vermilion)">读取表结构失败：' +
          esc(r.message || "") + "</span>";
        return;
      }
      ctx = {
        object: obj,
        columns: r.columns || [],
        indexes: r.indexes || [],
        rowCount: r.row_count,
        sample: r.sample || [],
      };
    } catch (err) {
      body.innerHTML = '<span style="color:var(--vermilion)">读取表结构失败：' +
        esc(err.message) + "</span>";
      return;
    }
    aiContext = ctx;

    body.innerHTML =
      "已读取 <strong>" + esc(obj) + "</strong> 的结构：" +
      ctx.columns.length + " 个字段" +
      (ctx.rowCount != null ? "，约 " + ctx.rowCount + " 行数据" : "") +
      (ctx.sample.length ? "，已取样 " + ctx.sample.length + " 行" : "") +
      "。" + renderColumnSpec(ctx);

    /**
     * 第二步：问**业务**，不问项目。
     *
     * 项目归属已经由当前标签页决定（ACTIVE_PROJECT），再问一遍是多余。
     * 业务名才是真正需要人判断的东西，它同时决定：
     *   · module（模块）；
     *   · AI 起接口名的语义依据（接口名不带物理表名，避免暴露内部表结构）。
     */
    var 当前项目 = ACTIVE_PROJECT || "未分类";
    aiBubble("bot",
      "接下来请告诉我这是什么<strong>业务</strong>（例如「付款申请」「采购订单」）。" +
      "业务名会作为<strong>模块</strong>；接口名称由 AI 按业务语义生成，" +
      "<strong>不会包含物理表名</strong>。" +
      "<br><span class='hint'>所属项目已自动取当前标签：<code>" + esc(当前项目) + "</code>" +
      (当前项目 !== "未分类" ? "（保存时自动加 <code>" + esc(当前项目) + "_</code> 前缀）" : "") +
      "，无需再填。</span>");
    if (aiProjectHint) {
      aiProjectHint.innerHTML = "所属项目：<code>" + esc(当前项目) + "</code>（取当前标签，自动）";
    }

    // 拉取已有模块作为候选（模块即业务名）
    try {
      var mods = await DC.api("/admin/api/modules");
      if (mods.success && mods.items && mods.items.length) {
        var dl = document.getElementById("ai-business-list");
        dl.innerHTML = mods.items.map(function (m) {
          return '<option value="' + esc(m.name) + '">' + esc(m.name) +
            "（已有 " + m.count + " 个接口）</option>";
        }).join("");
      }
    } catch (e) { /* 忽略，仍可手输 */ }

    aiFoot.hidden = false;
    aiApplyFoot.hidden = true;
    updateNamePreview();
    aiProjectInput.focus();
  }

  async function runAI() {
    if (!aiContext) return;
    var business = (aiBusinessInput.value || "").trim();
    if (!business) {
      DC.toast("请先填写业务名", "error");
      aiBusinessInput.focus();
      return;
    }
    // 项目从当前标签取，不再让用户填；未打开项目时按「未分类」处理（不加前缀）
    var project = ACTIVE_PROJECT && ACTIVE_PROJECT !== "未分类" ? ACTIVE_PROJECT : "";
    aiFoot.hidden = true;
    aiBubble("user", "业务：" + esc(business) +
      (project ? "（项目 " + esc(project) + "）" : "") + "，开始配置");

    var body = aiTyping("本地千问正在分析表结构与样例数据…（约需 10–60 秒）");
    var btn = document.getElementById("ai-run");
    btn.disabled = true;

    try {
      var res = await DC.api(
        "/admin/api/entity/ai-suggest?physical_object=" +
          encodeURIComponent(aiContext.object) +
          "&business=" + encodeURIComponent(business) +
          "&project=" + encodeURIComponent(project),
        { method: "POST" }
      );
      if (!res.success) {
        body.innerHTML = '<span style="color:var(--vermilion)"><strong>配置失败：</strong>' +
          esc(res.message || "未知错误") +
          (res.details && res.details.detail
            ? '<div class="mono hint" style="margin-top:6px">' + esc(res.details.detail) + "</div>"
            : "") + "</span>";
        aiFoot.hidden = false;
        return;
      }
      aiPending = res;
      renderAIResult(res, body);
      aiApplyFoot.hidden = false;
    } catch (err) {
      body.innerHTML = '<span style="color:var(--vermilion)"><strong>配置失败：</strong>' +
        esc(err.message) + "</span>";
      aiFoot.hidden = false;
    } finally {
      btn.disabled = false;
    }
  }

  function renderAIResult(res, targetBody) {
    var s = res.suggestion || {};
    var notes = res.notes || [];
    var issues = res.issues || [];

    function row(label, value) {
      var text;
      if (Array.isArray(value)) {
        text = value.length ? value.join("、") : '<span class="muted">（空）</span>';
      } else if (value === null || value === undefined) {
        text = '<span class="muted">（无）</span>';
      } else if (typeof value === "boolean") {
        text = value ? "是" : "否";
      } else {
        text = esc(value);
      }
      return "<tr><td>" + label + "</td><td>" + text + "</td></tr>";
    }

    var html =
      "配置已生成（" + esc(res.model || "") + " · " + res.columns_count + " 列）" +
      '<div class="ai-result-card"><table><tbody>' +
      row("名称", s.name) +
      row("模块", s.module) +
      row("联合主键", s.identity_key) +
      row("防重键", s.dedup_key) +
      row("命中策略", s.dedup_key && s.dedup_key.length ? s.dedup_action : null) +
      row("可改写字段", s.writable_columns) +
      row("不可为空字段", s.required_columns) +
      row("默认排序", s.default_order) +
      row("允许查/存/删", [s.allow_query ? "查" : "", s.allow_save ? "存" : "",
                          s.allow_delete ? "删" : ""].filter(Boolean).join(" ") || "无") +
      "</tbody></table>";

    if (s.reason) {
      html += '<div class="ai-reason"><strong>理由：</strong>' + esc(s.reason) + "</div>";
    }
    if (notes.length) {
      html += '<div class="hint" style="color:var(--vermilion)">调整：' +
        notes.map(esc).join("；") + "</div>";
    }
    var errs = issues.filter(function (i) { return i.level === "error"; });
    var warns = issues.filter(function (i) { return i.level !== "error"; });
    if (errs.length || warns.length) {
      html += '<div class="hint">校验：' +
        (errs.length ? '<span style="color:var(--vermilion)">' + errs.length + " 个错误</span>" : "") +
        (errs.length && warns.length ? "，" : "") +
        (warns.length ? warns.length + " 个提示" : "") + "</div>";
    }
    html += "</div>";

    if (targetBody) {
      targetBody.innerHTML = html;
    } else {
      aiBubble("bot", html);
    }
  }

  async function applyAIResult() {
    if (!aiPending) return;
    await applyAISuggestion(aiPending.suggestion || {});
    closeAIModal();
  }

  async function applyAISuggestion(s) {
    var el = form.elements;

    // 勾选组只能选中「已加载的列」；若尚未预览过表结构，先加载
    if (!currentColumns.length) {
      var obj = (el.physical_object.value || "").trim();
      if (obj) await inspect(obj, {});
    }

    if (s.name) el.name.value = s.name;
    if (s.module) el.module.value = s.module;
    document.getElementById("inp-dedup-index").value = "";
    if (s.dedup_action) document.getElementById("sel-dedup-action").value = s.dedup_action;
    document.getElementById("inp-order").value = s.default_order || "";
    el.allow_query.checked = !!s.allow_query;
    el.allow_save.checked = !!s.allow_save;
    el.allow_delete.checked = !!s.allow_delete;

    pickIdentity.setSelected(s.identity_key || []);
    pickDedup.setSelected(s.dedup_key || []);
    pickReadable.setSelected(s.readable_columns || []);
    pickWritable.setSelected(s.writable_columns || []);
    pickRequired.setSelected(s.required_columns || []);

    // 唯一例外：AI 应用配置后展开，方便核对 AI 推断的字段权限
    setAdvanced(true);
    DC.toast("已应用到表单，请核对后保存", "ok");
  }

  aiBtn.addEventListener("click", startAI);
  document.getElementById("ai-run").addEventListener("click", runAI);
  document.getElementById("ai-apply").addEventListener("click", applyAIResult);
  document.getElementById("ai-again").addEventListener("click", function () {
    aiApplyFoot.hidden = true;
    aiFoot.hidden = false;
    updateNamePreview();
    aiProjectInput.focus();
  });
  document.getElementById("ai-modal-close").addEventListener("click", closeAIModal);
  document.getElementById("ai-cancel").addEventListener("click", closeAIModal);
  document.getElementById("ai-cancel2").addEventListener("click", closeAIModal);
  aiModal.addEventListener("click", function (ev) {
    if (ev.target.dataset && ev.target.dataset.close === "1") closeAIModal();
  });
  aiProjectInput.addEventListener("input", updateNamePreview);
  aiProjectInput.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter") { ev.preventDefault(); runAI(); }
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && !aiModal.hidden) closeAIModal();
  });

  /* ---------------- 删除 / 复制 / 导入导出 ---------------- */

  document.getElementById("btn-delete").addEventListener("click", async function () {
    var name = (form.elements.name.value || "").trim();
    if (!name) {
      DC.toast("当前没有可删除的接口", "error");
      return;
    }
    var input = window.prompt(
      "删除配置「" + name + "」\n\n业务库中的数据不会受影响。\n请输入配置名称以确认删除：",
      ""
    );
    if (input === null) return;
    if (input.trim() !== name) {
      DC.toast("名称不一致，已取消删除", "error");
      return;
    }
    try {
      var res = await DC.api("/admin/api/entity/" + encodeURIComponent(name) + "/delete?confirm=" + encodeURIComponent(input.trim()), { method: "POST" });
      if (res.success) {
        DC.toast(res.message || "已删除", "ok");
        resetForm();
        await loadList();
      } else {
        DC.toast(res.message || "删除失败", "error");
      }
    } catch (err) {
      DC.toast(err.message, "error");
    }
  });

  document.getElementById("btn-copy").addEventListener("click", async function () {
    var name = (form.elements.name.value || "").trim();
    if (!name) {
      DC.toast("请先选择一个已保存的接口", "error");
      return;
    }
    var newName = window.prompt("复制为（输入新的接口名称）：", name + "_副本");
    if (newName === null) return;
    if (!newName.trim()) {
      DC.toast("名称不能为空", "error");
      return;
    }
    try {
      var res = await DC.api(
        "/admin/api/entity/" + encodeURIComponent(name) + "/copy?new_name=" + encodeURIComponent(newName.trim()),
        { method: "POST" }
      );
      if (res.success) {
        DC.toast(res.message || "已复制", "ok");
        await loadList();
        await loadEntity(res.name);
      } else {
        DC.toast(res.message || "复制失败", "error");
      }
    } catch (err) {
      DC.toast(err.message, "error");
    }
  });

  /* 复制当前配置的 JSON 到剪贴板：用于项目间交换。
     不含 id —— 对方导入后是新配置，不会与本地冲突。 */
  document.getElementById("btn-copy-json").addEventListener("click", async function () {
    var name = (form.elements.name.value || "").trim();
    if (!name) {
      DC.toast("请先选择一个已保存的接口", "error");
      return;
    }
    try {
      var res = await DC.api("/admin/api/entity/" + encodeURIComponent(name));
      if (!res.success) {
        DC.toast(res.message || "读取配置失败", "error");
        return;
      }
      var e = res.entity || {};
      // 只保留导入所需的字段，去掉 id 与运行时信息
      var payload = {
        name: e.name,
        module: e.module,
        connection_name: e.connection_name || "default",
        physical_object: e.physical_object,
        identity_key: e.identity_key || [],
        dedup_key: e.dedup_key || [],
        dedup_index: e.dedup_index || null,
        dedup_action: e.dedup_action || "拒绝",
        allow_query: !!e.allow_query,
        allow_save: !!e.allow_save,
        allow_delete: !!e.allow_delete,
        readable_columns: e.readable_columns || [],
        writable_columns: e.writable_columns || [],
        required_columns: e.required_columns || [],
        auto_fill: e.auto_fill || {},
        default_order: e.default_order || null,
        version_column: e.version_column || null,
        enabled: e.enabled !== false,
        description: e.description || null
      };
      var text = JSON.stringify(payload, null, 2);

      var ok = false;
      if (navigator.clipboard && window.isSecureContext) {
        try {
          await navigator.clipboard.writeText(text);
          ok = true;
        } catch (err) {
          ok = false;
        }
      }
      if (!ok) {
        // 内网 http 下 clipboard API 不可用，退回 execCommand
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.top = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        try {
          ok = document.execCommand("copy");
        } catch (err) {
          ok = false;
        }
        document.body.removeChild(ta);
      }

      if (ok) {
        DC.toast("配置 JSON 已复制到剪贴板（" + text.length + " 字符）", "ok");
      } else {
        DC.toast("复制失败，请检查浏览器权限", "error");
      }
    } catch (err) {
      DC.toast(err.message, "error");
    }
  });

  document.getElementById("btn-export").addEventListener("click", async function () {
    try {
      var res = await DC.api("/admin/api/entity-export");
      if (!res.success) {
        DC.toast(res.message || "导出失败", "error");
        return;
      }
      var text = JSON.stringify(res, null, 2);
      var blob = new Blob([text], { type: "application/json;charset=utf-8" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      var stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
      a.href = url;
      a.download = "datacentor-entities-" + stamp + ".json";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      DC.toast("已导出 " + res.count + " 条配置", "ok");
    } catch (err) {
      DC.toast(err.message, "error");
    }
  });

  var importFile = document.getElementById("import-file");
  document.getElementById("btn-import").addEventListener("click", function () {
    importFile.click();
  });

  importFile.addEventListener("change", async function () {
    var file = importFile.files && importFile.files[0];
    if (!file) return;
    try {
      var text = await file.text();
      var data = JSON.parse(text);
      if (!data.entities || !Array.isArray(data.entities)) {
        DC.toast("文件格式不正确：缺少 entities 数组", "error");
        return;
      }
      var mode = window.confirm(
        "导入 " + data.entities.length + " 条配置。\n\n" +
        "确定 = 合并导入（同名更新，不同名新增）\n" +
        "取消 = 放弃导入"
      );
      if (!mode) return;
      var res = await DC.api("/admin/api/entity-import?mode=merge", {
        method: "POST",
        body: data
      });
      if (res.success) {
        DC.toast(res.message || "导入完成", "ok");
        await loadList();
        // 导入缓存可能引用的表结构，刷新可选清单
        objLoaded = false;
      } else {
        DC.toast(res.message || "导入失败", "error");
      }
      if (res.errors && res.errors.length) {
        console.warn("导入部分失败：", res.errors);
      }
    } catch (err) {
      DC.toast("导入失败：" + err.message, "error");
    } finally {
      importFile.value = "";
    }
  });

  var DEFAULT_CONNECTION = null;

  (async function initConnections() {
    try {
      var res = await DC.api("/admin/api/connection/list");
      var sel = document.getElementById("sel-connection");
      var items = res.items || [];
      DEFAULT_CONNECTION = res["default"] || null;
      if (!items.length) {
        sel.innerHTML = '<option value="">（未配置连接）</option>';
        return;
      }
      sel.innerHTML = items.map(function (c) {
        var extra = c.is_default ? " · 默认" : (c.enabled ? "" : "（已停用）");
        return '<option value="' + esc(c.name) + '">' + esc(c.name) + extra + "</option>";
      }).join("");
      // 新建接口的默认值：默认连接
      if (DEFAULT_CONNECTION) sel.value = DEFAULT_CONNECTION;
    } catch (e) { /* 忽略 */ }
  })();

  // 启动：默认收起配置面板，只显示当前项目的接口列表
  hideFormPanel();
  loadProjects().then(function () {
    loadList();
  });
  resetForm();
  loadBatchConnections();
})();
