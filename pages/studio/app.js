(function () {
  "use strict";

  var bridge = window.AstrBotPluginView || window.AstrBotPluginPage || null;
  var $ = function (id) { return document.getElementById(id); };
  var state = {
    data: null, settings: null, reference: null, busy: false,
    stylesById: {}, stylesAdmin: [], styleEditingId: "",
    historyItems: [], historyTotal: 0, historyOffset: 0,
    historyHasMore: false, historyLoading: false
  };
  var thumbQueue = [];
  var thumbActive = 0;
  var MAX_REFERENCE_BYTES = 10 * 1024 * 1024;

  // ---------- 基础工具 ----------

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function fmtBytes(n) {
    n = Number(n || 0);
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / 1024 / 1024).toFixed(1) + " MB";
  }

  function showBanner(message, kind) {
    var banner = $("banner");
    banner.textContent = message;
    banner.className = "banner" + (kind === "info" ? " info" : "");
  }

  function hideBanner() {
    $("banner").className = "banner hidden";
  }

  var toastTimer = null;
  function toast(message, kind, timeout) {
    var node = $("toast");
    node.textContent = message;
    node.className = "toast " + (kind || "");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      node.className = "toast hidden";
    }, timeout || 4200);
  }

  function setBusy(busy, text) {
    state.busy = busy;
    $("btn-generate").disabled = busy;
    $("btn-generate").textContent = busy ? "绘制中…" : "开始绘制";
    $("overlay").classList.toggle("hidden", !busy);
    $("overlay").setAttribute("aria-hidden", busy ? "false" : "true");
    if (text) $("overlay-text").textContent = text;
  }

  // ---------- 页面桥接 ----------

  function unwrap(result) {
    if (result && typeof result === "object" && result.status === "ok" && result.data !== undefined) {
      return result.data;
    }
    return result;
  }

  async function apiGet(endpoint, params) {
    if (!bridge || typeof bridge.apiGet !== "function") {
      throw new Error("当前 AstrBot 未提供插件页面桥接，请升级 AstrBot 后再试");
    }
    return unwrap(await bridge.apiGet(endpoint, params || {}));
  }

  async function apiPost(endpoint, body) {
    if (!bridge || typeof bridge.apiPost !== "function") {
      throw new Error("当前 AstrBot 未提供插件页面桥接，请升级 AstrBot 后再试");
    }
    return unwrap(await bridge.apiPost(endpoint, body || {}));
  }

  // ---------- 渲染 ----------

  function pill(label, tone, value) {
    return (
      '<span class="pill ' + (tone || "") + '"><b>' + escapeHtml(label) + "</b>" +
      (value ? "<span>" + escapeHtml(value) + "</span>" : "") +
      "</span>"
    );
  }

  function renderPills() {
    if (!state.data) return;
    var p = state.data.provider || {};
    var storage = state.data.storage || {};
    var queue = state.data.queue || {};
    var pills = [];
    pills.push(
      pill(
        p.ready ? "已就绪" : "未配置",
        p.ready ? "ok" : "warn",
        (p.kind || "") + " · " + (p.model || "-")
      )
    );
    pills.push(pill("图生图", p.edit ? "ok" : "warn", p.edit ? "可用" : "当前服务商不支持"));
    var backup = state.data.backup;
    if (backup) {
      pills.push(
        pill(
          backup.ready ? "备用就绪" : "备用未配置",
          backup.ready ? "ok" : "warn",
          (backup.kind || "") + " · " + (backup.model || "-")
        )
      );
    }
    pills.push(pill("风格", "", (state.data.styles || []).length + " 种"));
    pills.push(pill("存储", "", (storage.count || 0) + " 张 · " + fmtBytes(storage.bytes)));
    if (queue.inflight || queue.waiting) {
      pills.push(
        pill("队列", "", "进行中 " + (queue.inflight || 0) + " / 排队 " + (queue.waiting || 0))
      );
    }
    $("pills").innerHTML = pills.join("");
  }

  function renderStyles(styles) {
    var select = $("style");
    var previous = select.value;
    select.innerHTML = "";
    var auto = el("option", "", "自动识别");
    auto.value = "";
    select.appendChild(auto);

    var groups = new Map();
    (styles || []).forEach(function (style) {
      var key = style.category || "其他";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(style);
    });
    groups.forEach(function (items, category) {
      var group = document.createElement("optgroup");
      group.label = category;
      items.forEach(function (style) {
        var option = el("option", "", style.name);
        option.value = style.id;
        group.appendChild(option);
      });
      select.appendChild(group);
    });
    if (previous) select.value = previous;
    updateStyleHint();
  }

  function updateStyleHint() {
    var id = $("style").value;
    var hint = $("style-hint");
    if (!id) {
      hint.innerHTML = "自动识别：会根据描述里的关键词（如「水墨」「像素」「海报」）挑选风格。";
      return;
    }
    var style = state.stylesById[id];
    if (!style) {
      hint.textContent = "";
      return;
    }
    var bits = [
      "<strong>" + escapeHtml(style.name) + "</strong>",
      escapeHtml(style.summary || "")
    ];
    if (style.ratio) bits.push("默认比例 " + escapeHtml(style.ratio));
    if (style.aliases && style.aliases.length) {
      bits.push("别名：" + escapeHtml(style.aliases.join("、")));
    }
    var html = bits.join(" · ");
    if (style.prefix) {
      html +=
        "<br><span>模板：" + escapeHtml(style.prefix) +
        (style.negative ? "｜避免：" + escapeHtml(style.negative) : "") +
        "</span>";
    }
    hint.innerHTML = html;
  }

  function renderResults(data) {
    var grid = $("results");
    grid.innerHTML = "";
    var images = data.images || [];
    images.forEach(function (image) {
      var card = el("figure", "card");
      if (image.thumb) {
        var img = el("img");
        img.src = image.thumb;
        img.loading = "lazy";
        img.alt = "生成结果";
        card.appendChild(img);
      } else {
        card.appendChild(el("div", "thumb-loading", "无预览，可下载原图"));
      }
      var caption = el("figcaption");
      caption.appendChild(el("div", "card-title", data.style ? data.style.name : "生成结果"));
      var meta = [];
      if (image.width && image.height) meta.push(image.width + "×" + image.height);
      if (image.provider) meta.push(image.provider);
      if (image.model) meta.push(image.model);
      caption.appendChild(el("div", "card-meta", meta.join(" · ")));
      var download = el("button", "btn ghost small", "下载原图");
      download.type = "button";
      download.addEventListener("click", function () {
        downloadImage(image);
      });
      caption.appendChild(download);
      card.appendChild(caption);
      grid.appendChild(card);
    });
    if (!images.length) {
      grid.innerHTML = '<div class="empty">没有返回图片。</div>';
    }
    $("result-meta").textContent = data.style
      ? data.style.name + " · " + data.ratio + " · " + data.elapsed + "s" +
        (data.edited ? " · 图生图" : "")
      : "";
  }

  function applyHistory(item) {
    $("prompt").value = item.prompt || item.final_prompt || "";
    $("prompt-count").textContent = String($("prompt").value.length);
    $("negative").value = item.negative || "";
    var styleSelect = $("style");
    if (item.style_id) {
      var hasStyle = Array.prototype.some.call(
        styleSelect.options,
        function (option) { return option.value === item.style_id; }
      );
      if (hasStyle) styleSelect.value = item.style_id;
    }
    if (item.ratio) {
      var ratioSelect = $("ratio");
      var hasRatio = Array.prototype.some.call(
        ratioSelect.options,
        function (option) { return option.value === item.ratio; }
      );
      if (hasRatio) ratioSelect.value = item.ratio;
    }
    if (item.count) {
      var countSelect = $("count");
      var wanted = String(item.count);
      var hasCount = Array.prototype.some.call(
        countSelect.options,
        function (option) { return option.value === wanted; }
      );
      if (hasCount) countSelect.value = wanted;
    }
    updateStyleHint();
    clearReference();
    window.scrollTo({ top: 0, behavior: "smooth" });
    toast("已载入历史参数，可修改后重新生成", "ok");
  }

  function redrawHistory(item) {
    applyHistory(item);
    generate();
  }

  function historyCard(item) {
    var card = el("div", "history-card");
    card.setAttribute("role", "button");
    card.tabIndex = 0;
    card.title = item.name;
    var holder = el("div", "thumb-loading", "加载中…");
    var meta = el("div", "history-meta");
    meta.appendChild(el("span", "", item.time || ""));
    if (item.style) meta.appendChild(el("span", "", item.style));
    meta.appendChild(el("span", "", fmtBytes(item.size)));
    card.appendChild(holder);
    card.appendChild(meta);
    card.addEventListener("click", function () {
      downloadImage(item);
    });
    if (item.has_meta && (item.prompt || item.final_prompt)) {
      var actions = el("div", "history-actions");
      var reuse = el("button", "btn ghost small", "改参数");
      reuse.type = "button";
      reuse.addEventListener("click", function (event) {
        event.stopPropagation();
        applyHistory(item);
      });
      if (!item.edited) {
        var redraw = el("button", "btn primary small", "重绘");
        redraw.type = "button";
        redraw.addEventListener("click", function (event) {
          event.stopPropagation();
          redrawHistory(item);
        });
        actions.appendChild(redraw);
      }
      actions.appendChild(reuse);
      card.appendChild(actions);
    }
    return { card: card, holder: holder };
  }

  function updateHistoryPager() {
    var pager = $("history-pager");
    var total = Number(state.historyTotal || 0);
    var shown = state.historyItems.length;
    if (!total) {
      pager.classList.add("hidden");
      return;
    }
    pager.classList.remove("hidden");
    $("history-count").textContent =
      "已显示 " + shown + " / " + total + " 张" +
      (state.historyHasMore ? "（还有更多）" : "（已全部加载）");
    $("btn-history-more").disabled = state.historyLoading || !state.historyHasMore;
    $("btn-history-all").disabled = state.historyLoading || !state.historyHasMore;
  }

  function renderHistory() {
    var box = $("history");
    box.innerHTML = "";
    thumbQueue = [];
    var items = state.historyItems || [];
    if (!items.length) {
      box.innerHTML = '<div class="empty">还没有历史图片。</div>';
      updateHistoryPager();
      return;
    }
    items.forEach(function (item) {
      var built = historyCard(item);
      box.appendChild(built.card);
      thumbQueue.push({ item: item, holder: built.holder });
    });
    updateHistoryPager();
    pumpThumbs();
  }

  function pumpThumbs() {
    while (thumbActive < 3 && thumbQueue.length) {
      var job = thumbQueue.shift();
      thumbActive += 1;
      (async function (task) {
        try {
          var data = await apiGet("thumb", { name: task.item.name });
          if (data && data.thumb) {
            var img = el("img");
            img.src = data.thumb;
            img.alt = task.item.time || "历史图片";
            img.loading = "lazy";
            task.holder.replaceWith(img);
          } else {
            task.holder.textContent = "无预览";
          }
        } catch (err) {
          task.holder.textContent = "加载失败";
        } finally {
          thumbActive -= 1;
          pumpThumbs();
        }
      })(job);
    }
  }

  // ---------- 风格管理 ----------

  function styleRow(id) {
    var rows = state.stylesAdmin || [];
    for (var i = 0; i < rows.length; i += 1) {
      if (rows[i].id === id) return rows[i];
    }
    return null;
  }

  function fillStylePicker(rows, selectedId) {
    var select = $("style-pick");
    select.innerHTML = "";
    (rows || []).forEach(function (row) {
      var tag = row.builtin ? "内置" : "自定义";
      var stateText = row.enabled ? "" : "（已停用）";
      var option = el("option", "", row.name + " · " + tag + stateText);
      option.value = row.id;
      select.appendChild(option);
    });
    if (selectedId && rows.some(function (row) { return row.id === selectedId; })) {
      select.value = selectedId;
    } else if (rows && rows.length) {
      select.selectedIndex = 0;
    }
  }

  function updateStylePreview() {
    var prefix = $("style-prefix").value.trim();
    var suffix = $("style-suffix").value.trim();
    var negative = $("style-negative").value.trim();
    var sample = "一只戴墨镜的橘猫";
    var parts = [prefix, sample, suffix].filter(function (x) { return x; });
    var text = parts.join("，");
    if (negative) text += " ｜ 避免：" + negative;
    $("style-preview").textContent = text || "填写前缀/补充词后可预览最终提示词。";
  }

  function fillStyleForm(row) {
    var idInput = $("style-id");
    var toggle = $("btn-style-toggle");
    var del = $("btn-style-delete");
    if (!row) {
      state.styleEditingId = "";
      idInput.disabled = false;
      idInput.value = "";
      $("style-name").value = "";
      $("style-category").value = "自定义";
      $("style-summary").value = "";
      $("style-prefix").value = "";
      $("style-suffix").value = "";
      $("style-negative").value = "";
      $("style-ratio").value = "";
      $("style-aliases").value = "";
      toggle.disabled = true;
      toggle.textContent = "停用";
      del.disabled = true;
      del.textContent = "删除";
      delete del.dataset.armed;
      updateStylePreview();
      return;
    }
    state.styleEditingId = row.id;
    idInput.value = row.id;
    idInput.disabled = true;
    $("style-name").value = row.name || "";
    $("style-category").value = row.category || "";
    $("style-summary").value = row.summary || "";
    $("style-prefix").value = row.prefix || "";
    $("style-suffix").value = row.suffix || "";
    $("style-negative").value = row.negative || "";
    $("style-ratio").value = row.ratio || "";
    $("style-aliases").value = (row.aliases || []).join("，");
    toggle.disabled = false;
    toggle.textContent = row.enabled ? "停用" : "启用";
    delete del.dataset.armed;
    if (row.builtin) {
      del.textContent = "恢复默认";
      del.disabled = !row.overridden;
    } else {
      del.textContent = "删除";
      del.disabled = false;
    }
    updateStylePreview();
  }

  function hideStylesError() {
    $("styles-error").className = "banner hidden";
  }

  function showStylesError(message) {
    var box = $("styles-error");
    box.textContent = message;
    box.className = "banner";
  }

  async function openStyles() {
    hideStylesError();
    var modal = $("styles-modal");
    modal.classList.remove("hidden");
    modal.setAttribute("aria-hidden", "false");
    $("btn-style-save").disabled = true;
    try {
      var data = await apiGet("style_list");
      state.stylesAdmin = data.styles || [];
      fillStylePicker(state.stylesAdmin, state.styleEditingId);
      fillStyleForm(styleRow($("style-pick").value));
      $("btn-style-save").disabled = false;
    } catch (err) {
      showStylesError("读取风格失败：" + (err && err.message ? err.message : err));
    }
  }

  function closeStyles() {
    var modal = $("styles-modal");
    modal.classList.add("hidden");
    modal.setAttribute("aria-hidden", "true");
    hideStylesError();
  }

  async function saveStyle() {
    var id = $("style-id").value.trim();
    if (!id) {
      showStylesError("请填写风格 ID");
      $("style-id").focus();
      return;
    }
    if (!$("style-name").value.trim()) {
      showStylesError("请填写风格名称");
      $("style-name").focus();
      return;
    }
    var button = $("btn-style-save");
    button.disabled = true;
    hideStylesError();
    try {
      var data = await apiPost("save_style", {
        id: id,
        name: $("style-name").value.trim(),
        category: $("style-category").value.trim(),
        summary: $("style-summary").value.trim(),
        prefix: $("style-prefix").value.trim(),
        suffix: $("style-suffix").value.trim(),
        negative: $("style-negative").value.trim(),
        ratio: $("style-ratio").value.trim(),
        aliases: $("style-aliases").value.trim()
      });
      state.stylesAdmin = data.styles || [];
      fillStylePicker(state.stylesAdmin, id);
      fillStyleForm(styleRow(id));
      await loadState();
      toast("风格已保存：" + $("style-name").value.trim(), "ok");
    } catch (err) {
      showStylesError("保存风格失败：" + (err && err.message ? err.message : err));
    } finally {
      button.disabled = false;
    }
  }

  async function toggleStyle() {
    var row = styleRow($("style-pick").value);
    if (!row) return;
    var button = $("btn-style-toggle");
    button.disabled = true;
    hideStylesError();
    try {
      var data = await apiPost("toggle_style", {
        id: row.id,
        enabled: !row.enabled
      });
      state.stylesAdmin = data.styles || [];
      fillStylePicker(state.stylesAdmin, row.id);
      fillStyleForm(styleRow(row.id));
      await loadState();
      toast((row.enabled ? "已停用：" : "已启用：") + row.name, "ok");
    } catch (err) {
      showStylesError("切换风格状态失败：" + (err && err.message ? err.message : err));
    } finally {
      button.disabled = false;
    }
  }

  async function deleteStyle() {
    var row = styleRow($("style-pick").value);
    if (!row) return;
    var button = $("btn-style-delete");
    if (button.dataset.armed !== row.id) {
      button.dataset.armed = row.id;
      button.textContent = row.builtin ? "确认恢复？" : "确认删除？";
      setTimeout(function () {
        if (button.dataset.armed === row.id) {
          delete button.dataset.armed;
          button.textContent = row.builtin ? "恢复默认" : "删除";
        }
      }, 4000);
      return;
    }
    delete button.dataset.armed;
    button.disabled = true;
    hideStylesError();
    try {
      var data = await apiPost("delete_style", { id: row.id });
      state.stylesAdmin = data.styles || [];
      var nextId = row.builtin ? row.id : (state.stylesAdmin[0] || {}).id;
      fillStylePicker(state.stylesAdmin, nextId);
      fillStyleForm(styleRow($("style-pick").value));
      await loadState();
      toast(data.action || "已删除", "ok");
    } catch (err) {
      showStylesError("删除风格失败：" + (err && err.message ? err.message : err));
    } finally {
      button.disabled = false;
    }
  }

  async function downloadImage(image) {
    if (!image || !image.name) return;
    if (!bridge || typeof bridge.download !== "function") {
      toast("当前版本不支持页面下载，可在服务器数据目录查看：" + image.name, "error", 7000);
      return;
    }
    try {
      var filename = String(image.name).split("/").pop();
      await bridge.download("image", { name: image.name }, filename);
      toast("已开始下载 " + filename, "ok");
    } catch (err) {
      toast("下载失败：" + (err && err.message ? err.message : err), "error", 6000);
    }
  }

  // ---------- 参考图 ----------

  function setReferenceFile(file) {
    if (!file) return;
    if (!/^image\/(png|jpeg|webp)$/.test(file.type)) {
      toast("参考图仅支持 PNG / JPEG / WebP", "error");
      $("reference").value = "";
      return;
    }
    if (file.size > MAX_REFERENCE_BYTES) {
      toast("参考图不能超过 10MB", "error");
      $("reference").value = "";
      return;
    }
    var reader = new FileReader();
    reader.onload = function () {
      state.reference = { name: file.name, dataUrl: String(reader.result || "") };
      $("reference-thumb").src = state.reference.dataUrl;
      $("reference-name").textContent =
        file.name + " · " + (file.size / 1024).toFixed(0) + " KB";
      $("reference-preview").classList.remove("hidden");
    };
    reader.onerror = function () {
      toast("参考图读取失败", "error");
    };
    reader.readAsDataURL(file);
  }

  function clearReference() {
    state.reference = null;
    $("reference").value = "";
    $("reference-thumb").removeAttribute("src");
    $("reference-name").textContent = "";
    $("reference-preview").classList.add("hidden");
  }

  // ---------- 数据加载 ----------

  async function loadState() {
    var data = await apiGet("state");
    state.data = data || {};
    state.stylesById = {};
    (state.data.styles || []).forEach(function (style) {
      state.stylesById[style.id] = style;
    });

    var settings = state.data.settings || {};
    renderStyles(state.data.styles);
    renderPills();

    var counts = $("count");
    var previousCount = counts.value;
    counts.innerHTML = "";
    var max = Math.max(1, Number(settings.max_images || 1));
    for (var i = 1; i <= max; i += 1) {
      var option = el("option", "", i + " 张");
      option.value = String(i);
      counts.appendChild(option);
    }
    var wanted = previousCount && Number(previousCount) <= max
      ? previousCount
      : String(Math.min(Number(settings.default_images || 1), max));
    counts.value = wanted;

    var ratio = $("ratio");
    var preferred = settings.default_ratio || "1:1";
    var hasPreferred = Array.prototype.some.call(ratio.options, function (option) {
      return option.value === preferred;
    });
    if (hasPreferred) ratio.value = preferred;

    $("show-prompt").checked = Boolean(settings.show_prompt);
  }

  async function loadHistory(reset) {
    if (state.historyLoading) return;
    if (reset === undefined) reset = true;
    if (reset) {
      state.historyItems = [];
      state.historyOffset = 0;
      state.historyTotal = 0;
      state.historyHasMore = false;
      $("history").innerHTML = '<div class="empty">加载中…</div>';
    } else if (!state.historyHasMore) {
      return;
    }
    state.historyLoading = true;
    updateHistoryPager();
    try {
      var data = await apiGet("history", {
        limit: 60,
        offset: reset ? 0 : state.historyOffset
      });
      var items = data.items || [];
      if (reset) {
        state.historyItems = items;
      } else {
        state.historyItems = state.historyItems.concat(items);
      }
      state.historyOffset = (Number(data.offset) || 0) + items.length;
      state.historyTotal = Number(data.total) || state.historyItems.length;
      state.historyHasMore = Boolean(data.has_more);
      renderHistory();
    } catch (err) {
      if (!state.historyItems.length) {
        $("history").innerHTML =
          '<div class="empty">历史加载失败：' + escapeHtml(err.message || err) + "</div>";
      } else {
        toast("历史加载失败：" + (err.message || err), "error", 7000);
      }
    } finally {
      state.historyLoading = false;
      updateHistoryPager();
    }
  }

  async function loadAllHistory() {
    if (state.historyLoading) return;
    var guard = 0;
    while (state.historyHasMore && guard < 200) {
      await loadHistory(false);
      guard += 1;
    }
  }

  // ---------- 设置弹层 ----------

  function optionValue(item) {
    return typeof item === "string" ? item : String(item.id || item.value || "");
  }

  function optionLabel(item) {
    if (typeof item === "string") return item;
    return String(item.label || item.name || item.id || item.value || "");
  }

  function fillSelect(select, items, value) {
    select.innerHTML = "";
    (items || []).forEach(function (item) {
      var option = el("option", "", optionLabel(item));
      option.value = optionValue(item);
      select.appendChild(option);
    });
    if (value != null && value !== "") {
      select.value = String(value);
      if (!select.value && select.options.length) select.selectedIndex = 0;
    }
  }

  function fillDatalist(list, items) {
    list.innerHTML = "";
    (items || []).forEach(function (item) {
      var option = document.createElement("option");
      option.value = optionValue(item);
      list.appendChild(option);
    });
  }

  function providerKindMeta(kind) {
    var list = (state.settings && state.settings.provider_kinds) || [];
    for (var i = 0; i < list.length; i += 1) {
      if (list[i].id === kind) return list[i];
    }
    return null;
  }

  function showSettingsError(message) {
    var box = $("settings-error");
    box.textContent = message;
    box.className = "banner";
  }

  function hideSettingsError() {
    $("settings-error").className = "banner hidden";
  }

  function updateBackupHints() {
    var meta = providerKindMeta($("set-backup-provider").value);
    if (!meta) return;
    fillDatalist($("set-backup-model-options"), meta.models || []);
    $("set-backup-model").placeholder = meta.default_model
      ? "默认 " + meta.default_model
      : "填写模型名";
    $("set-backup-base-url").placeholder = meta.default_base_url
      ? "默认 " + meta.default_base_url
      : "mock 不需要接口地址";
    var needsKey = meta.needs_key !== false;
    $("set-backup-api-key").disabled = !needsKey;
    $("set-clear-backup-key").disabled = !needsKey;
    if (!needsKey) {
      $("set-backup-key-hint").textContent = "离线 mock 不需要 API Key。";
    } else {
      $("set-backup-key-hint").textContent = state.settings && state.settings.backup_has_api_key
        ? "已保存密钥：" + state.settings.backup_api_key_masked
        : "尚未保存备用密钥。";
    }
  }

  function updateBackupVisibility() {
    var enabled = $("set-backup-enabled").checked;
    var box = $("set-backup-fields");
    box.classList.toggle("disabled", !enabled);
    Array.prototype.forEach.call(box.querySelectorAll("input, select"), function (node) {
      node.disabled = !enabled;
    });
    if (enabled) updateBackupHints();
  }

  async function switchModel(uid) {
    var settings = state.settings || {};
    if (!uid || uid === settings.active_uid) return;
    hideSettingsError();
    try {
      var data = await apiPost("switch_model", { uid: uid });
      settings.active_uid = data.active_uid || uid;
      settings.active_model = data.active_model || {};
      settings.models = data.models || settings.models || [];
      settings.model_preset = data.model_preset || null;
      renderModelList(settings);
      await loadState();
      toast("已切换模型：" + modelLabel(settings.active_model || {}), "ok");
    } catch (err) {
      showSettingsError("切换模型失败：" + (err && err.message ? err.message : err));
    }
  }

  function modelLabel(info) {
    if (!info || !info.model) return "未选择";
    return (info.provider_name || info.provider || "") + " · " + info.model;
  }

  function renderModelList(data) {
    var box = $("model-list");
    box.innerHTML = "";
    var models = data.models || [];
    var activeUid = data.active_uid || "";
    var active = data.active_model || {};
    $("active-model-hint").textContent = active && active.model
      ? "当前全局模型：" + modelLabel(active) + "（" + (active.kind || "") + "）"
      : "还没有模型，请先在下方添加提供商和模型。";
    var preset = data.model_preset;
    $("model-preset-hint").textContent = preset
      ? "自动附加（" + preset.name + "）正面：" +
        (preset.positive || []).join(", ") + " ｜ 负面：" +
        (preset.negative || []).join(", ")
      : "当前模型不会自动附加额外正/负面词。";
    if (!models.length) {
      box.innerHTML = '<div class="empty">暂无模型。先在下方「模型提供商」里新增提供商并填写模型列表。</div>';
      return;
    }
    var groups = [];
    var groupMap = {};
    models.forEach(function (row) {
      var key = row.provider_id || row.provider_name || "other";
      if (!groupMap[key]) {
        groupMap[key] = { name: row.provider_name || key, rows: [] };
        groups.push(groupMap[key]);
      }
      groupMap[key].rows.push(row);
    });
    groups.forEach(function (group) {
      box.appendChild(el("div", "model-group-title", group.name));
      group.rows.forEach(function (row) {
        var activeRow = row.uid === activeUid;
        var button = el("button", "model-item" + (activeRow ? " active" : ""));
        button.type = "button";
        button.title = "点击设为全局默认模型";
        button.appendChild(el("span", "model-name", row.model));
        button.appendChild(el("span", "model-kind", row.kind || ""));
        if (activeRow) button.appendChild(el("span", "model-check", "✓ 当前"));
        button.addEventListener("click", function () {
          switchModel(row.uid);
        });
        box.appendChild(button);
      });
    });
  }

  function renderProviders(data) {
    var box = $("provider-list");
    box.innerHTML = "";
    var providers = data.providers || [];
    if (!providers.length) {
      box.innerHTML = '<div class="empty">还没有提供商。</div>';
      return;
    }
    providers.forEach(function (provider) {
      var card = el("div", "provider-card");
      var head = el("div", "provider-head");
      head.appendChild(el("strong", "", provider.name));
      head.appendChild(el("span", "provider-kind", provider.kind));
      card.appendChild(head);
      var metaBits = [provider.model_count + " 个模型"];
      if (provider.base_url) metaBits.push(provider.base_url);
      metaBits.push(provider.has_key ? "密钥 " + (provider.api_key_masked || "已保存") : "未配置密钥");
      card.appendChild(el("div", "provider-meta", metaBits.join(" · ")));
      var models = el("div", "provider-models");
      (provider.models || []).forEach(function (model) {
        models.appendChild(el("span", "model-chip", model));
      });
      card.appendChild(models);
      var actions = el("div", "provider-actions");
      var edit = el("button", "btn ghost small", "编辑");
      edit.type = "button";
      edit.addEventListener("click", function () {
        openProviderEditor(provider.id);
      });
      var del = el("button", "btn danger ghost small", "删除");
      del.type = "button";
      del.addEventListener("click", function () {
        deleteProvider(provider.id, del);
      });
      actions.appendChild(edit);
      actions.appendChild(del);
      card.appendChild(actions);
      box.appendChild(card);
    });
  }

  function updateProviderKindHints() {
    var meta = providerKindMeta($("provider-kind").value);
    if (!meta) return;
    $("provider-base-url").placeholder = meta.default_base_url
      ? "默认 " + meta.default_base_url
      : "mock 不需要接口地址";
    $("provider-models").placeholder = meta.models && meta.models.length
      ? "每行一个模型，例如：\n" + meta.models.slice(0, 4).join("\n")
      : "每行一个模型";
    var needsKey = meta.needs_key !== false;
    $("provider-api-key").disabled = !needsKey;
    $("provider-clear-key").disabled = !needsKey;
  }

  function openProviderEditor(providerId) {
    var data = state.settings || {};
    var provider = null;
    (data.providers || []).forEach(function (item) {
      if (item.id === providerId) provider = item;
    });
    var editor = $("provider-editor");
    editor.classList.remove("hidden");
    $("provider-editor-title").textContent = provider ? "编辑提供商：" + provider.name : "新增提供商";
    $("provider-id").value = provider ? provider.id : "";
    $("provider-name").value = provider ? provider.name : "";
    fillSelect(
      $("provider-kind"),
      data.provider_kinds || [],
      provider ? provider.kind : "openai"
    );
    fillSelect(
      $("provider-quality"),
      data.quality_options || ["auto"],
      provider ? provider.quality || "auto" : "auto"
    );
    $("provider-base-url").value = provider ? provider.base_url || "" : "";
    $("provider-api-key").value = "";
    $("provider-api-key").placeholder = provider && provider.has_key
      ? "已保存 " + (provider.api_key_masked || "") + "，留空不修改"
      : "粘贴 API Key";
    $("provider-clear-key").checked = false;
    $("provider-models").value = provider ? (provider.models || []).join("\n") : "";
    var needsKey = (providerKindMeta(provider ? provider.kind : "openai") || {}).needs_key !== false;
    $("provider-api-key").disabled = !needsKey;
    $("provider-clear-key").disabled = !needsKey;
    $("provider-key-hint").textContent = provider && provider.has_key
      ? "已保存密钥：" + (provider.api_key_masked || "")
      : "尚未保存密钥。";
    updateProviderKindHints();
    editor.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  function applyCatalogData(data) {
    var settings = state.settings || (state.settings = {});
    if (data.providers) settings.providers = data.providers;
    if (data.models) settings.models = data.models;
    if (data.active_uid) settings.active_uid = data.active_uid;
    if (data.active_model) settings.active_model = data.active_model;
    if ("model_preset" in data) settings.model_preset = data.model_preset;
    renderModelList(settings);
    renderProviders(settings);
  }

  async function saveProvider() {
    var id = $("provider-id").value.trim();
    var name = $("provider-name").value.trim();
    if (!name) {
      showSettingsError("请填写提供商名称");
      $("provider-name").focus();
      return;
    }
    var models = $("provider-models").value
      .split(/[\n,，]+/)
      .map(function (item) { return item.trim(); })
      .filter(function (item) { return item; });
    if (!models.length) {
      showSettingsError("请至少填写一个模型（每行一个）");
      $("provider-models").focus();
      return;
    }
    var button = $("btn-provider-save");
    button.disabled = true;
    hideSettingsError();
    try {
      var data = await apiPost("save_provider", {
        id: id,
        name: name,
        kind: $("provider-kind").value,
        base_url: $("provider-base-url").value.trim(),
        api_key: $("provider-api-key").value.trim(),
        clear_api_key: $("provider-clear-key").checked,
        quality: $("provider-quality").value,
        models: models
      });
      applyCatalogData(data);
      $("provider-editor").classList.add("hidden");
      await loadState();
      toast(data.message || "提供商已保存", "ok");
    } catch (err) {
      showSettingsError("保存提供商失败：" + (err && err.message ? err.message : err));
    } finally {
      button.disabled = false;
    }
  }

  async function deleteProvider(providerId, button) {
    if (button.dataset.armed !== providerId) {
      button.dataset.armed = providerId;
      button.textContent = "确认删除？";
      setTimeout(function () {
        if (button.dataset.armed === providerId) {
          delete button.dataset.armed;
          button.textContent = "删除";
        }
      }, 4000);
      return;
    }
    delete button.dataset.armed;
    button.disabled = true;
    hideSettingsError();
    try {
      var data = await apiPost("delete_provider", { id: providerId });
      if ($("provider-id").value === providerId) {
        $("provider-editor").classList.add("hidden");
      }
      applyCatalogData(data);
      await loadState();
      toast("提供商已删除", "ok");
    } catch (err) {
      showSettingsError("删除提供商失败：" + (err && err.message ? err.message : err));
    } finally {
      button.disabled = false;
      button.textContent = "删除";
    }
  }

  function fillSettingsForm(data) {
    var providerKinds = data.provider_kinds || [];
    fillSelect($("set-response-format"), data.response_formats || [], data.openai_response_format);
    fillSelect($("set-backup-provider"), providerKinds, data.backup_provider);
    fillSelect($("set-default-style"), data.styles || [], data.default_style);
    fillSelect($("set-default-ratio"), data.ratios || [], data.default_ratio);
    var counts = [];
    var max = Math.max(1, Number(data.max_images || 1));
    for (var i = 1; i <= max; i += 1) {
      counts.push({ id: String(i), label: i + " 张" });
    }
    fillSelect($("set-default-images"), counts, String(data.default_images || 1));

    $("set-backup-enabled").checked = Boolean(data.backup_enabled);
    $("set-backup-model").value = data.backup_model || "";
    $("set-backup-base-url").value = data.backup_base_url || "";
    $("set-backup-api-key").value = "";
    $("set-backup-api-key").placeholder = data.backup_has_api_key
      ? "已保存 " + data.backup_api_key_masked + "，留空不修改"
      : "粘贴备用 API Key";
    $("set-clear-backup-key").checked = false;
    $("set-prompt-enhance").checked = Boolean(data.prompt_enhance);

    $("provider-editor").classList.add("hidden");
    renderModelList(data);
    renderProviders(data);
    updateBackupVisibility();
  }

  async function reloadSettingsForm() {
    var data = await apiGet("settings");
    state.settings = data || {};
    fillSettingsForm(state.settings);
    return state.settings;
  }

  function settingsPayload() {
    return {
      openai_response_format: $("set-response-format").value,
      backup_enabled: $("set-backup-enabled").checked,
      backup_provider: $("set-backup-provider").value,
      backup_model: $("set-backup-model").value.trim(),
      backup_base_url: $("set-backup-base-url").value.trim(),
      backup_api_key: $("set-backup-api-key").value.trim(),
      clear_backup_api_key: $("set-clear-backup-key").checked,
      default_style: $("set-default-style").value,
      default_ratio: $("set-default-ratio").value,
      default_images: Number($("set-default-images").value || 1),
      prompt_enhance: $("set-prompt-enhance").checked
    };
  }

  async function openSettings() {
    hideSettingsError();
    var modal = $("settings-modal");
    modal.classList.remove("hidden");
    modal.setAttribute("aria-hidden", "false");
    $("btn-settings-save").disabled = true;
    try {
      var data = await apiGet("settings");
      state.settings = data || {};
      fillSettingsForm(state.settings);
      $("btn-settings-save").disabled = false;
    } catch (err) {
      showSettingsError("读取设置失败：" + (err && err.message ? err.message : err));
    }
  }

  function closeSettings() {
    var modal = $("settings-modal");
    modal.classList.add("hidden");
    modal.setAttribute("aria-hidden", "true");
    hideSettingsError();
  }

  async function saveSettings() {
    var button = $("btn-settings-save");
    button.disabled = true;
    button.textContent = "保存中…";
    hideSettingsError();
    try {
      var data = await apiPost("save_settings", settingsPayload());
      if (data && data.warning) {
        toast(data.warning, "error", 9000);
      } else {
        toast("设置已保存", "ok");
      }
      closeSettings();
      await loadState();
      await loadHistory();
    } catch (err) {
      showSettingsError("保存失败：" + (err && err.message ? err.message : err));
    } finally {
      button.disabled = false;
      button.textContent = "保存设置";
    }
  }

  // ---------- 动作 ----------

  async function generate() {
    if (state.busy) return;
    hideBanner();
    var prompt = $("prompt").value.trim();
    if (!prompt && !state.reference) {
      toast("先写点画面描述，或上传一张参考图", "error");
      $("prompt").focus();
      return;
    }

    var action = state.reference ? "正在改图" : "正在绘制";
    var startedAt = Date.now();
    setBusy(true, action + "…");
    var timer = setInterval(function () {
      $("overlay-text").textContent =
        action + "… " + ((Date.now() - startedAt) / 1000).toFixed(1) + "s";
    }, 100);

    try {
      var data = await apiPost("generate", {
        prompt: prompt,
        image: state.reference ? state.reference.dataUrl : "",
        style: $("style").value,
        ratio: $("ratio").value,
        count: Number($("count").value || 1),
        negative: $("negative").value.trim()
      });
      renderResults(data);
      var promptBox = $("final-prompt");
      if ($("show-prompt").checked && data.prompt) {
        promptBox.textContent = data.prompt;
        promptBox.classList.remove("hidden");
      } else {
        promptBox.textContent = "";
        promptBox.classList.add("hidden");
      }
      toast("完成：" + (data.count || 0) + " 张，用时 " + (data.elapsed || 0) + "s", "ok");
      try {
        await loadState();
      } catch (err) {
        /* 状态刷新失败不影响出图 */
      }
      loadHistory();
    } catch (err) {
      var message = err && err.message ? err.message : String(err);
      showBanner(message);
      toast(message, "error", 8000);
    } finally {
      clearInterval(timer);
      setBusy(false);
    }
  }

  async function reloadConfig() {
    try {
      var data = await apiPost("reload", {});
      toast("已重载：" + data.styles + " 种风格，" + data.providers + " 个服务商", "ok");
      await loadState();
      await loadHistory();
    } catch (err) {
      toast("重载失败：" + (err.message || err), "error", 7000);
    }
  }

  async function cleanup() {
    var button = $("btn-cleanup");
    if (!button.dataset.armed) {
      button.dataset.armed = "1";
      button.textContent = "再点一次确认清理";
      setTimeout(function () {
        delete button.dataset.armed;
        button.textContent = "清理旧图";
      }, 4000);
      return;
    }
    delete button.dataset.armed;
    button.textContent = "清理旧图";
    try {
      var data = await apiPost("cleanup", {});
      toast(
        "已删除 " + (data.deleted || 0) + " 张，剩余 " + (data.remaining || 0) + " 张",
        "ok"
      );
      await loadState();
      loadHistory();
    } catch (err) {
      toast("清理失败：" + (err.message || err), "error", 7000);
    }
  }

  // ---------- 初始化 ----------

  function bindEvents() {
    $("btn-generate").addEventListener("click", generate);
    $("btn-settings").addEventListener("click", openSettings);
    $("btn-settings-close").addEventListener("click", closeSettings);
    $("btn-settings-cancel").addEventListener("click", closeSettings);
    $("btn-settings-save").addEventListener("click", saveSettings);
    $("btn-styles").addEventListener("click", openStyles);
    $("btn-styles-close").addEventListener("click", closeStyles);
    $("btn-styles-cancel").addEventListener("click", closeStyles);
    $("btn-style-save").addEventListener("click", saveStyle);
    $("style-pick").addEventListener("change", function () {
      fillStyleForm(styleRow($("style-pick").value));
    });
    $("btn-style-new").addEventListener("click", function () {
      fillStyleForm(null);
      $("style-pick").value = "";
      $("style-id").focus();
    });
    $("btn-style-toggle").addEventListener("click", toggleStyle);
    $("btn-style-delete").addEventListener("click", deleteStyle);
    ["style-prefix", "style-suffix", "style-negative"].forEach(function (id) {
      $(id).addEventListener("input", updateStylePreview);
    });
    $("btn-reload").addEventListener("click", reloadConfig);
    $("btn-cleanup").addEventListener("click", cleanup);
    $("btn-history").addEventListener("click", function () { loadHistory(true); });
    $("btn-history-more").addEventListener("click", function () { loadHistory(false); });
    $("btn-history-all").addEventListener("click", loadAllHistory);
    $("style").addEventListener("change", updateStyleHint);
    $("reference").addEventListener("change", function () {
      setReferenceFile(this.files && this.files[0]);
    });
    $("btn-reference-clear").addEventListener("click", clearReference);
    $("btn-provider-new").addEventListener("click", function () {
      openProviderEditor(null);
      $("provider-name").focus();
    });
    $("btn-provider-save").addEventListener("click", saveProvider);
    $("btn-provider-cancel").addEventListener("click", function () {
      $("provider-editor").classList.add("hidden");
    });
    $("provider-kind").addEventListener("change", updateProviderKindHints);
    $("set-backup-provider").addEventListener("change", updateBackupHints);
    $("set-backup-enabled").addEventListener("change", updateBackupVisibility);
    $("settings-modal").addEventListener("click", function (event) {
      if (event.target === $("settings-modal")) closeSettings();
    });
    $("styles-modal").addEventListener("click", function (event) {
      if (event.target === $("styles-modal")) closeStyles();
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        if (!$("styles-modal").classList.contains("hidden")) closeStyles();
        else if (!$("settings-modal").classList.contains("hidden")) closeSettings();
      }
    });
    $("prompt").addEventListener("input", function () {
      $("prompt-count").textContent = String($("prompt").value.length);
    });
    $("prompt").addEventListener("keydown", function (event) {
      if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        generate();
      }
    });
  }

  async function init() {
    bindEvents();
    if (!bridge) {
      showBanner(
        "未能加载插件页面桥接（bridge SDK）。请确认 AstrBot 版本支持插件页面，并重新打开本页。"
      );
      $("btn-generate").disabled = true;
      return;
    }
    try {
      if (typeof bridge.ready === "function") await bridge.ready();
    } catch (err) {
      /* ready 失败不阻塞，后续调用会给出具体错误 */
    }
    try {
      await loadState();
    } catch (err) {
      showBanner("读取插件状态失败：" + (err.message || err));
    }
    try {
      await loadHistory();
    } catch (err) {
      /* loadHistory 内部已处理 */
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
