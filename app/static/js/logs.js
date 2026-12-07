/* 日志页：三个标签（数据操作 / 配置变更 / 运行日志）。 */
(function () {
  "use strict";
  var esc = DC.esc;
  var state = { tab: "data", page: { data: 1, config: 1, runtime: 1 } };

  function val(id) {
    var el = document.getElementById(id);
    return el ? el.value : "";
  }

  function qs(obj) {
    return Object.keys(obj)
      .filter(function (k) { return obj[k] !== "" && obj[k] !== null && obj[k] !== undefined; })
      .map(function (k) {
        return encodeURIComponent(k) + "=" + encodeURIComponent(obj[k]);
      })
      .join("&");
  }

  function renderPager(boxId, data, kind) {
    var box = document.getElementById(boxId);
    if (!box) return;
    if (!data.total) {
      box.innerHTML = "";
      return;
    }
    box.innerHTML =
      '<span class="muted">共 ' + data.total + " 条，第 " + data.page + " / " +
      Math.max(1, data.pages) + " 页</span>" +
      '<span class="pager-btns">' +
      '<button type="button" class="btn btn-sm" data-page="' + (data.page - 1) +
      '" data-kind="' + kind + '"' + (data.page <= 1 ? " disabled" : "") + ">上一页</button>" +
      '<button type="button" class="btn btn-sm" data-page="' + (data.page + 1) +
      '" data-kind="' + kind + '"' +
      (data.page >= data.pages ? " disabled" : "") + ">下一页</button>" +
      "</span>";

    box.querySelectorAll("[data-page]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.page[kind] = parseInt(btn.dataset.page, 10);
        load(kind);
      });
    });
  }

  function pretty(text) {
    if (!text) return "";
    try {
      var obj = JSON.parse(text);
      return Object.keys(obj)
        .slice(0, 4)
        .map(function (k) { return k + "=" + obj[k]; })
        .join("  ");
    } catch (e) {
      return String(text).slice(0, 80);
    }
  }

  async function loadData() {
    var params = {
      entity: val("f-data-entity"),
      action: val("f-data-action"),
      keyword: val("f-data-keyword"),
      date_from: val("f-data-from"),
      date_to: val("f-data-to"),
      page: state.page.data,
      page_size: 50
    };
    var succ = val("f-data-success");
    if (succ !== "") params.success = succ;

    try {
      var res = await DC.api("/admin/api/logs/data?" + qs(params));
      var tbody = document.getElementById("tbody-data");
      if (!res.items.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="muted" style="padding:20px;text-align:center">没有记录</td></tr>';
      } else {
        tbody.innerHTML = res.items.map(function (r) {
          var ok = r.success
            ? '<span class="tag tag--ok">成功</span>'
            : '<span class="tag tag--off">失败</span>';
          var detail = r.error ? esc(r.error) : pretty(r.changes);
          return "<tr>" +
            "<td class='nowrap'>" + esc((r.ts || "").replace("T", " ")) + "</td>" +
            "<td>" + esc(r.entity) + "</td>" +
            "<td>" + esc(r.action_label || r.action) + "</td>" +
            "<td class='mono'>" + esc(r.key_value ? pretty(r.key_value) : "") + "</td>" +
            "<td class='mono' title='" + esc(detail) + "'>" + esc(detail) + "</td>" +
            "<td>" + ok + "</td>" +
            "</tr>";
        }).join("");
      }
      // 接口下拉
      var sel = document.getElementById("f-data-entity");
      if (sel && sel.options.length <= 1 && res.entities) {
        sel.innerHTML = '<option value="">全部</option>' +
          res.entities.map(function (n) {
            return '<option value="' + esc(n) + '">' + esc(n) + "</option>";
          }).join("");
        sel.value = params.entity || "";
      }
      renderPager("pager-data", res, "data");
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  async function loadConfig() {
    var params = {
      entity: val("f-config-entity"),
      keyword: val("f-config-keyword"),
      date_from: val("f-config-from"),
      date_to: val("f-config-to"),
      page: state.page.config,
      page_size: 50
    };
    try {
      var res = await DC.api("/admin/api/logs/config?" + qs(params));
      var tbody = document.getElementById("tbody-config");
      if (!res.items.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="muted" style="padding:20px;text-align:center">没有记录</td></tr>';
      } else {
        tbody.innerHTML = res.items.map(function (r) {
          return "<tr>" +
            "<td><strong>" + esc(r.name) + "</strong></td>" +
            "<td>" + esc(r.project) + "</td>" +
            "<td>" + (r.module ? esc(r.module) : '<span class="muted">—</span>') + "</td>" +
            "<td class='mono'>" + esc(r.physical_object) + "</td>" +
            "<td>" + esc(r.connection_name) + "</td>" +
            "<td class='nowrap'>" + esc((r.updated_at || "").replace("T", " ")) + "</td>" +
            "</tr>";
        }).join("");
      }
      var sel = document.getElementById("f-config-entity");
      if (sel && sel.options.length <= 1) {
        sel.innerHTML = '<option value="">全部</option>' +
          res.items.map(function (r) {
            return '<option value="' + esc(r.name) + '">' + esc(r.name) + "</option>";
          }).join("");
      }
      renderPager("pager-config", res, "config");
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  async function loadRuntime() {
    var params = {
      source: val("f-run-source"),
      keyword: val("f-run-keyword"),
      page: state.page.runtime,
      page_size: 200
    };
    try {
      var res = await DC.api("/admin/api/logs/runtime?" + qs(params));
      var pre = document.getElementById("tbody-runtime");
      document.getElementById("run-hint").textContent = "共 " + res.total + " 行";
      if (!res.items.length) {
        pre.textContent = "（没有日志）";
      } else {
        pre.textContent = res.items.map(function (r) { return r.text; }).join("\n");
      }
      renderPager("pager-runtime", res, "runtime");
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  function load(kind) {
    if (kind === "data") return loadData();
    if (kind === "config") return loadConfig();
    return loadRuntime();
  }

  /* ---------------- 标签切换 ---------------- */

  document.querySelectorAll(".log-tab").forEach(function (tab) {
    tab.addEventListener("click", function () {
      document.querySelectorAll(".log-tab").forEach(function (t) {
        t.classList.remove("active");
      });
      tab.classList.add("active");
      state.tab = tab.dataset.tab;
      ["data", "config", "runtime"].forEach(function (k) {
        var panel = document.getElementById("panel-" + k);
        if (panel) panel.hidden = k !== state.tab;
      });
      load(state.tab);
    });
  });

  document.querySelectorAll("[data-query]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var kind = btn.dataset.query;
      state.page[kind] = 1;
      load(kind);
    });
  });

  document.querySelectorAll("[data-export]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var kind = btn.dataset.export;
      var params = { kind: kind };
      if (kind === "data") {
        params.entity = val("f-data-entity");
        params.action = val("f-data-action");
        params.keyword = val("f-data-keyword");
        params.date_from = val("f-data-from");
        params.date_to = val("f-data-to");
      } else if (kind === "config") {
        params.entity = val("f-config-entity");
        params.keyword = val("f-config-keyword");
        params.date_from = val("f-config-from");
        params.date_to = val("f-config-to");
      } else {
        params.source = val("f-run-source");
        params.keyword = val("f-run-keyword");
      }
      window.open("/admin/api/logs/export?" + qs(params), "_blank");
    });
  });

  // 回车即查询
  ["f-data-keyword", "f-config-keyword", "f-run-keyword"].forEach(function (id) {
    var el = document.getElementById(id);
    if (!el) return;
    el.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        var kind = id.indexOf("data") > 0 ? "data" : id.indexOf("config") > 0 ? "config" : "runtime";
        state.page[kind] = 1;
        load(kind);
      }
    });
  });

  load("data");
})();
