"use strict";

(() => {
  const tg = window.Telegram?.WebApp;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const state = { boot: null, screen: "home", tab: "ready", posts: {}, channels: null, settings: null };
  const REFRESH_MS = 60000;

  // ---- utils -----------------------------------------------------------------------------
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const haptic = (kind) => tg?.HapticFeedback?.notificationOccurred?.(kind);
  const fmtTime = (value) => value
    ? new Intl.DateTimeFormat("uk-UA", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", timeZone: state.boot?.timezone })
        .format(new Date(value))
    : "";

  function toast(text, error = false) {
    const el = $("#toast");
    el.textContent = text;
    el.classList.toggle("err", error);
    el.classList.remove("hidden");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => el.classList.add("hidden"), 2600);
    haptic(error ? "error" : "success");
  }

  async function api(path, { method = "GET", body } = {}) {
    const headers = { "X-Telegram-Init-Data": tg?.initData || "" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Помилка ${response.status}`);
    return data;
  }

  async function run(button, task, success) {
    if (button) button.disabled = true;
    try {
      const result = await task();
      if (success) toast(typeof success === "function" ? success(result) : success);
      return result;
    } catch (error) {
      toast(error.message, true);
      return null;
    } finally {
      if (button) button.disabled = false;
    }
  }

  // ---- navigation --------------------------------------------------------------------------
  function show(screen, tab) {
    state.screen = screen;
    $$(".screen").forEach((s) => s.classList.toggle("active", s.dataset.screen === screen));
    $$(".tabbar button").forEach((b) => b.classList.toggle("active", b.dataset.nav === screen));
    if (screen === "home") tg?.BackButton?.hide();
    else tg?.BackButton?.show();
    if (screen === "queue") loadQueue(tab || state.tab);
    if (screen === "channels") loadChannels();
    if (screen === "settings") renderSettings();
    if (screen === "home") loadHome();
    window.scrollTo(0, 0);
  }

  // ---- home --------------------------------------------------------------------------------
  async function loadBoot() {
    state.boot = await api("/api/bootstrap");
    state.settings = state.boot.settings;
    const { stats, system, workspace, brand } = state.boot;
    document.title = brand;
    $("#brandName").textContent = brand.toLowerCase().replace(/[^a-z0-9а-яіїєґ]+/gi, "_").replace(/^_|_$/g, "");
    $("#sReady").textContent = stats.ready || 0;
    $("#sScheduled").textContent = stats.scheduled || 0;
    $("#sPublished").textContent = stats.published || 0;
    $("#sFailed").textContent = stats.failed || 0;
    $("#sFailedBox").classList.toggle("hidden", !stats.failed);
    $("#onboarding").classList.toggle("hidden", workspace.targets > 0 && workspace.sources > 0);
    const badge = $("#queueBadge");
    badge.textContent = stats.ready || 0;
    badge.classList.toggle("hidden", !stats.ready);
    const pill = $("#statusPill");
    const level = !system.healthy ? "bad" : system.reader_online ? "ok" : "warn";
    pill.innerHTML = `<i class="dot ${level}"></i><span>${level === "ok" ? "online" : level === "warn" ? "reader offline" : "degraded"}</span>`;
  }

  async function loadHome() {
    try {
      await loadBoot();
      const [ready, analytics] = await Promise.all([api("/api/posts?tab=ready&limit=5"), api("/api/analytics")]);
      renderList($("#homeQueue"), ready.items, "Готових постів поки немає — нові з’являться автоматично.");
      renderChart(analytics.days || []);
    } catch (error) {
      $("#homeQueue").innerHTML = `<div class="empty">${esc(error.message)}</div>`;
    }
  }

  function renderChart(days) {
    const max = Math.max(1, ...days.map((d) => d.total));
    $("#analytics").innerHTML = days.map((d) => {
      const total = Math.round((d.total / max) * 100);
      const published = d.total ? Math.round(((d.published || 0) / d.total) * 100) : 0;
      return `<div class="bar" title="${d.total} отримано, ${d.published || 0} опубліковано">
        <i style="height:${Math.max(total, 3)}%"><b style="height:${published}%"></b></i><span>${d.day.slice(8)}</span></div>`;
    }).join("");
  }

  // ---- posts -------------------------------------------------------------------------------
  function postItem(post) {
    state.posts[post.id] = post;
    const media = post.media[0];
    const thumb = media && media.type === "photo" ? `<img src="${esc(media.url)}" alt="" loading="lazy">` : `<div class="thumb">${media ? "▶" : "✎"}</div>`;
    return `<button class="post" data-action="open-post" data-id="${post.id}">${thumb}<div class="body">
      <div class="meta">${statusTag(post)}<span class="score">${post.score}%</span><span>${esc(post.source)}</span>${post.target ? `<span>→ ${esc(post.target.title)}</span>` : ""}</div>
      <div class="excerpt">${esc(post.text_plain)}</div></div></button>`;
  }

  function renderList(container, items, emptyText) {
    container.innerHTML = items.length ? items.map(postItem).join("") : `<div class="empty">${esc(emptyText)}</div>`;
  }

  async function loadQueue(tab) {
    state.tab = tab;
    $$("#queueTabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    const list = $("#queueList");
    list.innerHTML = '<div class="skeleton"></div><div class="skeleton"></div>';
    try {
      const data = await api(`/api/posts?tab=${tab}&limit=50`);
      renderList(list, data.items, { ready: "Черга порожня.", scheduled: "Нічого не заплановано.", failed: "Помилок немає 🎉", archive: "Архів порожній." }[tab]);
    } catch (error) {
      list.innerHTML = `<div class="empty">${esc(error.message)}</div>`;
    }
  }

  function statusTag(post) {
    const tags = {
      ready: ["ok", "ready"],
      scheduled: ["plan", `plan ${fmtTime(post.scheduled_at)}`],
      failed: ["err", "error"],
      published: ["ok", "sent"],
    };
    const [kind, label] = tags[post.status] || ["", post.status];
    return `<span class="tag ${kind}">${esc(label)}</span>`;
  }

  function openSheet(html, title = "auto_posting.sh") {
    $("#sheetTitle").dataset.title = title;
    $("#sheetContent").innerHTML = html;
    $("#sheet").classList.remove("hidden");
    document.body.style.overflow = "hidden";
    tg?.BackButton?.show();
  }

  function closeSheet() {
    $("#sheet").classList.add("hidden");
    document.body.style.overflow = "";
    if (state.screen === "home") tg?.BackButton?.hide();
  }

  function renderPost(post) {
    state.posts[post.id] = post;
    const media = post.media.map((m) => m.type === "video"
      ? `<video src="${esc(m.url)}" controls preload="metadata"></video>`
      : `<img src="${esc(m.url)}" alt="">`).join("");
    const editable = ["ready", "scheduled", "failed"].includes(post.status);
    const hasPhoto = post.media.some((m) => m.type === "photo") && !post.source.startsWith("web:");
    const hasEdited = post.media.some((m) => m.edited);
    const targets = state.channels?.targets || [];
    const buttons = [];
    const btn = (action, label, cls = "") => `<button class="btn ${cls}" data-action="${action}">${label}</button>`;
    if (post.status === "ready") {
      buttons.push(btn("publish", "▶ Опублікувати", "primary"), btn("enqueue", "⏱ У чергу"));
    } else if (post.status === "scheduled") {
      buttons.push(btn("publish", "▶ Зараз", "primary"), btn("unschedule", "↶ Зняти з плану"));
    } else if (post.status === "failed") {
      buttons.push(btn("publish", "↻ Повторити", "primary wide"));
    }
    if (editable) {
      buttons.push(btn("schedule", "◷ Запланувати"), btn("edit", "✎ Текст"), btn("regenerate", "⟳ Інший варіант"), btn("source-text", "⌕ Джерело"));
      if (hasPhoto) buttons.push(btn("clean-photos", "◐ Почистити фото"));
      if (hasEdited) buttons.push(btn("restore-photos", "↶ Оригінал фото"));
      if (targets.length > 1) buttons.push(btn("choose-target", "⇄ Канал"));
      buttons.push(btn("reject", "✕ Відхилити", "danger"));
    }
    openSheet(`
      ${media ? `<div class="media-strip">${media}</div>` : ""}
      <div class="meta">${statusTag(post)}<span>#${post.id}</span><span class="score">ai ${post.score}%</span><span>${esc(post.source)}</span>
        ${post.target ? `<span>→ ${esc(post.target.title)}</span>` : ""}
        ${post.published_at ? `<span>sent ${fmtTime(post.published_at)}</span>` : ""}</div>
      ${post.last_error && post.status === "failed" ? `<div class="error">${esc(post.last_error)}</div>` : ""}
      <div class="post-text">${post.text_html}</div>
      <div class="btn-grid" data-post="${post.id}">${buttons.join("")}</div>`, `post_${post.id}.log`);
  }

  async function openPost(id) {
    if (!state.channels) state.channels = await api("/api/channels").catch(() => null);
    const cached = state.posts[id];
    if (cached) renderPost(cached);
    const fresh = await run(null, () => api(`/api/posts/${id}`));
    if (fresh) renderPost(fresh);
  }

  function refreshAfterChange() {
    closeSheet();
    if (state.screen === "queue") loadQueue(state.tab);
    else loadHome();
  }

  // ---- editor ----------------------------------------------------------------------------------
  function domToTelegramHtml(node) {
    let out = "";
    node.childNodes.forEach((child) => {
      if (child.nodeType === Node.TEXT_NODE) { out += esc(child.textContent); return; }
      if (child.nodeType !== Node.ELEMENT_NODE) return;
      const tag = child.tagName.toLowerCase();
      const inner = domToTelegramHtml(child);
      if (tag === "b" || tag === "strong") out += `<b>${inner}</b>`;
      else if (tag === "i" || tag === "em") out += `<i>${inner}</i>`;
      else if (tag === "blockquote") out += `<blockquote>${inner}</blockquote>`;
      else if (tag === "tg-emoji" && /^\d+$/.test(child.getAttribute("emoji-id") || "")) out += `<tg-emoji emoji-id="${child.getAttribute("emoji-id")}">${esc(child.textContent)}</tg-emoji>`;
      else if (tag === "br") out += "\n";
      else if (tag === "div" || tag === "p") out += (out && !out.endsWith("\n") ? "\n" : "") + inner;
      else out += inner;
    });
    return out;
  }

  function openEditor(post) {
    const palette = (state.boot?.premium_palette || []).map((e) =>
      `<button type="button" data-action="insert-emoji" data-emoji-id="${esc(e.id)}" data-fallback="${esc(e.fallback)}">${esc(e.fallback)}</button>`).join("");
    openSheet(`<h3>Редагування #${post.id}</h3>
      <div class="toolbar"><button data-format="bold"><b>B</b></button><button data-format="italic"><i>I</i></button><button data-format="quote">❝ Цитата</button></div>
      <div class="editor" id="editor" contenteditable="true">${post.text_html}</div>
      ${palette ? `<small>Premium emoji з твоїх постів</small><div class="palette">${palette}</div>` : ""}
      <div class="btn-grid"><button class="btn" data-action="back-to-post" data-id="${post.id}">Скасувати</button>
      <button class="btn primary" data-action="save-text" data-id="${post.id}">Зберегти</button></div>`);
  }

  function wrapSelection(tag) {
    const selection = window.getSelection();
    if (!selection.rangeCount || selection.isCollapsed) return;
    const range = selection.getRangeAt(0);
    if (!$("#editor").contains(range.commonAncestorContainer)) return;
    const el = document.createElement(tag);
    el.appendChild(range.extractContents());
    range.insertNode(el);
    selection.removeAllRanges();
  }

  function insertEmoji(id, fallback) {
    const editor = $("#editor");
    const el = document.createElement("tg-emoji");
    el.setAttribute("emoji-id", id);
    el.textContent = fallback;
    const selection = window.getSelection();
    if (selection.rangeCount && editor.contains(selection.anchorNode)) {
      const range = selection.getRangeAt(0);
      range.deleteContents();
      range.insertNode(el);
      range.setStartAfter(el);
    } else {
      editor.appendChild(el);
    }
  }

  // ---- post dialogs ----------------------------------------------------------------------------
  function scheduleDialog(post) {
    const tz = state.boot?.timezone || "Europe/Kyiv";
    const local = new Date(Date.now() + 3600000).toLocaleString("sv-SE", { timeZone: tz }).slice(0, 16).replace(" ", "T");
    openSheet(`<h3>Запланувати #${post.id}</h3><small>Часовий пояс каналу: ${esc(tz)}</small>
      <div class="field"><input type="datetime-local" id="scheduleAt" value="${local}"></div>
      <div class="btn-grid"><button class="btn" data-action="back-to-post" data-id="${post.id}">Назад</button>
      <button class="btn primary" data-action="schedule-save" data-id="${post.id}">Запланувати</button></div>`);
  }

  function rejectDialog(post) {
    const reasons = [["stale", "◷ Неактуальна"], ["weak", "▽ Слабка"], ["duplicate", "⧉ Повтор"], ["topic", "⌖ Не та тема"], ["bad_source", "⚠ Слабке джерело"]];
    openSheet(`<h3>Чому відхиляємо #${post.id}?</h3><small>Причина навчає AI і запускає пошук заміни.</small>
      <div class="choice">${reasons.map(([code, label]) => `<button class="btn" data-action="reject-save" data-id="${post.id}" data-reason="${code}">${label}</button>`).join("")}
      <textarea id="rejectCustom" placeholder="Або напиши свою причину"></textarea>
      <button class="btn" data-action="reject-save" data-id="${post.id}" data-reason="custom">Відхилити зі своєю причиною</button>
      <button class="btn" data-action="reject-save" data-id="${post.id}" data-reason="skip">» Просто пропустити</button>
      <button class="btn" data-action="back-to-post" data-id="${post.id}">Назад</button></div>`);
  }

  function targetDialog(post) {
    const targets = state.channels?.targets || [];
    openSheet(`<h3>Канал для #${post.id}</h3><div class="choice">${targets.map((t) =>
      `<button class="btn" data-action="target-save" data-id="${post.id}" data-target="${t.id}">${post.target?.id === t.id ? "✅ " : ""}${esc(t.title)}</button>`).join("")}
      <button class="btn" data-action="back-to-post" data-id="${post.id}">Назад</button></div>`);
  }

  // ---- channels ---------------------------------------------------------------------------------
  async function loadChannels() {
    try {
      state.channels = await api("/api/channels");
    } catch (error) {
      $("#targetsList").innerHTML = `<div class="empty">${esc(error.message)}</div>`;
      return;
    }
    const { targets, sources } = state.channels;
    $("#targetsList").innerHTML = targets.length ? targets.map((t) => `<div class="channel ${t.is_default ? "default" : ""}">
        <div class="head"><div><b>${esc(t.title)}</b> ${t.is_default ? '<span class="tag ok">default</span>' : ""}
          <small>${esc(t.channel_ref)} · ${t.source_count} src</small></div></div>
        <div class="sig">${t.signature_html ? `— ${t.signature_html}` : "— без підпису"}</div>
        <div class="actions">
          <button data-action="signature" data-id="${t.id}">підпис</button>
          ${t.is_default ? "" : `<button data-action="target-default" data-id="${t.id}">default</button>`}
          <button class="danger" data-action="target-delete" data-id="${t.id}">rm</button>
        </div></div>`).join("")
      : '<div class="empty">Додай канал, у який публікувати. Бот (і Premium-акаунт) мають бути його адмінами.</div>';
    const options = (selected) => targets.map((t) => `<option value="${t.id}" ${t.id === selected ? "selected" : ""}>${esc(t.title)}</option>`).join("");
    $("#sourcesList").innerHTML = sources.length ? sources.map((s) => `<div class="source">
        <div class="name"><b>@${esc(s.username)}</b>${s.available ? "" : '<small style="color:var(--danger)">недоступне для reader</small>'}</div>
        ${targets.length > 1 ? `<select data-action="route" data-id="${s.id}">${options(s.target_id)}</select>` : ""}
        <button class="del" data-action="source-delete" data-id="${s.id}" aria-label="Видалити">×</button></div>`).join("")
      : '<div class="empty">Додай публічні Telegram-канали, з яких брати новини.</div>';
  }

  function formDialog({ title, fields, submit, hint = "" }) {
    openSheet(`<h3>${esc(title)}</h3>${hint ? `<small>${hint}</small>` : ""}
      ${fields.map((f) => `<div class="field"><label>${esc(f.label)}</label>${f.multiline
        ? `<textarea id="f_${f.name}" placeholder="${esc(f.placeholder || "")}">${esc(f.value || "")}</textarea>`
        : `<input id="f_${f.name}" type="${f.type || "text"}" placeholder="${esc(f.placeholder || "")}" value="${esc(f.value || "")}">`}</div>`).join("")}
      <div class="btn-grid"><button class="btn" data-action="close-sheet">Скасувати</button><button class="btn primary" id="formSubmit">Зберегти</button></div>`);
    $("#formSubmit").addEventListener("click", async (event) => {
      const values = Object.fromEntries(fields.map((f) => [f.name, $(`#f_${f.name}`).value.trim()]));
      const ok = await run(event.currentTarget, () => submit(values), "Збережено");
      if (ok !== null) closeSheet();
    });
  }

  // ---- settings ---------------------------------------------------------------------------------
  function renderSettings() {
    const s = state.settings;
    if (!s) return;
    $$("[data-setting]").forEach((input) => {
      const key = input.dataset.setting;
      let value = s[key];
      if (key === "publish_mode" || key === "photo_edit_mode") value = value === "auto";
      input.checked = input.hasAttribute("data-inverse") ? !value : Boolean(value);
    });
    $$("[data-step-setting]").forEach((el) => {
      const key = el.dataset.stepSetting;
      el.innerHTML = `<button data-action="step" data-key="${key}" data-delta="-${el.dataset.step}">−</button><b>${s[key]}</b>
        <button data-action="step" data-key="${key}" data-delta="${el.dataset.step}">+</button>`;
    });
    const short = (v) => (v ? v.slice(0, 60) : "стандарт");
    $("#pTopic").textContent = short(s.channel_topic);
    $("#pText").textContent = short(s.text_prompt_custom);
    $("#pEmoji").textContent = short(s.emoji_prompt_custom);
    $("#pImage").textContent = short(s.image_prompt_custom);
    $("#pKey").textContent = s.openai.custom ? `власний ${s.openai.masked}` : s.openai.shared_available ? "спільний ключ платформи" : "не задано";
    $("#quotaList").innerHTML = Object.entries(s.quotas).map(([key, q]) => `<div class="quota"><b>${esc(q.label)}</b>
      <div class="line"><span>Постів: ${q.count}/${q.quota}</span><span class="stepper"><button data-action="step" data-key="quota_${key}" data-delta="-1">−</button><b>${q.quota}</b><button data-action="step" data-key="quota_${key}" data-delta="1">+</button></span></div>
      <div class="line"><span>Інтервал, хв</span><span class="stepper"><button data-action="step" data-key="quota_delay_${key}" data-delta="-15">−</button><b>${q.delay_minutes}</b><button data-action="step" data-key="quota_delay_${key}" data-delta="15">+</button></span></div></div>`).join("");
    const sys = state.boot?.system || {};
    const services = Object.entries(sys.services || {}).map(([name, v]) =>
      `<div class="row"><span>${esc(name)}<small>${esc(v.detail || "")}</small></span><i class="dot ${v.status === "online" || v.status === "running" ? "ok" : v.status === "error" ? "bad" : "warn"}"></i></div>`).join("");
    const hours = Math.floor((sys.uptime_seconds || 0) / 3600);
    $("#systemList").innerHTML = services + `<div class="row"><span>Сховище<small>${sys.storage_persistent ? "постійний том" : "тимчасове — додай Volume"}</small></span><span>${hours} год аптайму</span></div>`;
  }

  async function saveSettings(patch) {
    const result = await run(null, () => api("/api/settings", { method: "PATCH", body: patch }));
    if (result) {
      state.settings = result;
      renderSettings();
      haptic("success");
    }
  }

  function settingValue(input) {
    const key = input.dataset.setting;
    const checked = input.hasAttribute("data-inverse") ? !input.checked : input.checked;
    if (key === "publish_mode" || key === "photo_edit_mode") return checked ? "auto" : "manual";
    return checked;
  }

  function stepValue(key, delta) {
    const s = state.settings;
    const quota = key.match(/^quota_(delay_)?(\w+)$/);
    if (quota && s.quotas[quota[2]]) return (quota[1] ? s.quotas[quota[2]].delay_minutes : s.quotas[quota[2]].quota) + delta;
    return Number(s[key] || 0) + delta;
  }

  // ---- actions --------------------------------------------------------------------------------------
  const postActions = {
    async publish(post, btn) {
      const target = post.target?.title || "канал";
      const confirmed = await new Promise((resolve) => (tg?.showConfirm ? tg.showConfirm(`Опублікувати в «${target}»?`, resolve) : resolve(confirm(`Опублікувати в «${target}»?`))));
      if (!confirmed) return;
      const result = await run(btn, () => api(`/api/posts/${post.id}/publish`, { method: "POST" }),
        (r) => (r.retry_at ? "Telegram недоступний — повторю автоматично" : `Опубліковано в «${r.target}»`));
      if (result) refreshAfterChange();
    },
    async enqueue(post, btn) {
      const result = await run(btn, () => api(`/api/posts/${post.id}/enqueue`, { method: "POST" }),
        (r) => (r.scheduled_at ? `У черзі на ${fmtTime(r.scheduled_at)}` : "Опубліковано"));
      if (result) refreshAfterChange();
    },
    async unschedule(post, btn) {
      const result = await run(btn, () => api(`/api/posts/${post.id}/unschedule`, { method: "POST" }), "Знято з плану");
      if (result) renderPost(result);
    },
    schedule: (post) => scheduleDialog(post),
    edit: (post) => openEditor(post),
    reject: (post) => rejectDialog(post),
    "choose-target": (post) => targetDialog(post),
    async regenerate(post, btn) {
      const result = await run(btn, () => api(`/api/posts/${post.id}/regenerate`, { method: "POST" }), "Новий варіант готовий");
      if (result) renderPost(result);
    },
    async "source-text"(post) {
      const full = await run(null, () => api(`/api/posts/${post.id}`));
      const text = new DOMParser().parseFromString(full?.original_text || "", "text/html").body.textContent;
      if (full) openSheet(`<h3>Джерело #${post.id}</h3><div class="post-text">${esc(text)}</div>
        ${full.origin_url ? `<p><a href="${esc(full.origin_url)}" target="_blank" rel="noopener">Відкрити першоджерело</a></p>` : ""}
        <div class="btn-grid"><button class="btn wide" data-action="back-to-post" data-id="${post.id}">Назад</button></div>`);
    },
    async "clean-photos"(post, btn) {
      toast("Обробляю фото, це до хвилини…");
      const result = await run(btn, () => api(`/api/posts/${post.id}/photos/clean`, { method: "POST" }),
        (r) => `Оброблено ${r.edited}/${r.total}${r.failures.length ? " (є помилки)" : ""}`);
      if (result) renderPost(result.post);
    },
    async "restore-photos"(post, btn) {
      const result = await run(btn, () => api(`/api/posts/${post.id}/photos/restore`, { method: "POST" }), "Оригінали повернуто");
      if (result) renderPost(result);
    },
  };

  async function handleAction(el, event) {
    const action = el.dataset.action;
    const id = Number(el.dataset.id || el.closest("[data-post]")?.dataset.post);
    const post = state.posts[id];
    if (postActions[action] && post) return postActions[action](post, el);
    switch (action) {
      case "open-post": return openPost(id);
      case "close-sheet": return closeSheet();
      case "back-to-post": return post ? renderPost(post) : closeSheet();
      case "save-text": {
        const html = domToTelegramHtml($("#editor")).trim();
        const result = await run(el, () => api(`/api/posts/${id}/text`, { method: "POST", body: { html } }), "Текст збережено");
        if (result) renderPost(result);
        return;
      }
      case "insert-emoji": return insertEmoji(el.dataset.emojiId, el.dataset.fallback);
      case "schedule-save": {
        const value = $("#scheduleAt").value;
        if (!value) return toast("Обери дату й час", true);
        const result = await run(el, () => api(`/api/posts/${id}/schedule`, { method: "POST", body: { at: value } }), "Заплановано");
        if (result) refreshAfterChange();
        return;
      }
      case "reject-save": {
        const reason = el.dataset.reason;
        const custom = reason === "custom" ? $("#rejectCustom").value.trim() : "";
        if (reason === "custom" && !custom) return toast("Напиши причину", true);
        const result = await run(el, () => api(`/api/posts/${id}/reject`, { method: "POST", body: { reason, custom } }),
          reason === "skip" ? "Пропущено" : "Відхилено — AI врахує це");
        if (result) refreshAfterChange();
        return;
      }
      case "target-save": {
        const result = await run(el, () => api(`/api/posts/${id}/target`, { method: "POST", body: { target_id: Number(el.dataset.target) } }), "Канал змінено");
        if (result) renderPost(result);
        return;
      }
      case "target-add":
        return formDialog({
          title: "Новий канал публікації",
          hint: "Спершу додай бота адміном каналу з правом публікації.",
          fields: [{ name: "channel_ref", label: "Канал", placeholder: "@channel або -100…" }, { name: "title", label: "Назва (необов’язково)" }],
          submit: async (v) => { await api("/api/channels/targets", { method: "POST", body: v }); loadChannels(); },
        });
      case "source-add": {
        const targets = state.channels?.targets || [];
        if (!targets.length) return toast("Спершу додай канал публікації", true);
        return formDialog({
          title: "Нові джерела",
          hint: "Публічні канали через пробіл або кому. Вони підуть в основний канал — змінити можна у списку.",
          fields: [{ name: "usernames", label: "Канали", placeholder: "@channel1 @channel2", multiline: true }],
          submit: async (v) => {
            const names = v.usernames.split(/[\s,]+/).filter(Boolean);
            for (const username of names) await api("/api/channels/sources", { method: "POST", body: { username } });
            loadChannels();
          },
        });
      }
      case "signature": {
        const target = state.channels.targets.find((t) => t.id === id);
        return formDialog({
          title: "Підпис поста",
          hint: "Додається в кінці кожного поста цього каналу. Можна HTML: &lt;b&gt;, &lt;i&gt;, &lt;a href=\"https://…\"&gt;.",
          fields: [{ name: "signature_html", label: "Підпис", value: target?.signature_html, multiline: true }],
          submit: async (v) => { await api(`/api/channels/targets/${id}`, { method: "PATCH", body: v }); loadChannels(); },
        });
      }
      case "target-default":
        await run(el, () => api(`/api/channels/targets/${id}/default`, { method: "POST" }), "Основний канал змінено");
        return loadChannels();
      case "target-delete": {
        const ok = await new Promise((resolve) => (tg?.showConfirm ? tg.showConfirm("Видалити канал?", resolve) : resolve(confirm("Видалити канал?"))));
        if (!ok) return;
        await run(el, () => api(`/api/channels/targets/${id}`, { method: "DELETE" }), "Канал видалено");
        return loadChannels();
      }
      case "source-delete":
        await run(el, () => api(`/api/channels/sources/${id}`, { method: "DELETE" }), "Джерело видалено");
        return loadChannels();
      case "prompt": {
        const key = el.dataset.key;
        return formDialog({
          title: el.querySelector("span").firstChild.textContent.trim(),
          hint: key === "channel_topic" ? "Коротко: про що канал і для кого. Наприклад: «футбол, теніс і бокс для українських фанатів»." : "Порожнє поле — стандартні правила.",
          fields: [{ name: "value", label: "Текст", value: state.settings[key], multiline: true }],
          submit: async (v) => { await saveSettings({ [key]: v.value }); },
        });
      }
      case "api-key":
        return formDialog({
          title: "Власний OpenAI ключ",
          hint: state.settings.openai.custom ? `Зараз: ${esc(state.settings.openai.masked)}. Залиш поле порожнім, щоб видалити.` : "Ключ перевіряється і зберігається зашифрованим.",
          fields: [{ name: "api_key", label: "API key", type: "password", placeholder: "sk-…" }],
          submit: async (v) => {
            state.settings.openai = v.api_key
              ? await api("/api/openai-key", { method: "PUT", body: { api_key: v.api_key } })
              : await api("/api/openai-key", { method: "DELETE" });
            renderSettings();
          },
        });
      case "step":
        return saveSettings({ [el.dataset.key]: stepValue(el.dataset.key, Number(el.dataset.delta)) });
      default:
        return undefined;
    }
  }

  // ---- wiring -------------------------------------------------------------------------------------------
  document.addEventListener("click", (event) => {
    const nav = event.target.closest("[data-nav]");
    if (nav) { closeSheet(); return show(nav.dataset.nav, nav.dataset.tab); }
    const tab = event.target.closest("#queueTabs [data-tab]");
    if (tab) return loadQueue(tab.dataset.tab);
    const format = event.target.closest("[data-format]");
    if (format) {
      event.preventDefault();
      return wrapSelection({ bold: "b", italic: "i", quote: "blockquote" }[format.dataset.format]);
    }
    const action = event.target.closest("[data-action]");
    if (action && action.tagName !== "SELECT") handleAction(action, event);
  });
  document.addEventListener("mousedown", (event) => { if (event.target.closest("[data-format]")) event.preventDefault(); });
  document.addEventListener("change", (event) => {
    const input = event.target.closest("[data-setting]");
    if (input) return saveSettings({ [input.dataset.setting]: settingValue(input) });
    const route = event.target.closest('select[data-action="route"]');
    if (route) run(route, () => api(`/api/channels/sources/${route.dataset.id}/route`, { method: "POST", body: { target_id: Number(route.value) } }), "Маршрут змінено").then(loadChannels);
  });
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible" && state.screen === "home") loadHome(); });
  setInterval(() => { if (document.visibilityState === "visible" && state.screen === "home") loadHome(); }, REFRESH_MS);

  if (tg) {
    tg.ready();
    // Match Telegram's own chrome to the terminal palette.
    tg.setHeaderColor?.("#040806");
    tg.setBackgroundColor?.("#040806");
    tg.setBottomBarColor?.("#040806");
    tg.expand();
    tg.BackButton?.onClick?.(() => ($("#sheet").classList.contains("hidden") ? show("home") : closeSheet()));
  }
  loadHome();
})();
