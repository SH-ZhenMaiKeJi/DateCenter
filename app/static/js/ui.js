/* 通用工具：请求封装、提示、HTML 转义。 */
(function (global) {
  "use strict";

  var BASE = global.DC_BASE_PATH || "";

  async function api(path, options) {
    var opts = options || {};
    var init = { method: opts.method || "GET", headers: {} };
    if (opts.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    // 支持外部传入 AbortSignal，用于「随时取消」长时间请求
    if (opts.signal) init.signal = opts.signal;
    var url = BASE + path;
    var resp;
    try {
      resp = await fetch(url, init);
    } catch (err) {
      // 用户主动取消：抛出带标记的错误，调用方据此区分"取消"与"失败"
      if (err && err.name === "AbortError") {
        var abortErr = new Error("已取消");
        abortErr.aborted = true;
        throw abortErr;
      }
      throw new Error("网络请求失败：" + err.message);
    }
    var text = await resp.text();
    var data;
    try {
      data = text ? JSON.parse(text) : {};
    } catch (e) {
      throw new Error("服务返回非 JSON（HTTP " + resp.status + "）：" + text.slice(0, 200));
    }
    if (!resp.ok && data && data.success !== false) {
      data = { success: false, message: data.detail || ("HTTP " + resp.status) };
    }
    return data;
  }

  function esc(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  var toastTimer = null;
  function toast(message, kind) {
    var el = document.getElementById("toast");
    if (!el) return;
    el.textContent = message;
    el.className = "toast" + (kind ? " toast--" + kind : "");
    el.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.hidden = true; }, 3600);
  }

  function selectedValues(select) {
    var out = [];
    for (var i = 0; i < select.options.length; i++) {
      if (select.options[i].selected) out.push(select.options[i].value);
    }
    return out;
  }

  function fillSelect(select, values, selected, keepOrder) {
    select.innerHTML = "";
    var list = values || [];
    list.forEach(function (v) {
      var opt = document.createElement("option");
      opt.value = v;
      opt.textContent = v;
      if (selected && selected.indexOf(v) !== -1) opt.selected = true;
      select.appendChild(opt);
    });
    if (keepOrder === false) return;
  }

  global.DC = {
    api: api,
    esc: esc,
    toast: toast,
    selectedValues: selectedValues,
    fillSelect: fillSelect,
    base: BASE
  };
})(window);
