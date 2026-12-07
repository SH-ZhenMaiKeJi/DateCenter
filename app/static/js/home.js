/* 总览页：连接卡列表（DBeaver 风格）+ 接口清单。 */
(function () {
  "use strict";
  var esc = DC.esc;

  function tag(ok, onText, offText) {
    return ok
      ? '<span class="tag tag--ok">' + esc(onText) + "</span>"
      : '<span class="tag tag--off">' + esc(offText) + "</span>";
  }

  /* ---------------- 连接卡 ---------------- */

  function connCard(c) {
    var on = !!c.enabled;
    var meta = c.server + (c.port ? ":" + c.port : "");
    var tested = c.last_test_at
      ? (c.last_test_ok ? "成功" : "失败") + " · " + String(c.last_test_at).replace("T", " ").slice(5, 16)
      : "未测试";

    var testBadge = "";
    if (c.last_test_ok === 1) testBadge = '<span class="tag tag--ok">可用</span>';
    else if (c.last_test_ok === 0) testBadge = '<span class="tag tag--off">连不上</span>';
    else testBadge = '<span class="tag">未测试</span>';

    var defBadge = c.is_default
      ? '<span class="tag tag--default">默认</span>'
      : "";

    return (
      '<div class="db-card' + (on ? "" : " db-card--off") +
      (c.is_default ? " db-card--default" : "") +
      '" data-conn="' + esc(c.name) + '">' +
      '<div class="db-card-head">' +
      '<span class="db-dot' + (on ? " on" : "") + '"></span>' +
      '<span class="db-name" title="' + esc(c.name) + '">' + esc(c.name) + "</span>" +
      defBadge +
      '<button type="button" class="conn-toggle' + (on ? " on" : "") +
      '" data-toggle="' + esc(c.name) + '" title="' + (on ? "停用此连接" : "启用此连接") + '"></button>' +
      "</div>" +
      '<div class="db-meta">' +
      '<div class="db-row"><span class="k">服务器</span><span class="v mono">' + esc(meta) + "</span></div>" +
      '<div class="db-row"><span class="k">数据库</span><span class="v">' + esc(c.database) + "</span></div>" +
      '<div class="db-row"><span class="k">账号</span><span class="v mono">' + esc(c.username) + "</span></div>" +
      "</div>" +
      '<div class="db-card-foot">' +
      "<span>" + (c.entity_count ? '<span class="tag tag--key">' + c.entity_count + " 个接口</span>" : '<span class="tag">0 接口</span>') + "</span>" +
      '<span class="db-test" data-test="' + esc(c.name) + '">' + testBadge + "</span>" +
      "</div>" +
      '<div class="db-hint">' + esc(tested) + "</div>" +
      (c.is_default
        ? ""
        : '<button type="button" class="btn btn-sm btn--ghost db-setdefault" data-default="' +
          esc(c.name) + '"' + (on ? "" : " disabled") + ">设为默认</button>") +
      "</div>"
    );
  }

  async function loadConnections() {
    var grid = document.getElementById("conn-grid");
    try {
      var res = await DC.api("/admin/api/connection/list");
      var items = res.items || [];
      if (!items.length) {
        grid.innerHTML =
          '<div class="muted" style="padding:16px">还没有配置数据库连接。' +
          '<a href="/admin/connection">去配置</a></div>';
        return;
      }
      grid.innerHTML = items.map(connCard).join("");

      grid.querySelectorAll("[data-toggle]").forEach(function (btn) {
        btn.addEventListener("click", async function (ev) {
          ev.stopPropagation();
          var name = btn.dataset.toggle;
          var target = !btn.classList.contains("on");
          btn.disabled = true;
          try {
            var r = await DC.api(
              "/admin/api/connection/" + encodeURIComponent(name) + "/toggle?enabled=" + target,
              { method: "POST" }
            );
            if (r.success) {
              DC.toast("连接「" + name + "」已" + (target ? "启用" : "停用"), "ok");
              await loadConnections();
            } else {
              DC.toast(r.message || "操作失败", "error");
            }
          } catch (err) {
            DC.toast(err.message, "error");
          } finally {
            btn.disabled = false;
          }
        });
      });

      // 点击「测试」标签即测试该连接
      grid.querySelectorAll("[data-test]").forEach(function (el) {
        el.style.cursor = "pointer";
        el.title = "点击测试此连接";
        el.addEventListener("click", async function (ev) {
          ev.stopPropagation();
          var name = el.dataset.test;
          el.innerHTML = '<span class="tag">测试中…</span>';
          try {
            var r = await DC.api("/admin/api/connection/test", {
              method: "POST",
              body: { name: name, server: "", database: "" }
            });
            var ok = r.result && r.result.ok;
            DC.toast(
              ok ? "连接「" + name + "」测试成功" : "连接「" + name + "」测试失败：" + ((r.result && r.result.error) || ""),
              ok ? "ok" : "error"
            );
            await loadConnections();
          } catch (err) {
            DC.toast(err.message, "error");
          }
        });
      });

      // 设为默认连接
      grid.querySelectorAll("[data-default]").forEach(function (btn) {
        btn.addEventListener("click", async function (ev) {
          ev.stopPropagation();
          var name = btn.dataset.default;
          btn.disabled = true;
          try {
            var r = await DC.api(
              "/admin/api/connection-set-default?name=" + encodeURIComponent(name),
              { method: "POST" }
            );
            if (r.success) {
              DC.toast(r.message || "已设为默认", "ok");
              await loadConnections();
              await loadState();
            } else {
              DC.toast(r.message || "设置失败", "error");
            }
          } catch (err) {
            DC.toast(err.message, "error");
          } finally {
            btn.disabled = false;
          }
        });
      });
    } catch (err) {
      grid.innerHTML = '<div class="muted" style="padding:16px">' + esc(err.message) + "</div>";
    }
  }

  /* ---------------- 统计与接口清单 ---------------- */

  async function loadState() {
    try {
      var state = await DC.api("/admin/api/state");
      document.getElementById("stat-entities").textContent = state.entities;
      document.getElementById("stat-connections").textContent = state.connections;
      document.getElementById("stat-port").textContent = state.info.port;
      var defEl = document.getElementById("stat-default");
      if (defEl) {
        defEl.textContent = state.default_connection || "未指定";
        defEl.classList.toggle("is-muted", !state.default_connection);
      }

      var proj = await DC.api("/admin/api/project/list");
      document.getElementById("stat-projects").textContent = (proj.items || []).length;
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  async function loadEntities() {
    try {
      var list = await DC.api("/admin/api/entity/list");
      var rows = list.items || [];
      var table = document.querySelector("#entity-table tbody");
      if (!rows.length) {
        table.innerHTML =
          '<tr><td colspan="9" class="muted" style="padding:16px 20px">还没有接口。到「数据表接口配置」新建。</td></tr>';
        return;
      }
      table.innerHTML = rows
        .map(function (e) {
          return "<tr>" +
            "<td><strong>" + esc(e.name) + "</strong></td>" +
            "<td>" + esc(e.project || "未分类") + "</td>" +
            "<td>" + (e.module ? esc(e.module) : '<span class="muted">—</span>') + "</td>" +
            "<td><code>" + esc(e.physical_object) + "</code></td>" +
            "<td><span class='tag tag--key'>" + esc(e.connection_name) + "</span></td>" +
            "<td>" + tag(e.allow_query, "是", "否") + "</td>" +
            "<td>" + tag(e.allow_save, "是", "否") + "</td>" +
            "<td>" + tag(e.allow_delete, "是", "否") + "</td>" +
            "<td>" + tag(e.enabled, "启用", "停用") + "</td>" +
            "</tr>";
        })
        .join("");
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  loadState();
  loadConnections();
  loadEntities();
})();
