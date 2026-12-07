/* 数据预览页：进入即列出库中表/视图，并自动展示第一张。 */
(function () {
  "use strict";
  var esc = DC.esc;
  var area = document.getElementById("result-area");
  var listBox = document.getElementById("object-list");
  var filterInput = document.getElementById("inp-filter");
  var objInput = document.getElementById("inp-object");
  var topInput = document.getElementById("inp-top");
  var loadHint = document.getElementById("load-hint");
  var connSelect = document.getElementById("sel-preview-conn");

  var ALL = [];          // 全部对象
  var CONFIGURED = [];   // 已配置实体
  var keyword = "";
  var kind = "all";
  var current = null;    // 当前选中的 qualified 名

  /* 配置里常写「银行日志」，库里是「dbo.银行日志」；比较时去掉架构前缀。 */
  function baseName(name) {
    return String(name || "").split(".").pop().toLowerCase();
  }

  /* 一张数据表可能对应多个数据表接口（如 银行日志 被 3 个接口引用），
     因此按表名聚合成数组，不能用一个接口覆盖另一个。 */
  function configuredIndex() {
    var byExact = {};
    var byBase = {};
    function push(map, key, item) {
      if (!map[key]) map[key] = [];
      map[key].push(item);
    }
    CONFIGURED.forEach(function (c) {
      push(byExact, String(c.physical_object).toLowerCase(), c);
      push(byBase, baseName(c.physical_object), c);
    });
    return { exact: byExact, base: byBase };
  }

  function findConfigured(idx, qualified) {
    return idx.exact[qualified.toLowerCase()] || idx.base[baseName(qualified)] || null;
  }

  function fmtRows(n) {
    if (n === null || n === undefined) return "";
    if (n >= 10000) return (n / 10000).toFixed(1) + "万行";
    return n + "行";
  }

  function renderList() {
    if (!ALL.length) {
      listBox.innerHTML = '<div class="muted" style="padding:12px">没有可显示的物理表</div>';
      return;
    }
    var idx = configuredIndex();
    var kw = keyword.toLowerCase();

    function match(o) {
      if (kind === "table" && o.type !== "table") return false;
      if (kind === "view" && o.type !== "view") return false;
      if (kw && o.qualified.toLowerCase().indexOf(kw) === -1) return false;
      return true;
    }

    var filtered = ALL.filter(match);
    var conf = filtered.filter(function (o) { return findConfigured(idx, o.qualified); });
    var rest = filtered.filter(function (o) { return !findConfigured(idx, o.qualified); });

    var html = "";
    if (conf.length) {
      // 统计接口总数：一张表可能对应多个接口
      var totalIfaces = conf.reduce(function (n, o) {
        var list = findConfigured(idx, o.qualified) || [];
        return n + list.length;
      }, 0);
      html += '<div class="obj-group-title">已配置的接口（' + totalIfaces +
        " 个接口，涉及 " + conf.length + " 张表）</div>";
      html += conf
        .map(function (o) { return itemHtml(o, findConfigured(idx, o.qualified)); })
        .join("");
    }
    if (rest.length) {
      html += '<div class="obj-group-title">库中其他对象（' + rest.length + "）</div>";
      html += rest
        .slice(0, 400)
        .map(function (o) { return itemHtml(o, null); })
        .join("");
      if (rest.length > 400) {
        html += '<div class="muted" style="padding:8px 10px;font-size:12px">仅显示前 400 个，请用搜索缩小范围</div>';
      }
    }
    if (!conf.length && !rest.length) {
      html = '<div class="muted" style="padding:12px">没有匹配的对象</div>';
    }
    listBox.innerHTML = html;

    listBox.querySelectorAll(".obj-item").forEach(function (el) {
      el.addEventListener("click", function () {
        var name = el.dataset.name;
        objInput.value = name;
        inspect(name);
      });
    });
    markActive();
  }

  function itemHtml(o, entities) {
    var isActive = current === o.qualified ? " active" : "";
    var kindTag = o.type === "view" ? '<span class="tag" style="font-size:10px">视图</span> ' : "";

    // entities 是数组：同一张表可能被多个接口引用。
    // 徽标最多显示 2 个，其余收成「+N」，完整清单放进 title。
    var badges = "";
    var titleExtra = "";
    if (entities && entities.length) {
      var shown = entities.slice(0, 2);
      badges = shown
        .map(function (e) {
          // 徽标空间有限：优先显示去掉项目前缀后的短名，完整名放 title
          var short = String(e.entity || "");
          if (short.indexOf("_") > 0) short = short.split("_").slice(1).join("_");
          return '<span class="badge-entity" title="' + esc(e.entity) + '">' +
            esc(short) + "</span>";
        })
        .join("");
      if (entities.length > shown.length) {
        var rest = entities.slice(shown.length).map(function (e) { return e.entity; });
        badges += '<span class="badge-entity badge-entity--more" title="' +
          esc(rest.join("、")) + '">+' + (entities.length - shown.length) + "</span>";
      }
      titleExtra = "｜接口：" + entities.map(function (e) { return e.entity; }).join("、");
    }

    return (
      '<div class="obj-item' + isActive + '" data-name="' + esc(o.qualified) + '">' +
      '<span class="obj-name" title="' + esc(o.qualified + titleExtra) + '">' +
      kindTag +
      esc(o.name) +
      "</span>" +
      badges +
      '<span class="obj-rows">' + esc(fmtRows(o.row_count)) + "</span>" +
      "</div>"
    );
  }

  function markActive() {
    listBox.querySelectorAll(".obj-item").forEach(function (el) {
      el.classList.toggle("active", el.dataset.name === current);
    });
  }

  /* ---------------- 渲染详情 ---------------- */

  function renderColumns(columns) {
    var tbody = document.querySelector("#col-table tbody");
    tbody.innerHTML = columns
      .map(function (c, i) {
        return "<tr><td class='muted'>" + (i + 1) + "</td>" +
          "<td><code>" + esc(c.name) + "</code></td>" +
          "<td>" + esc(c.type) + "</td>" +
          "<td>" + (c.nullable ? "是" : "否") + "</td>" +
          "<td>" + (c.identity ? "是" : "") + "</td></tr>";
      })
      .join("");
  }

  function renderIndexes(indexes) {
    var box = document.getElementById("idx-list");
    if (!indexes.length) {
      box.className = "muted";
      box.textContent = "该对象没有唯一索引。若要做防重，需先在 SQL Server 建立唯一索引；没有时靠串行锁兜底。";
      return;
    }
    box.className = "";
    box.innerHTML = "<ul class='list'>" + indexes
      .map(function (idx) {
        return "<li><code>" + esc(idx.name) + "</code> " +
          (idx.is_primary_key ? '<span class="tag tag--key">主键</span> ' : '<span class="tag tag--dedup">唯一</span> ') +
          "(" + esc((idx.columns || []).join(", ")) + ")</li>";
      })
      .join("") + "</ul>";
  }

  function renderSample(rows) {
    var table = document.getElementById("sample-table");
    var thead = table.querySelector("thead");
    var tbody = table.querySelector("tbody");
    if (!rows.length) {
      thead.innerHTML = "";
      tbody.innerHTML = '<tr><td class="muted">没有数据（或无权读取）</td></tr>';
      return;
    }
    var cols = Object.keys(rows[0]);
    thead.innerHTML = "<tr>" + cols.map(function (c) { return "<th>" + esc(c) + "</th>"; }).join("") + "</tr>";
    tbody.innerHTML = rows
      .map(function (r) {
        return "<tr>" + cols.map(function (c) {
          var v = r[c];
          if (v === null || v === undefined) return '<td class="muted">NULL</td>';
          return "<td title='" + esc(v) + "'>" + esc(v) + "</td>";
        }).join("") + "</tr>";
      })
      .join("");
  }

  /* ---------------- 主流程 ---------------- */

  async function inspect(name) {
    var obj = (name || objInput.value || "").trim();
    if (!obj) {
      DC.toast("请选择或输入物理对象", "error");
      return;
    }
    var top = parseInt(topInput.value, 10) || 20;
    var btn = document.getElementById("btn-inspect");
    btn.disabled = true;
    loadHint.textContent = "正在读取「" + obj + "」…";
    try {
      var res = await DC.api(
        "/admin/api/object/inspect?physical_object=" + encodeURIComponent(obj) +
          "&top=" + top + "&connection=" + encodeURIComponent(connSelect.value || ""),
        { method: "POST" }
      );
      if (!res.success) {
        loadHint.textContent = res.message || "预览失败";
        DC.toast(res.message || "预览失败", "error");
        return;
      }
      current = obj;
      objInput.value = obj;
      area.hidden = false;
      loadHint.textContent =
        "已加载「" + obj + "」" + (res.connection ? "（连接：" + res.connection + "）" : "");
      document.getElementById("stat-object").textContent = obj;
      document.getElementById("stat-cols").textContent = res.columns.length;
      document.getElementById("stat-idx").textContent = res.indexes.length;
      document.getElementById("stat-rows").textContent =
        res.row_count === null || res.row_count === undefined ? "—" : res.row_count;
      renderColumns(res.columns);
      renderIndexes(res.indexes);
      renderSample(res.sample);
      markActive();
    } catch (err) {
      loadHint.textContent = "";
      DC.toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  async function loadObjects() {
    try {
      var res = await DC.api(
        "/admin/api/object/list?kind=" + kind +
          "&connection=" + encodeURIComponent(connSelect.value || "")
      );
      ALL = res.objects || [];
      CONFIGURED = res.configured || [];
      if (res.error) {
        listBox.innerHTML = '<div class="muted" style="padding:12px">' + esc(res.error) + "</div>";
        loadHint.textContent = res.error;
        return;
      }
      renderList();

      // 进入页面即显示一张表：优先第一张已配置实体，其次库中第一张
      if (!current) {
        var target = null;
        if (CONFIGURED.length) {
          target = CONFIGURED[0].physical_object;
        } else if (res["default"]) {
          target = res["default"];
        }
        if (target) {
          objInput.value = target;
          inspect(target);
        }
      }
    } catch (err) {
      listBox.innerHTML = '<div class="muted" style="padding:12px">' + esc(err.message) + "</div>";
      loadHint.textContent = err.message;
    }
  }

  filterInput.addEventListener("input", function () {
    keyword = filterInput.value.trim();
    renderList();
  });

  document.querySelectorAll(".preview-tab").forEach(function (tab) {
    tab.addEventListener("click", function () {
      document.querySelectorAll(".preview-tab").forEach(function (t) {
        t.classList.remove("active");
      });
      tab.classList.add("active");
      kind = tab.dataset.kind;
      loadObjects();
    });
  });

  document.getElementById("btn-inspect").addEventListener("click", function () {
    inspect(objInput.value.trim());
  });
  objInput.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter") { ev.preventDefault(); inspect(objInput.value.trim()); }
  });

  // 切换连接：重新加载该库的对象清单（当前表属于旧库，需清空重选）
  if (connSelect) {
    connSelect.addEventListener("change", function () {
      current = null;
      ALL = [];
      CONFIGURED = [];
      objInput.value = "";
      area.hidden = true;
      keyword = "";
      filterInput.value = "";
      loadObjects();
    });
  }

  // 初始化连接下拉：默认选中「默认连接」
  (async function initConnections() {
    if (!connSelect) return;
    try {
      var res = await DC.api("/admin/api/connection/list");
      var items = res.items || [];
      if (!items.length) {
        connSelect.innerHTML = '<option value="">（未配置连接）</option>';
        return;
      }
      connSelect.innerHTML = items.map(function (c) {
        var extra = c.is_default ? "（默认）" : (c.enabled ? "" : "（已停用）");
        return '<option value="' + esc(c.name) + '">' + esc(c.name) + extra + "</option>";
      }).join("");
      if (res["default"]) connSelect.value = res["default"];
      loadObjects();
    } catch (e) {
      connSelect.innerHTML = '<option value="">（加载失败）</option>';
      loadObjects();
    }
  })();

  // 兜底：若连接下拉不存在（异常情况），仍加载对象清单
  if (!connSelect) loadObjects();
})();
