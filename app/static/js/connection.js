/* 数据库连接页：左侧连接列表，右侧参数配置。
   支持三种数据库：SQL Server / MySQL / SQLite（文件数据库，需上传文件）。 */
(function () {
  "use strict";
  var esc = DC.esc;
  var form = document.getElementById("conn-form");
  var listBox = document.getElementById("conn-list");
  var resultBox = document.getElementById("test-result");
  var usageBox = document.getElementById("conn-usage");
  var titleEl = document.getElementById("conn-title");

  var CONNECTIONS = [];
  var currentName = null;   // 当前编辑的连接名（原名称）
  var currentType = "sqlserver";
  var uploadedPath = null;  // 本次会话刚上传的相对路径（覆盖上传用）
  var TYPE_LABELS = { sqlserver: "SQL Server", mysql: "MySQL", sqlite: "SQLite" };

  function el(id) { return document.getElementById(id); }

  function isFileType(t) { return t === "sqlite"; }

  function formPayload() {
    var type = el("sel-db-type").value;
    var optionsRaw = (el("inp-options").value || "").trim();
    var options = {};
    if (optionsRaw) {
      try {
        options = JSON.parse(optionsRaw);
      } catch (e) {
        throw new Error("连接选项不是合法 JSON");
      }
    }
    var fileType = isFileType(type);
    var rel = (el("inp-db-file-path").value || "").trim();
    if (fileType && !rel) {
      throw new Error("SQLite 是文件数据库：请先上传数据库文件，或「新建空库」填个文件名");
    }
    return {
      original_name: el("inp-original-name").value || null,
      name: (el("inp-conn-name").value || "").trim(),
      db_type: type,
      driver: fileType ? "" : el("sel-driver").value,
      server: fileType ? "" : (el("inp-server").value || "").trim(),
      port: fileType || !el("inp-port").value ? null : parseInt(el("inp-port").value, 10),
      database: fileType ? "" : (el("inp-database").value || "").trim(),
      username: fileType ? "" : ((el("inp-username").value || "").trim() || "sa"),
      password: fileType ? null : (el("inp-password").value || null),
      options: options,
      db_file_path: fileType ? rel : null,
      original_path: fileType ? ((el("inp-original-path").value || "").trim() || null) : null,
      enabled: el("inp-enabled").checked,
      // 是否允许经本服务执行任意 SQL（开发调试用，默认关闭）
      allow_execute: el("inp-allow-execute").checked
    };
  }

  /**
   * 表单内容是否与「已保存的连接」完全一致。
   *
   * 一致时点测试应直接测库里那条配置，而不是拿表单拼一份——
   * 表单里有些字段是随类型显隐的（比如 SQL Server 的驱动下拉在其它类型下会隐藏），
   * 拿表单去拼可能得到 driver 为空之类的残缺配置，报出误导性的 IM002。
   */
  function isUnchangedFromSaved(saved, payload) {
    if (!saved) return false;
    if (saved.name !== payload.name) return false;              // 改了名字
    if ((saved.db_type || "") !== (payload.db_type || "")) return false;
    if (payload.password) return false;                        // 填了新密码

    if (payload.db_type === "sqlite") {
      return (saved.db_file_path || "") === (payload.db_file_path || "");
    }
    // 驱动名留空时不算改动：后端会自动挑一个可用驱动
    var driverChanged =
      payload.driver && (saved.driver || "") !== payload.driver;
    if (driverChanged) return false;
    var same = function (a, b) { return String(a == null ? "" : a) === String(b == null ? "" : b); };
    if (!same(saved.server, payload.server)) return false;
    if (!same(saved.database, payload.database)) return false;
    if (!same(saved.username, payload.username)) return false;
    if (!same(saved.port || "", payload.port || "")) return false;
    return true;
  }

  /** 勾选「允许执行 SQL」时显示风险提示，避免误开。 */
  function updateExecWarn() {
    var chk = el("inp-allow-execute");
    var warn = el("exec-warn");
    if (chk && warn) warn.hidden = !chk.checked;
  }
  (function initExecWarn() {
    var chk = el("inp-allow-execute");
    if (chk) chk.addEventListener("change", updateExecWarn);
  })();

  /* ---------------- 类型切换 ---------------- */

  function applyType(type) {
    currentType = type;
    var fileType = isFileType(type);
    el("block-server").hidden = fileType;
    el("block-file").hidden = !fileType;
    el("row-sqlserver-driver").hidden = type !== "sqlserver";
    el("inp-port").placeholder = type === "mysql" ? "3306" : "1433";
    el("server-hint").textContent = type === "mysql" ? "主机名或 IP" : "主机 或 主机\\实例";
    var typeHint = el("type-hint");
    if (typeHint) {
      typeHint.textContent = fileType
        ? "文件数据库：数据就是您上传的那个文件，由数据中心托管。"
        : (type === "mysql"
            ? "需要服务器、端口、库名与账号；驱动为 pymysql。"
            : "需要服务器、库名与账号；驱动为 ODBC。");
    }
    if (type !== "sqlserver") {
      el("sel-driver").value = "ODBC Driver 18 for SQL Server";
    }
    if (type === "mysql" && (el("inp-username").value === "sa" || !el("inp-username").value)) {
      el("inp-username").value = "root";
    }
    if (type === "sqlserver" && el("inp-username").value === "root") {
      el("inp-username").value = "sa";
    }
    el("file-banner").hidden = !fileType;
    if (fileType) {
      el("pwd-hint").textContent = "（文件库不需要密码）";
    } else if (!el("pwd-hint").textContent.startsWith("（已保存")) {
      el("pwd-hint").textContent = "（首次配置必填）";
    }
  }

  el("sel-db-type").addEventListener("change", function () {
    applyType(this.value);
    // 切换类型时会话里的上传结果失效（旧文件的路径不能带进新类型）
    resetUploadState();
    if (isFileType(this.value)) {
      el("pwd-hint").textContent = "（文件库不需要密码）";
    }
  });

  /* ---------------- 列表 ---------------- */

  async function loadList(selectName) {
    try {
      var res = await DC.api("/admin/api/connection/list");
      CONNECTIONS = res.items || [];
      renderList();
      if (selectName) {
        var hit = CONNECTIONS.filter(function (c) { return c.name === selectName; })[0];
        if (hit) {
          selectConnection(hit.name);
          return;
        }
      }
      if (!CONNECTIONS.length) return;

      // 首次进入：选中默认连接（而不是列表第一项）
      if (currentName === null) {
        var def = CONNECTIONS.filter(function (c) { return c.is_default; })[0];
        selectConnection((def || CONNECTIONS[0]).name);
        return;
      }

      // 当前编辑的连接已不存在（被删/改名）时，回落到默认连接
      var exists = CONNECTIONS.some(function (c) { return c.name === currentName; });
      if (!exists) {
        var fallback = CONNECTIONS.filter(function (c) { return c.is_default; })[0];
        selectConnection((fallback || CONNECTIONS[0]).name);
      }
    } catch (err) {
      listBox.innerHTML = '<div class="muted" style="padding:12px">' + esc(err.message) + "</div>";
    }
  }

  function typeTag(type) {
    var label = TYPE_LABELS[type] || type || "SQL Server";
    var cls = type === "sqlite" ? "tag tag--dedup" : "tag tag--key";
    return '<span class="' + cls + '">' + esc(label) + "</span>";
  }

  function renderList() {
    if (!CONNECTIONS.length) {
      listBox.innerHTML = '<div class="muted" style="padding:12px">还没有连接，点「+ 新建」添加。</div>';
      return;
    }
    listBox.innerHTML = CONNECTIONS.map(function (c) {
      var off = c.enabled ? "" : " off";
      var active = c.name === currentName ? " active" : "";
      var meta;
      if (isFileType(c.db_type)) {
        meta = "文件库 · " + (c.db_file_path || "（未上传文件）");
      } else {
        meta = (c.server || "") + (c.port ? ":" + c.port : "") + " / " + (c.database || "");
      }
      if (c.entity_count) meta += " · " + c.entity_count + " 个接口";
      return (
        '<div class="conn-item' + off + active + '" data-name="' + esc(c.name) + '">' +
        '<span class="conn-flag"></span>' +
        '<span class="conn-item-body">' +
        '<span class="conn-item-name">' + esc(c.name) +
        ' ' + typeTag(c.db_type) +
        (c.is_default ? ' <span class="tag tag--default">默认</span>' : "") +
        "</span>" +
        '<span class="conn-item-meta">' + esc(meta) + "</span>" +
        "</span>" +
        '<button type="button" class="conn-toggle' + (c.enabled ? " on" : "") +
        '" data-toggle="' + esc(c.name) + '" title="' +
        (c.enabled ? "点击停用" : "点击启用") + '"></button>' +
        "</div>"
      );
    }).join("");

    listBox.querySelectorAll(".conn-item").forEach(function (item) {
      item.addEventListener("click", function (ev) {
        if (ev.target.dataset && ev.target.dataset.toggle) return;
        selectConnection(item.dataset.name);
      });
    });
    listBox.querySelectorAll("[data-toggle]").forEach(function (btn) {
      btn.addEventListener("click", async function (ev) {
        ev.stopPropagation();
        var name = btn.dataset.toggle;
        var target = !btn.classList.contains("on");
        try {
          await DC.api(
            "/admin/api/connection/" + encodeURIComponent(name) + "/toggle?enabled=" + target,
            { method: "POST" }
          );
          DC.toast("连接「" + name + "」已" + (target ? "启用" : "停用"), "ok");
          await loadList(currentName);
        } catch (err) {
          DC.toast(err.message, "error");
        }
      });
    });
  }

  /* ---------------- 右侧表单 ---------------- */

  function resetUploadState() {
    uploadedPath = null;
    el("inp-sqlite-file").value = "";
    el("inp-new-file-name").value = "";
    el("upload-result").hidden = true;
    el("upload-result").innerHTML = "";
    el("inp-overwrite").checked = false;
  }

  async function selectConnection(name) {
    currentName = name;
    renderList();
    resetUploadState();
    try {
      var res = await DC.api("/admin/api/connection/" + encodeURIComponent(name));
      if (!res.success) {
        DC.toast(res.message || "读取失败", "error");
        return;
      }
      var c = res.connection;
      if (!c || !c.name) {
        // 防御：结构异常时给出可读提示，不要抛 "reading 'name'"
        DC.toast("连接「" + name + "」的详情返回异常，请刷新页面重试", "error");
        return;
      }
      var type = c.db_type || "sqlserver";
      el("inp-original-name").value = c.name;
      el("inp-conn-name").value = c.name;
      el("sel-db-type").value = type;
      applyType(type);
      el("sel-driver").value = c.driver || "ODBC Driver 18 for SQL Server";
      el("inp-server").value = c.server || "";
      el("inp-port").value = c.port || "";
      el("inp-database").value = c.database || "";
      el("inp-username").value = c.username || (type === "mysql" ? "root" : "sa");
      el("inp-enabled").checked = !!c.enabled;
      el("inp-allow-execute").checked = !!(c.allow_execute === 1 || c.allow_execute === true);
      updateExecWarn();
      el("inp-password").value = "";
      el("inp-options").value = c.options ? formatOptions(c.options) : "";
      el("inp-db-file-path").value = c.db_file_path || "";
      el("inp-original-path").value = c.original_path || "";
      el("pwd-hint").textContent = c.has_password ? "（已保存，留空即沿用）" : "（未设置，需填写）";
      titleEl.textContent = "连接：" + c.name;

      if (isFileType(type)) {
        renderFileInfo(c);
      }

      var ents = c.entities || [];
      usageBox.className = ents.length ? "" : "muted";
      usageBox.innerHTML = ents.length
        ? ents.map(function (n) { return '<span class="tag tag--key">' + esc(n) + "</span>"; }).join(" ")
        : "暂无接口引用此连接。";

      // 默认连接提示
      var banner = document.getElementById("default-banner");
      var defBtn = document.getElementById("btn-set-default");
      var isDefault = !!c.is_default;
      if (banner) banner.hidden = !isDefault;
      var delBtn = document.getElementById("btn-del-conn");
      if (delBtn) delBtn.disabled = false;
      if (defBtn) {
        defBtn.disabled = isDefault || !c.enabled;
        defBtn.textContent = isDefault ? "已是默认" : "设为默认";
        defBtn.title = isDefault
          ? "此连接已是默认连接"
          : c.enabled
            ? "设为默认：新建接口时使用"
            : "已停用的连接不能设为默认";
      }

      resultBox.className = "muted";
      resultBox.textContent = "尚未测试。";
    } catch (err) {
      DC.toast(err.message, "error");
    }
  }

  function formatOptions(raw) {
    if (typeof raw === "string") {
      try {
        return JSON.stringify(JSON.parse(raw), null, 2);
      } catch (e) {
        return raw;
      }
    }
    try {
      return JSON.stringify(raw, null, 2);
    } catch (e) {
      return "";
    }
  }

  function renderFileInfo(c) {
    var box = el("upload-result");
    box.hidden = false;
    if (c.db_file_exists === false) {
      box.className = "banner banner--danger";
      box.innerHTML = "<strong>文件缺失</strong>：" + esc(c.db_file_error || c.db_file_path) +
        "。请重新上传。";
      return;
    }
    box.className = "banner banner--ok";
    var size = c.db_file_size ? (c.db_file_size / 1024).toFixed(1) + " KB" : "—";
    box.innerHTML =
      "<strong>已托管文件</strong>：<code>" + esc(c.db_file_path) + "</code>" +
      "<div class='hint'>绝对路径：" + esc(c.db_file_abs || "—") +
      " · 大小 " + esc(size) +
      (c.original_path ? " · 原始路径：" + esc(c.original_path) : "") + "</div>";
  }

  function newConnection() {
    currentName = null;
    renderList();
    form.reset();
    resetUploadState();
    el("inp-original-name").value = "";
    el("inp-conn-name").value = "测试连接";   // 新建连接的默认名
    el("sel-db-type").value = "sqlserver";
    applyType("sqlserver");
    el("sel-driver").value = "ODBC Driver 18 for SQL Server";
    el("inp-username").value = "sa";
    el("inp-enabled").checked = true;
    // 新建连接默认不允许执行 SQL（安全默认值）
    el("inp-allow-execute").checked = false;
    updateExecWarn();
    el("inp-password").value = "";
    el("inp-options").value = "";
    el("inp-db-file-path").value = "";
    el("inp-original-path").value = "";
    el("pwd-hint").textContent = "（首次配置必填）";
    titleEl.textContent = "新建连接";
    usageBox.className = "muted";
    usageBox.textContent = "—";
    resultBox.className = "muted";
    resultBox.textContent = "尚未测试。";
    // 新建状态下没有已保存的连接，不能设默认
    var defBtn = el("btn-set-default");
    if (defBtn) {
      defBtn.disabled = true;
      defBtn.textContent = "设为默认";
      defBtn.title = "请先保存连接";
    }
    var banner = el("default-banner");
    if (banner) banner.hidden = true;
    el("btn-del-conn").disabled = true;
    el("inp-conn-name").focus();
  }

  /* ---------------- 上传 SQLite 文件 ---------------- */

  el("btn-upload-sqlite").addEventListener("click", async function () {
    var input = el("inp-sqlite-file");
    if (!input.files || !input.files.length) {
      DC.toast("请先选择 .db 文件", "error");
      return;
    }
    var file = input.files[0];
    var overwrite = el("inp-overwrite").checked;
    var existingRel = (el("inp-db-file-path").value || "").trim();
    var originalPath = (el("inp-original-path").value || "").trim();
    var btn = this;
    btn.disabled = true;
    btn.textContent = "上传中…";
    try {
      var fd = new FormData();
      fd.append("file", file, file.name);
      // 原始路径：用户填了就带上（本机路径），否则让服务端记录临时路径
      fd.append("original_path", originalPath || file.name);
      if (overwrite && existingRel) fd.append("db_file_path", existingRel);

      var resp = await fetch(DC.base + "/admin/api/connection/upload-sqlite", {
        method: "POST",
        body: fd
      });
      var data = await resp.json();
      if (!data.success) {
        DC.toast(data.message || "上传失败", "error");
        return;
      }
      uploadedPath = data.db_file_path;
      el("inp-db-file-path").value = data.db_file_path;
      if (!el("inp-original-path").value) {
        el("inp-original-path").value = data.original_path || "";
      }
      el("upload-result").hidden = false;
      el("upload-result").className = "banner banner--ok";
      el("upload-result").innerHTML =
        "<strong>上传成功</strong>：<code>" + esc(data.db_file_path) + "</code>" +
        "<div class='hint'>归属目录 " + esc(data.folder) +
        " · " + esc((data.size / 1024).toFixed(1)) + " KB" +
        (data.tables !== null && data.tables !== undefined ? " · " + data.tables + " 张表" : "") +
        " · 原始路径 " + esc(data.original_path) + "</div>";
      DC.toast("文件已上传，请继续填写连接名并保存", "ok");
    } catch (err) {
      DC.toast("上传失败：" + err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "上传数据库文件";
    }
  });

  /* ---------------- 新建空库（不用上传文件） ---------------- */

  function fillFileResult(data, kind) {
    uploadedPath = data.db_file_path;
    el("inp-db-file-path").value = data.db_file_path;
    el("upload-result").hidden = false;
    el("upload-result").className = "banner banner--ok";
    el("upload-result").innerHTML =
      "<strong>" + kind + "</strong>：<code>" + esc(data.db_file_path) + "</code>" +
      "<div class='hint'>" +
      (data.folder ? "归属目录 " + esc(data.folder) + " · " : "位置 sqliteFolder 根目录 · ") +
      esc(((data.size || 0) / 1024).toFixed(1)) + " KB" +
      (data.tables !== null && data.tables !== undefined ? " · " + data.tables + " 张表" : "") +
      "</div>";
  }

  el("btn-create-sqlite").addEventListener("click", async function () {
    var nameInput = el("inp-new-file-name");
    var name = (nameInput.value || "").trim();
    if (!name) {
      DC.toast("请填写数据库文件名，例如 客户台账.db", "error");
      nameInput.focus();
      return;
    }
    var btn = this;
    btn.disabled = true;
    btn.textContent = "创建中…";
    try {
      var fd = new FormData();
      fd.append("file_name", name);
      fd.append("new_folder", el("inp-new-in-root").checked ? "false" : "true");
      fd.append("original_path", (el("inp-original-path").value || "").trim());
      // 勾了「覆盖现有文件」才允许替换同名库
      fd.append("overwrite", el("inp-overwrite").checked ? "true" : "false");

      var resp = await fetch(DC.base + "/admin/api/connection/create-sqlite", {
        method: "POST",
        body: fd
      });
      var data = await resp.json();
      if (!data.success) {
        DC.toast(data.message || "新建空库失败", "error");
        return;
      }
      fillFileResult(data, "已新建空库（无表）");
      if (!el("inp-original-path").value) {
        el("inp-original-path").value = data.original_path || "";
      }
      nameInput.value = "";
      DC.toast("空库已创建，请填写连接名并保存", "ok");
    } catch (err) {
      DC.toast("新建空库失败：" + err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "新建空库";
    }
  });

  /* ---------------- 保存 / 测试 / 删除 ---------------- */

  form.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    var btn = form.querySelector('button[type="submit"]');
    btn.disabled = true;
    try {
      var payload = formPayload();
      var res = await DC.api("/admin/api/connection/save", {
        method: "POST",
        body: payload
      });
      if (res.success) {
        DC.toast(res.message || "已保存", "ok");
        var newName = el("inp-conn-name").value.trim();
        currentName = newName;
        await loadList(newName);
      } else {
        DC.toast(res.message || "保存失败", "error");
      }
    } catch (err) {
      DC.toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  el("btn-test").addEventListener("click", async function () {
    var btn = this;
    btn.disabled = true;
    resultBox.className = "muted";
    resultBox.textContent = "测试中…";
    try {
      // 测试目标的选择：
      //   1) 当前编辑的是「已保存的连接」且表单没有改动 → 直接测库里那条配置，
      //      最贴近真实使用（避免表单隐藏字段导致 driver 为空之类的问题）；
      //   2) 否则测表单里填的内容（新建/改了参数还没保存时）。
      var payload = formPayload();
      var savedName = el("inp-original-name").value || "";
      var saved = savedName
        ? CONNECTIONS.filter(function (c) { return c.name === savedName; })[0]
        : null;
      var useSaved = !!saved && isUnchangedFromSaved(saved, payload);

      var res;
      if (useSaved) {
        res = await DC.api(
          "/admin/api/connection/test?name=" + encodeURIComponent(savedName),
          { method: "POST" }
        );
      } else {
        res = await DC.api("/admin/api/connection/test", {
          method: "POST",
          body: payload
        });
      }
      var r = res.result || {};
      if (r.ok) {
        var extra = "";
        if (r.file_path) {
          extra = '<div class="hint">文件：' + esc(r.file_path) +
            (r.file_size ? "（" + (r.file_size / 1024).toFixed(1) + " KB）" : "") +
            (r.tables !== null && r.tables !== undefined ? " · " + r.tables + " 张表" : "") +
            "</div>";
        } else if (r.tables !== null && r.tables !== undefined) {
          extra = '<div class="hint">可见表 ' + esc(r.tables) + " 张</div>";
        }
        resultBox.className = "";
        resultBox.innerHTML =
          '<span class="tag tag--ok">连接成功</span>' +
          '<div class="mt mono">' + esc(r.version || "") + "</div>" +
          extra +
          '<div class="hint">耗时 ' + esc(r.elapsed_ms) + " ms</div>";
      } else {
        resultBox.className = "";
        resultBox.innerHTML =
          '<span class="tag tag--off">连接失败</span>' +
          '<div class="mt mono">' + esc(r.error || "未知错误") + "</div>";
      }
    } catch (err) {
      resultBox.className = "";
      resultBox.innerHTML = '<span class="tag tag--off">失败</span><div class="mt">' + esc(err.message) + "</div>";
    } finally {
      btn.disabled = false;
    }
  });

  el("btn-del-conn").addEventListener("click", async function () {
    var name = (el("inp-original-name").value || el("inp-conn-name").value || "").trim();
    if (!name) {
      DC.toast("当前没有可删除的连接", "error");
      return;
    }
    var isFile = isFileType(el("sel-db-type").value);
    var tip = "删除连接「" + name + "」\n\n仍被接口引用时无法删除。\n请输入连接名以确认：";
    if (isFile) {
      tip = "删除连接「" + name + "」\n\nSQLite 连接的数据库文件默认保留在 sqliteFolder 下，"
        + "只删除配置。\n如需一并删除文件，删除后到 sqliteFolder 手动清理。\n\n请输入连接名以确认：";
    }
    var input = window.prompt(tip, "");
    if (input === null) return;
    if (input.trim() !== name) {
      DC.toast("名称不一致，已取消", "error");
      return;
    }
    try {
      var res = await DC.api(
        "/admin/api/connection/delete?name=" + encodeURIComponent(name) +
          "&confirm=" + encodeURIComponent(input.trim()),
        { method: "POST" }
      );
      if (res.success) {
        DC.toast(res.message || "已删除", "ok");
        currentName = null;
        await loadList();
        newConnection();
      } else {
        DC.toast(res.message || "删除失败", "error");
      }
    } catch (err) {
      DC.toast(err.message, "error");
    }
  });

  el("btn-new-conn").addEventListener("click", newConnection);

  // 设为默认连接
  el("btn-set-default").addEventListener("click", async function () {
    var name = (el("inp-original-name").value || el("inp-conn-name").value || "").trim();
    if (!name) {
      DC.toast("请先选择一个已保存的连接", "error");
      return;
    }
    try {
      var res = await DC.api(
        "/admin/api/connection-set-default?name=" + encodeURIComponent(name),
        { method: "POST" }
      );
      if (res.success) {
        DC.toast(res.message || "已设为默认", "ok");
        await loadList(currentName);
      } else {
        DC.toast(res.message || "设置失败", "error");
      }
    } catch (err) {
      DC.toast(err.message, "error");
    }
  });

  async function checkSecret() {
    try {
      var res = await DC.api("/admin/api/state");
      if (res.info && res.info.secret_key_present === false) {
        el("secret-warn").hidden = false;
      }
    } catch (e) { /* 忽略 */ }
  }

  // 「新建空库」：文件名输入框里回车即创建
  (function initNewDbName() {
    var box = el("inp-new-file-name");
    if (!box) return;
    box.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        el("btn-create-sqlite").click();
      }
    });
  })();

  applyType("sqlserver");
  loadList();
  checkSecret();
})();
