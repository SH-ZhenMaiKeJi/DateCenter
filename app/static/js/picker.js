/* 字段勾选组：替代原生 <select multiple>。
 *
 * 原生多选要按 Ctrl 点、看不出已选、没有搜索，操作不直观。
 * 这里提供一个可搜索、可全选、带已选计数的勾选列表。
 *
 * 用法：
 *   var picker = DC.createPicker(container, {
 *       onChange: function (values) { ... }
 *   });
 *   picker.setOptions([{name: 'id', type: 'int'}, ...]);
 *   picker.setSelected(['id']);
 *   picker.getSelected();   // ['id']
 */
(function (global) {
  "use strict";

  var esc = global.DC.esc;

  function createPicker(container, options) {
    var opts = options || {};
    var onChange = opts.onChange;
    var all = [];          // [{name, type}]
    var selected = [];     // ['id', ...]
    var keyword = "";

    container.classList.add("picker");

    var head = document.createElement("div");
    head.className = "picker-head";

    var search = document.createElement("input");
    search.type = "text";
    search.className = "picker-search";
    search.placeholder = "搜索列名…";
    search.addEventListener("input", function () {
      keyword = search.value.trim().toLowerCase();
      render();
    });

    var count = document.createElement("span");
    count.className = "picker-count";

    var actions = document.createElement("div");
    actions.className = "picker-actions";

    var btnAll = document.createElement("button");
    btnAll.type = "button";
    btnAll.className = "picker-link";
    btnAll.textContent = "全选";
    btnAll.addEventListener("click", function () {
      visible().forEach(function (item) { addSelected(item.name); });
      commit();
    });

    var btnNone = document.createElement("button");
    btnNone.type = "button";
    btnNone.className = "picker-link";
    btnNone.textContent = "清空";
    btnNone.addEventListener("click", function () {
      selected = [];
      commit();
    });

    actions.appendChild(btnAll);
    actions.appendChild(btnNone);
    head.appendChild(search);
    head.appendChild(count);
    head.appendChild(actions);

    var body = document.createElement("div");
    body.className = "picker-body";

    container.innerHTML = "";
    container.appendChild(head);
    container.appendChild(body);

    function visible() {
      if (!keyword) return all;
      return all.filter(function (item) {
        return String(item.name).toLowerCase().indexOf(keyword) !== -1;
      });
    }

    function addSelected(name) {
      if (selected.indexOf(name) === -1) selected.push(name);
    }

    function commit() {
      render();
      if (onChange) onChange(selected.slice());
    }

    function render() {
      // 计数
      count.textContent = selected.length ? "已选 " + selected.length : "未选";
      count.style.color = selected.length ? "" : "var(--muted)";

      var list = visible();
      if (!all.length) {
        body.innerHTML = '<div class="picker-empty">请先选择物理对象以加载列清单</div>';
        return;
      }
      if (!list.length) {
        body.innerHTML = '<div class="picker-empty">没有匹配「' + esc(keyword) + '」的列</div>';
        return;
      }

      body.innerHTML = "";
      list.forEach(function (item) {
        var isChecked = selected.indexOf(item.name) !== -1;
        var row = document.createElement("label");
        row.className = "picker-item" + (isChecked ? " checked" : "");

        var cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = isChecked;
        cb.addEventListener("change", function () {
          if (cb.checked) {
            addSelected(item.name);
          } else {
            var i = selected.indexOf(item.name);
            if (i !== -1) selected.splice(i, 1);
          }
          commit();
        });

        var name = document.createElement("span");
        name.className = "col-name";
        name.textContent = item.name;

        row.appendChild(cb);
        row.appendChild(name);
        body.appendChild(row);
      });
    }

    var api = {
      setOptions: function (list) {
        all = (list || []).map(function (x) {
          return typeof x === "string" ? { name: x } : x;
        });
        // 移除已不存在的选项
        selected = selected.filter(function (name) {
          return all.some(function (item) { return item.name === name; });
        });
        render();
      },
      setSelected: function (values, silent) {
        selected = (values || []).slice();
        render();
        // 回填时不触发 onChange 会漏掉摘要渲染，因此默认要通知一次
        if (!silent && onChange) onChange(selected.slice());
      },
      getSelected: function () {
        return selected.slice();
      },
      clear: function () {
        selected = [];
        keyword = "";
        search.value = "";
        all = [];
        render();
        if (onChange) onChange([]);
      },
      refreshSummary: function () {
        if (onChange) onChange(selected.slice());
      }
    };

    render();
    return api;
  }

  global.DC = global.DC || {};
  global.DC.createPicker = createPicker;
})(window);
