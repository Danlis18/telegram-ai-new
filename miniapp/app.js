"use strict";

(() => {
  const tg = window.Telegram?.WebApp;
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const REFRESH_MS = 60000;
  const state = { boot: null, tab: "posts", lists: {}, channels: null, scroll: {} };

  // ---- text ---------------------------------------------------------------------------------
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const short = (v, n) => (v && v.length > n ? `${v.slice(0, n - 1)}…` : v || "");
  function plural(n, one, few, many) {
    const tail = n % 10, hundred = n % 100;
    if (tail === 1 && hundred !== 11) return `${n} ${one}`;
    return `${n} ${tail >= 2 && tail <= 4 && !(hundred >= 12 && hundred <= 14) ? few : many}`;
  }
  const posts = (n) => plural(n, "пост", "пости", "постів");
  const upTo = (n) => `до ${n} ${n % 10 === 1 && n % 100 !== 11 ? "поста" : "постів"}`;
  const format = (value, options) => new Intl.DateTimeFormat("uk-UA", { timeZone: state.boot?.timezone, ...options }).format(new Date(value));
  const clock = (value) => format(value, { hour: "2-digit", minute: "2-digit" });
  const dayKey = (value) => new Intl.DateTimeFormat("sv-SE", { timeZone: state.boot?.timezone }).format(new Date(value));
  function dayName(value) {
    const key = dayKey(value);
    if (key === dayKey(Date.now())) return "Сьогодні";
    if (key === dayKey(Date.now() + 86400000)) return "Завтра";
    const name = format(value, { weekday: "long", day: "numeric", month: "long" });
    return name[0].toUpperCase() + name.slice(1);
  }
  const when = (value) => (value ? `${dayName(value).toLowerCase()} о ${clock(value)}` : "");
  /** When a queued post goes out, in as few words as possible: the day is named unless it is today. */
  const slotName = (value) => {
    const day = dayName(value);
    return day === "Сьогодні" ? `о ${clock(value)}` : day === "Завтра" ? `завтра ${clock(value)}` : format(value, { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
  };
  const sourceName = (source) => (source.startsWith("web:") ? source.slice(4) : `@${source}`);

  // ---- icons: one line set, so every action looks the same everywhere ---------------------------
  const ICONS = {
    send: '<path d="M21 3 10 14"/><path d="m21 3-7 18-4-7-7-4z"/>',
    queue: '<circle cx="12" cy="13" r="8"/><path d="M12 9v4l2.5 2M9 2h6"/>',
    calendar: '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4M16 3v4"/>',
    edit: '<path d="M4 20h4L19 9a2.8 2.8 0 0 0-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
    trash: '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
    more: '<circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/>',
    retry: '<path d="M20 12a8 8 0 1 1-2.3-5.7L20 8.6"/><path d="M20 3v5.6h-5.6"/>',
    undo: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/>',
    file: '<path d="M14 3H6v18h12V7z"/><path d="M14 3v4h4M9 13h6M9 17h4"/>',
    wand: '<path d="m4 20 11-11M14 4l1.5 1.5M19 9l1.5 1.5M18 3v3M21 6h-3"/><path d="m13 6 5 5"/>',
    swap: '<path d="M4 8h14l-3-3M20 16H6l3 3"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    check: '<path d="m5 12.5 4.5 4.5L19 7"/>',
    close: '<path d="M6 6l12 12M18 6 6 18"/>',
    back: '<path d="m15 18-6-6 6-6"/>',
    forward: '<path d="m9 18 6-6-6-6"/>',
    play: '<path d="M7 4.5v15l12-7.5z"/>',
    channel: '<path d="M4 10v4h3l6 4V6L7 10z"/><path d="M17 9a4 4 0 0 1 0 6"/>',
    key: '<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M16 7l3 3"/>',
    globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
    star: '<path d="m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9z"/>',
    quote: '<path d="M7 7h4v4c0 3-1.5 5-4 6M14 7h4v4c0 3-1.5 5-4 6"/>',
    dot: '<circle cx="12" cy="12" r="3.5" fill="currentColor"/>',
    ring: '<circle cx="12" cy="12" r="5.5"/>',
    warn: '<path d="M12 4 2.5 20h19z"/><path d="M12 10v4M12 17v.5"/>',
    text: '<path d="M5 6h14M5 12h14M5 18h9"/>',
  };
  const icon = (name, cls = "i") => `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true">${ICONS[name]}</svg>`;
  const labelled = (name, text) => `${icon(name)}<span>${text}</span>`;

  // ---- server and feedback --------------------------------------------------------------------
  async function api(path, method = "GET", body) {
    const headers = { "X-Telegram-Init-Data": tg?.initData || "" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    let response;
    try {
      response = await fetch(`/api/${path}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    } catch {
      throw new Error("Немає зв’язку із сервером. Перевір інтернет");
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Сервер не зміг виконати дію");
    return data;
  }

  function toast(text, { bad = false, undo = null } = {}) {
    const el = $("#toast");
    el.innerHTML = `<span>${esc(text)}</span>${undo ? '<button type="button">Скасувати</button>' : ""}`;
    el.classList.toggle("bad", bad);
    el.hidden = false;
    if (undo) $("button", el).onclick = () => { el.hidden = true; undo(); };
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { el.hidden = true; }, undo ? 6000 : 3000);
    if (native("6.1")) tg.HapticFeedback.notificationOccurred(bad ? "error" : "success");
  }

  /** Run a server action once: the button is blocked meanwhile, errors become a message. */
  async function act(button, task) {
    if (button) button.disabled = true;
    try {
      return await task();
    } catch (error) {
      toast(error.message, { bad: true });
      return null;
    } finally {
      if (button) button.disabled = false;
    }
  }

  const native = (version) => Boolean(tg?.initData && tg.isVersionAtLeast?.(version));
  const ask = (text) => new Promise((resolve) => (native("6.2") ? tg.showConfirm(text, resolve) : resolve(window.confirm(text))));

  // ---- layers: pages, sheets and the viewer, closed one by one with «Назад» ---------------------
  const layers = [];

  function openLayer(kind, html, { onClose, canClose } = {}) {
    const el = document.createElement("section");
    el.className = `layer ${kind}`;
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-modal", "true");
    el.innerHTML = html;
    $("#layers").append(el);
    layers.push({ el, onClose, canClose });
    document.body.classList.add("locked");
    if (native("6.1")) tg.BackButton.show();
    return el;
  }

  async function closeLayer(force = false) {
    const layer = layers[layers.length - 1];
    if (!layer) return;
    if (!force && layer.canClose && !(await layer.canClose())) return;
    layers.pop();
    layer.el.remove();
    if (!layers.length) {
      document.body.classList.remove("locked");
      if (native("6.1")) tg.BackButton.hide();
    }
    layer.onClose?.();
  }

  const page = (title, html, options) => openLayer("page",
    `<div class="head"><button type="button" class="icon" data-action="close" aria-label="Назад">${icon("back")}</button><h2>${esc(title)}</h2></div><div class="scroll">${html}</div>`, options);
  const sheet = (html, options) => openLayer("sheet", `<div class="body">${html}</div>`, options);

  // ---- building blocks ---------------------------------------------------------------------------
  const row = (title, { note = "", value = "", data = "", cls = "", before = "" } = {}) =>
    `<button type="button" class="row ${cls}" ${data}>${before}<span class="grow">${title}${note ? `<small>${note}</small>` : ""}</span>${value ? `<span class="value">${value}</span>` : ""}</button>`;
  const toggle = (title, note, key, on) =>
    `<label class="row"><span class="grow">${title}<small>${note}</small></span><input type="checkbox" class="switch" data-setting="${key}" ${on ? "checked" : ""}></label>`;
  const stepper = (title, key, value, step, unit = "") =>
    `<div class="row"><span class="grow">${title}</span><span class="stepper"><button type="button" data-action="step" data-key="${key}" data-delta="-${step}" aria-label="Менше">−</button><b>${value}${unit}</b><button type="button" data-action="step" data-key="${key}" data-delta="${step}" aria-label="Більше">+</button></span></div>`;
  const segments = (items) =>
    `<div class="seg">${items.map(([label, data, on]) => `<button type="button" ${data} aria-pressed="${on}">${esc(label)}</button>`).join("")}</div>`;
  const empty = (title, text, button = "") => `<div class="empty"><b>${esc(title)}</b>${esc(text)}${button}</div>`;
  const button = (label, data, cls = "") => `<button type="button" class="btn ${cls}" ${data}>${label}</button>`;

  function thumb(post) {
    const media = post.media[0];
    if (media?.type === "photo") return `<img src="${esc(media.url)}" alt="" loading="lazy">`;
    return `<span class="thumb">${icon(media ? "play" : "text")}</span>`;
  }

  const postCard = (post, list) => `<button type="button" class="post" data-action="open-post" data-id="${post.id}" data-list="${list}">${thumb(post)}
    <span class="grow"><b class="title">${esc(post.title)}</b><span class="excerpt">${esc(post.excerpt)}</span><small>${esc(sourceName(post.source))} · AI <span class="num">${post.score}%</span></small></span></button>`;

  // ---- data ---------------------------------------------------------------------------------------
  async function loadBoot() {
    state.boot = await api("bootstrap");
    $("#brandName").textContent = document.title = state.boot.brand;
    renderFrame();
  }

  async function refreshOverview() {
    state.boot.overview = await api("overview");
    renderFrame();
  }

  async function loadList(name) {
    state.lists[name] = (await api(`posts?tab=${name}&limit=80`)).items;
    return state.lists[name];
  }

  function renderFrame() {
    const { overview: o, settings: s, system } = state.boot;
    const set = (id, n, bad = false) => {
      $(id).textContent = n > 99 ? "99+" : n;
      $(id).hidden = !n;
      $(id).classList.toggle("bad", bad);
    };
    set("#badgePosts", o.ready);
    set("#badgePlan", o.failed || o.scheduled, o.failed > 0);
    const collecting = s.web_sources_enabled || (o.sources && o.telegram === "online");
    const [level, text] = !system.healthy ? ["bad", "Є несправність"]
      : s.processing_paused ? ["warn", "Збір на паузі"]
        : collecting ? ["ok", "Збір працює"] : ["warn", "Збір вимкнено"];
    $("#status").innerHTML = `<i class="dot ${level}"></i><span>${text}</span>`;
  }

  // ---- tabs ------------------------------------------------------------------------------------------
  const tabs = { posts: showPosts, plan: showPlan, channels: showChannels, settings: showSettings };

  async function show(tab = state.tab, { keepScroll = false } = {}) {
    const y = keepScroll ? window.scrollY : 0;
    const changed = tab !== state.tab;
    state.tab = tab;
    $$(".tabbar button").forEach((b) => (b.dataset.tab === tab ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current")));
    if (changed) $("#screen").innerHTML = '<div class="skeleton"></div><div class="skeleton"></div>';
    try {
      const html = await tabs[tab]();
      if (state.tab !== tab) return; // another tab was opened meanwhile
      $("#screen").innerHTML = html;
      window.scrollTo(0, y);
    } catch (error) {
      $("#screen").innerHTML = empty("Не вдалося завантажити", error.message, button("Спробувати ще раз", 'data-action="reload"'));
    }
  }

  function setupCard() {
    const { steps, current_step: current } = state.boot.overview;
    if (!current) return "";
    const done = steps.filter((s) => s.done).length;
    const now = steps.find((s) => s.key === current);
    const actions = {
      channel: button(labelled("channel", "Вибрати канал"), 'data-action="add-channel"', "primary"),
      ai: button(labelled("key", "Додати ключ OpenAI"), 'data-action="page" data-page="key"', "primary"),
      sources: button(labelled("globe", "Увімкнути новини з сайтів"), 'data-action="enable-web"', "primary") + button(labelled("plus", "Telegram-канал як джерело"), 'data-action="add-source"'),
      first_post: state.boot.overview.ready ? button(labelled("play", "Переглянути пости"), 'data-action="review"', "primary") : "",
    };
    const hint = current === "first_post" && !state.boot.overview.ready
      ? "Усе налаштовано. Щойно бот знайде новину, вона з’явиться тут. Вночі, з 00:00 до 06:00, збору немає." : now.hint;
    return `<section class="card strong"><h2>Налаштування · ${done} з ${steps.length}</h2>
      <div class="progress"><i style="width:${(done / steps.length) * 100}%"></i></div>
      <ul class="steps">${steps.map((s) => `<li class="${s.done ? "done" : s.key === current ? "now" : ""}"><span class="mark ${s.done || s.key === current ? "" : "off"}">${icon(s.done ? "check" : s.key === current ? "forward" : "ring")}</span>${esc(s.title)}</li>`).join("")}</ul>
      <p class="dim">${esc(hint)}</p><div class="btns">${actions[current]}</div></section>`;
  }

  async function showPosts() {
    await refreshOverview();
    const [items, offers] = await Promise.all([loadList("ready"), loadList("proposed")]);
    const { failed, candidates } = state.boot.overview;
    const alarm = failed ? `<section class="card bad"><b>Не вдалося опублікувати: ${posts(failed)}</b><div class="btns">${button("Подивитися", 'data-tab="plan"')}</div></section>` : "";
    const offer = offers.length
      ? `<h3>Пропозиція чекає на тебе</h3>${offers.map((p) => postCard(p, "proposed")).join("")}`
      : `<div class="card"><p class="dim">Зібрано новин за 8 год: ${candidates}. Коли звільниться місце в розкладі, я запропоную найцікавішу; AI перепише лише ту, яку ти візьмеш.</p>
        <div class="btns">${button(labelled("play", "Запропонувати новину зараз"), 'data-action="offer-now"')}</div></div>`;
    if (!items.length) return setupCard() + alarm + offer;
    const start = state.boot.overview.current_step === "first_post" ? "" : button(labelled("play", `Переглянути по черзі · ${posts(items.length)}`), 'data-action="review"', "primary");
    return `${setupCard()}${alarm}${offer}${start ? `<div style="margin:12px 0">${start}</div>` : ""}${items.map((p) => postCard(p, "ready")).join("")}`;
  }

  async function showPlan() {
    await refreshOverview();
    const [failed, scheduled] = await Promise.all([loadList("failed"), loadList("scheduled")]);
    let html = "";
    if (failed.length) html += `<h3>Не вдалося опублікувати</h3>${failed.map((p) => postCard(p, "failed")).join("")}`;
    let day = "";
    for (const post of scheduled) {
      const name = dayName(post.scheduled_at);
      if (name !== day) { html += `${day ? "</div>" : ""}<h3>${esc(name)}</h3><div class="list">`; day = name; }
      html += row(esc(short(post.title, 80)), { note: esc(post.target?.title || "—"), before: `<span class="time">${clock(post.scheduled_at)}</span>`, data: `data-action="open-post" data-id="${post.id}" data-list="scheduled"` });
    }
    if (day) html += "</div>";
    if (!html) html = empty("План порожній", "Постав пост у чергу або обери час, і він з’явиться тут.");
    return `${html}<div class="list" style="margin-top:16px">${row("Архів", { note: "Опубліковані й відхилені пости", cls: "chevron", data: 'data-action="page" data-page="archive"' })}</div>`;
  }

  // ---- post viewer ---------------------------------------------------------------------------------------
  const viewer = { list: "ready", ids: [], index: 0, post: null, el: null };
  const currentId = () => viewer.ids[viewer.index];

  async function openViewer(id, list) {
    viewer.list = list;
    viewer.ids = (state.lists[list] || []).map((p) => p.id);
    if (!viewer.ids.includes(id)) viewer.ids = [id];
    viewer.index = viewer.ids.indexOf(id);
    viewer.el = openLayer("viewer", `<div class="head"><button type="button" class="icon" data-action="close" aria-label="Закрити">${icon("close")}</button>
      <h2 id="viewerTitle"></h2><button type="button" class="icon" data-action="prev" aria-label="Попередній">${icon("back")}</button><button type="button" class="icon" data-action="next" aria-label="Наступний">${icon("forward")}</button></div>
      <div class="scroll"></div><div class="bar"></div>`, { onClose: () => { viewer.el = null; show(state.tab, { keepScroll: true }); } });
    enableSwipe($(".scroll", viewer.el));
    await showInViewer(viewer.index);
  }

  async function showInViewer(index) {
    viewer.index = index;
    const id = currentId();
    const known = (state.lists[viewer.list] || []).find((p) => p.id === id);
    if (known) renderViewer(known);
    const fresh = await act(null, () => api(`posts/${id}`));
    if (fresh && viewer.el && currentId() === id) renderViewer(fresh);
    else if (!known && !fresh) closeLayer(true);
  }

  function renderViewer(post) {
    if (!viewer.el) return;
    viewer.post = post;
    const many = viewer.ids.length > 1;
    $("#viewerTitle").textContent = many ? `${viewer.index + 1} з ${viewer.ids.length}` : "Пост";
    $$('[data-action="prev"],[data-action="next"]', viewer.el).forEach((b) => { b.hidden = !many; });
    const media = post.media.map((m) => (m.type === "video"
      ? `<video src="${esc(m.url)}" controls preload="metadata"></video>` : `<img src="${esc(m.url)}" alt="">`)).join("");
    const facts = post.status === "proposed"
      ? [`${sourceName(post.source)} → ${post.target ? post.target.title : "канал не вибрано"}`, ...post.reasons]
      : [`${sourceName(post.source)} → ${post.target ? post.target.title : "канал не вибрано"}`, `AI ${post.score}%`];
    if (post.status === "scheduled") facts.push(`вийде ${when(post.scheduled_at)}`);
    if (post.status === "published") facts.push(`опубліковано ${when(post.published_at)}`);
    const scroll = $(".scroll", viewer.el);
    scroll.innerHTML = `${post.status === "failed" && post.last_error ? `<div class="card bad">${esc(post.last_error)}</div>` : ""}
      ${media ? `<div class="media">${media}</div>` : ""}<div class="meta">${facts.map(esc).join(" · ")}</div><div class="text">${post.text_html}</div>`;
    scroll.scrollTop = 0;
    $(".bar", viewer.el).innerHTML = viewerBar(post);
  }

  function viewerBar(post) {
    if (post.status === "proposed") {
      return `<div class="tools" style="grid-template-columns:1fr 1fr"><button type="button" class="danger" data-action="offer-reasons">${icon("trash")}Не те</button><button type="button" data-action="offer-next">${icon("forward")}Інша новина</button></div>
        <div class="decide">${button(labelled("check", "Беру — переписати"), 'data-action="approve"', "primary wide")}</div>`;
    }
    if (!["ready", "scheduled", "failed"].includes(post.status)) return button("Закрити", 'data-action="close"');
    const tool = (action, name, label, cls = "") => `<button type="button" class="${cls}" data-action="${action}">${icon(name)}${label}</button>`;
    const tools = `<div class="tools">${tool("reject", "trash", "Відхилити", "danger")}${tool("edit", "edit", "Текст")}${tool("schedule", "calendar", "Час")}${tool("more", "more", "Ще")}</div>`;
    const label = { ready: labelled("send", "Опублікувати"), scheduled: labelled("send", "Опублікувати зараз"), failed: labelled("retry", "Спробувати ще раз") }[post.status];
    let second = "";
    if (post.status === "ready" && post.next_slot) second = button(`${icon("queue")}<span>У чергу<small>${slotName(post.next_slot)}</small></span>`, 'data-action="enqueue"');
    if (post.status === "scheduled") second = button(labelled("undo", "Зняти з плану"), 'data-action="unschedule"');
    return `${tools}<div class="decide">${second}${button(label, 'data-action="publish"', second ? "primary" : "primary wide")}</div>`;
  }

  /** The current post has been decided: show the next one or close when nothing is left. */
  function advance() {
    viewer.ids.splice(viewer.index, 1);
    const list = state.lists[viewer.list];
    if (list) state.lists[viewer.list] = list.filter((p) => viewer.ids.includes(p.id));
    if (!viewer.ids.length) return closeLayer(true);
    return showInViewer(viewer.index % viewer.ids.length);
  }

  function move(delta) {
    if (viewer.ids.length > 1) showInViewer((viewer.index + delta + viewer.ids.length) % viewer.ids.length);
  }

  function enableSwipe(el) {
    let start = null;
    el.addEventListener("touchstart", (e) => {
      start = e.touches.length === 1 && !e.target.closest(".media") ? { x: e.touches[0].clientX, y: e.touches[0].clientY } : null;
    }, { passive: true });
    el.addEventListener("touchend", (e) => {
      if (!start) return;
      const dx = e.changedTouches[0].clientX - start.x, dy = e.changedTouches[0].clientY - start.y;
      start = null;
      if (Math.abs(dx) > 70 && Math.abs(dx) > Math.abs(dy) * 2) move(dx < 0 ? 1 : -1);
    }, { passive: true });
  }

  const postAction = (path, body, method = "POST") => api(`posts/${viewer.post.id}/${path}`, method, body);

  const viewerActions = {
    prev: () => move(-1),
    next: () => move(1),
    async publish(btn) {
      const { id, target } = viewer.post;
      if (!target) return toast("Спершу додай канал для публікації", { bad: true });
      if (!(await ask(`Опублікувати зараз у «${target.title}»?`))) return;
      const result = await act(btn, () => api(`posts/${id}/publish`, "POST"));
      if (!result) return showInViewer(viewer.index);
      toast(result.retry_at ? "Telegram зараз недоступний, опублікую автоматично" : `Опубліковано в «${result.target || target.title}»`);
      return advance();
    },
    async enqueue(btn) {
      const { id } = viewer.post;
      const result = await act(btn, () => api(`posts/${id}/enqueue`, "POST"));
      if (!result) return showInViewer(viewer.index);
      toast(`У черзі: ${when(result.scheduled_at)}`, { undo: () => undoPlan(id) });
      return advance();
    },
    async unschedule(btn) {
      if (await act(btn, () => postAction("unschedule"))) { toast("Знято з плану, пост знову серед нових"); advance(); }
    },
    schedule() { scheduleSheet(); },
    edit() { openEditor(); },
    "save-text": (btn) => saveText(btn),
    reject() { rejectSheet(); },
    async more() {
      state.channels ??= await act(null, () => api("channels"));
      const post = viewer.post;
      const photo = post.media.some((m) => m.type === "photo") && !post.source.startsWith("web:");
      const rows = [
        row(labelled("retry", "Переписати наново"), { note: "AI підготує інший варіант тексту", data: 'data-action="regenerate"' }),
        row(labelled("file", "Текст джерела"), { data: 'data-action="original"' }),
        photo ? row(labelled("wand", "Прибрати водяний знак"), { note: "AI обробить фото, до хвилини", data: 'data-action="clean"' }) : "",
        post.media.some((m) => m.edited) ? row(labelled("undo", "Повернути оригінал фото"), { data: 'data-action="restore"' }) : "",
        (state.channels?.targets.length || 0) > 1 ? row(labelled("swap", "Інший канал"), { note: esc(post.target?.title || ""), data: 'data-action="choose-target"' }) : "",
      ];
      sheet(`<h2>Ще дії</h2><div class="list">${rows.join("")}</div>${button("Закрити", 'data-action="close"', "plain")}`);
    },
    async regenerate(btn) {
      toast("AI пише новий варіант…");
      const post = await act(btn, () => postAction("regenerate"));
      if (post) { await closeLayer(true); renderViewer(post); toast("Новий варіант готовий"); }
    },
    async original() {
      const post = await act(null, () => api(`posts/${viewer.post.id}`));
      if (!post) return;
      const text = new DOMParser().parseFromString(post.original_text || "", "text/html").body.textContent;
      const link = /^https?:/.test(post.origin_url || "") ? `<p><a href="${esc(post.origin_url)}" target="_blank" rel="noopener">Відкрити першоджерело</a></p>` : "";
      page("Текст джерела", `<div class="text">${esc(text)}</div>${link}`);
    },
    async clean(btn) {
      toast("Обробляю фото, це до хвилини…");
      const result = await act(btn, () => postAction("photos/clean"));
      if (!result) return;
      await closeLayer(true);
      renderViewer(result.post);
      toast(result.failures.length ? `Оброблено ${result.edited} з ${result.total}, для решти лишився оригінал` : "Фото готове", { bad: !result.edited });
    },
    async restore(btn) {
      const post = await act(btn, () => postAction("photos/restore"));
      if (post) { await closeLayer(true); renderViewer(post); toast("Оригінал повернуто"); }
    },
    "choose-target"() {
      const items = state.channels.targets.map((t) => row(esc(t.title), { before: `<span class="mark">${icon(viewer.post.target?.id === t.id ? "dot" : "ring")}</span>`, data: `data-action="set-target" data-id="${t.id}"` }));
      sheet(`<h2>Куди публікувати?</h2><div class="list">${items.join("")}</div>`);
    },
    async "set-target"(btn) {
      const post = await act(btn, () => postAction("target", { target_id: Number(btn.dataset.id) }));
      if (post) { await closeLayer(true); await closeLayer(true); renderViewer(post); toast("Канал змінено"); }
    },
    async approve(btn) {
      toast("Переписую, це до хвилини…");
      const post = await act(btn, () => postAction("approve"));
      if (!post) return;
      viewer.list = "ready";
      renderViewer(post);
      toast("Готово: новина переписана");
    },
    async "offer-next"(btn) {
      const result = await act(btn, () => postAction("decline", { reason: "", custom: "" }));
      if (result) offerResult(result.result);
    },
    "offer-reasons"() {
      const reasons = [["stale", "Неактуальна"], ["weak", "Нецікава"], ["duplicate", "Вже було"], ["topic", "Не та тема"], ["bad_source", "Ненадійне джерело"]];
      sheet(`<h2>Чому не ця?</h2><p class="dim">Я врахую це, коли вибиратиму наступні новини.</p>
        <div class="btns two">${reasons.map(([code, label]) => button(label, `data-action="offer-decline" data-reason="${code}"`)).join("")}</div>
        <label class="field"><span>Або своя причина</span><textarea id="offerReason" style="min-height:70px"></textarea></label>
        <div class="btns">${button("Не брати з цією причиною", 'data-action="offer-decline" data-reason="custom"', "danger")}${button("Скасувати", 'data-action="close"', "plain")}</div>`);
    },
    async "offer-decline"(btn) {
      const { reason } = btn.dataset;
      const custom = reason === "custom" ? $("#offerReason").value.trim() : "";
      if (reason === "custom" && !custom) return toast("Напиши причину", { bad: true });
      const result = await act(btn, () => postAction("decline", { reason: reason === "custom" ? "" : reason, custom }));
      if (!result) return;
      await closeLayer(true);
      offerResult(result.result);
    },
    async "reject-reason"(btn) {
      const { reason } = btn.dataset;
      const custom = reason === "custom" ? $("#rejectText").value.trim() : "";
      if (reason === "custom" && !custom) return toast("Напиши причину", { bad: true });
      if (!(await act(btn, () => postAction("reject", { reason, custom })))) return;
      await closeLayer(true);
      toast(reason === "skip" ? "Пропущено" : "Відхилено, AI це врахує");
      advance();
    },
    async "plan-in"(btn) { planAt(btn, new Date(Date.now() + Number(btn.dataset.minutes) * 60000).toISOString()); },
    async "plan-at"(btn) {
      const value = $("#planAt").value;
      if (!value) return toast("Обери дату й час", { bad: true });
      planAt(btn, value);
    },
  };

  /** After «not this one» the next best news is already offered (or there is none). */
  async function offerResult(result) {
    const texts = { offered: "Запам’ятав. Ось наступна новина", empty: "Запам’ятав. Інших цікавих новин поки немає", published: "Автопілот узяв наступну новину" };
    toast(texts[result] || "Запам’ятав");
    await closeLayer(true);
    await show("posts");
    const next = (state.lists.proposed || [])[0];
    if (next) openViewer(next.id, "proposed");
  }

  async function undoPlan(id) {
    if (!(await act(null, () => api(`posts/${id}/unschedule`, "POST")))) return;
    toast("Скасовано, пост знову серед нових");
    if (viewer.el && viewer.list === "ready") {
      viewer.ids.push(id);
      renderViewer(viewer.post);
    } else show(state.tab, { keepScroll: true });
  }

  async function planAt(btn, at) {
    const { id } = viewer.post;
    const post = await act(btn, () => api(`posts/${id}/schedule`, "POST", { at }));
    if (!post) return;
    await closeLayer(true);
    toast(`Заплановано: ${when(post.scheduled_at)}`, { undo: viewer.list === "ready" ? () => undoPlan(id) : null });
    if (viewer.list === "scheduled") renderViewer(post);
    else advance();
  }

  function scheduleSheet() {
    const local = (ms) => new Date(Date.now() + ms).toLocaleString("sv-SE", { timeZone: state.boot.timezone }).slice(0, 16).replace(" ", "T");
    sheet(`<h2>Коли опублікувати?</h2><div class="btns two">${[[30, "Через 30 хв"], [60, "Через годину"], [180, "Через 3 год"], [360, "Через 6 год"]]
      .map(([m, label]) => button(label, `data-action="plan-in" data-minutes="${m}"`)).join("")}</div>
      <label class="field"><span>Або точний час (${esc(state.boot.timezone)})</span><input type="datetime-local" id="planAt" value="${local(3600000)}" min="${local(60000)}"></label>
      <div class="btns">${button("Запланувати", 'data-action="plan-at"', "primary")}${button("Скасувати", 'data-action="close"', "plain")}</div>`);
  }

  function rejectSheet() {
    const reasons = [["stale", "Неактуальна"], ["weak", "Слабка"], ["duplicate", "Вже було"], ["topic", "Не та тема"], ["bad_source", "Ненадійне джерело"], ["skip", "Без причини"]];
    sheet(`<h2>Чому відхиляємо?</h2><p class="dim">Причина навчає AI, і бот шукає заміну.</p>
      <div class="btns two">${reasons.map(([code, label]) => button(label, `data-action="reject-reason" data-reason="${code}"`)).join("")}</div>
      <label class="field"><span>Або своя причина</span><textarea id="rejectText" style="min-height:70px"></textarea></label>
      <div class="btns">${button("Відхилити з цією причиною", 'data-action="reject-reason" data-reason="custom"', "danger")}${button("Скасувати", 'data-action="close"', "plain")}</div>`);
  }

  // ---- text editor -----------------------------------------------------------------------------------------
  function toTelegramHtml(node) {
    let out = "";
    node.childNodes.forEach((child) => {
      if (child.nodeType === Node.TEXT_NODE) { out += esc(child.textContent); return; }
      if (child.nodeType !== Node.ELEMENT_NODE) return;
      const tag = child.tagName.toLowerCase();
      const inner = toTelegramHtml(child);
      const emoji = child.getAttribute("emoji-id") || "";
      if (tag === "b" || tag === "strong") out += `<b>${inner}</b>`;
      else if (tag === "i" || tag === "em") out += `<i>${inner}</i>`;
      else if (tag === "u" || tag === "s") out += `<${tag}>${inner}</${tag}>`;
      else if (tag === "blockquote") out += `<blockquote>${inner}</blockquote>`;
      else if (tag === "tg-emoji" && /^\d+$/.test(emoji)) out += `<tg-emoji emoji-id="${emoji}">${esc(child.textContent)}</tg-emoji>`;
      else if (tag === "br") out += "\n";
      else if (tag === "div" || tag === "p") out += (out && !out.endsWith("\n") ? "\n" : "") + inner;
      else out += inner;
    });
    return out;
  }

  const editing = { post: null, initial: "" };
  const editorHtml = () => toTelegramHtml($("#editor")).trim();

  function openEditor() {
    const post = viewer.post;
    const palette = (state.boot.premium_palette || []).map((e) =>
      `<button type="button" data-action="emoji" data-emoji-id="${esc(e.id)}" data-fallback="${esc(e.fallback)}">${esc(e.fallback)}</button>`).join("");
    editing.post = post;
    const el = page("Текст поста", `<div class="toolbar"><button type="button" data-format="b" aria-label="Жирний"><b>Ж</b></button><button type="button" data-format="i" aria-label="Курсив"><i>К</i></button><button type="button" data-format="blockquote">${icon("quote")}Цитата</button></div>
      <div class="editor" id="editor" contenteditable="true">${post.text_html}</div>
      ${palette ? `<h3>Premium emoji з твоїх постів</h3><div class="palette">${palette}</div>` : ""}`,
    { canClose: async () => editorHtml() === editing.initial || ask("Закрити без збереження?") });
    const bar = document.createElement("div");
    bar.className = "bar";
    bar.innerHTML = button("Зберегти", 'data-action="save-text"', "primary");
    el.append(bar);
    editing.initial = editorHtml();
  }

  async function saveText(btn) {
    const saved = await act(btn, () => api(`posts/${editing.post.id}/text`, "POST", { html: editorHtml() }));
    if (!saved) return;
    await closeLayer(true);
    if (state.editOnly) return tg.close(); // opened from the chat only to edit this post
    renderViewer(saved);
    toast("Текст збережено");
  }

  function wrapSelection(tag) {
    const selection = window.getSelection();
    const editor = $("#editor");
    if (!selection.rangeCount || selection.isCollapsed) return toast("Виділи частину тексту");
    const range = selection.getRangeAt(0);
    if (!editor.contains(range.commonAncestorContainer)) return;
    const around = (range.commonAncestorContainer.nodeType === Node.ELEMENT_NODE ? range.commonAncestorContainer : range.commonAncestorContainer.parentElement).closest(tag);
    if (around && editor.contains(around)) { // pressed again: remove the formatting
      around.replaceWith(...around.childNodes);
      return;
    }
    const el = document.createElement(tag);
    el.append(range.extractContents());
    range.insertNode(el);
    selection.removeAllRanges();
  }

  function insertEmoji({ emojiId, fallback }) {
    const editor = $("#editor");
    const el = document.createElement("tg-emoji");
    el.setAttribute("emoji-id", emojiId);
    el.textContent = fallback;
    const selection = window.getSelection();
    if (!selection.rangeCount || !editor.contains(selection.anchorNode)) return editor.append(el);
    const range = selection.getRangeAt(0);
    range.deleteContents();
    range.insertNode(el);
    range.setStartAfter(el);
    range.collapse(true);
  }

  // ---- channels ------------------------------------------------------------------------------------------------
  const IMPORTANCE = [[80, "Лише головне"], [70, "Важливе"], [62, "Більше"]];

  async function showChannels() {
    await refreshOverview();
    state.channels = await api("channels");
    const { targets, sources } = state.channels;
    const s = state.boot.settings;
    const where = targets.map((t) => row(esc(t.title), {
      note: `${esc(t.channel_ref)}${t.signature_html ? " · є підпис" : ""}`, value: t.is_default && targets.length > 1 ? "основний" : "", cls: "chevron", data: `data-action="channel" data-id="${t.id}"`,
    })).join("");
    const from = sources.map((src) => row(`@${esc(src.username)}`, {
      note: src.available ? "" : "Канал закритий, видалений або недоступний", before: `<span class="mark ${src.available ? "" : "bad"}">${icon(src.available ? "channel" : "warn")}</span>`, cls: "chevron", data: `data-action="source" data-id="${src.id}"`,
    })).join("");
    const note = state.boot.overview.telegram === "off"
      ? '<p class="dim" style="margin:0 4px 12px">Збір із Telegram почнеться, коли власник додасть сесію Telegram на сервері. Новини з сайтів працюють без неї.</p>' : "";
    const web = s.web_sources_enabled ? `<div class="row"><div class="grow"><small style="margin-bottom:6px">Які новини брати</small>${segments(IMPORTANCE.map(([score, label]) => [label, `data-action="set" data-key="web_min_score" data-value="${score}"`, s.web_min_score === score]))}</div></div>
      ${stepper("Не більше на день", "web_max_per_day", s.web_max_per_day, 1)}` : "";
    return `<h3>Куди публікувати</h3><div class="list">${where}${row("Додати канал", { cls: "add", data: 'data-action="add-channel"', before: `<span class="mark">${icon("plus")}</span>` })}</div>
      <h3>Сайти й матчі</h3><div class="list">${toggle("Новини з сайтів", "Бот читає спортивні медіа й готує пости з картинкою", "web_sources_enabled", s.web_sources_enabled)}${web}
      ${toggle("Матчі дня", `Щодня о ${esc(state.boot.fixtures_time)} розклад головних матчів`, "daily_fixtures_enabled", s.daily_fixtures_enabled)}</div>
      <h3>Telegram-джерела</h3>${note}<div class="list">${from}${row("Додати джерело", { cls: "add", data: 'data-action="add-source"', before: `<span class="mark">${icon("plus")}</span>` })}</div>`;
  }

  const findTarget = (id) => state.channels.targets.find((t) => t.id === Number(id));
  const findSource = (id) => state.channels.sources.find((s) => s.id === Number(id));

  function channelPage(id) {
    const t = findTarget(id);
    page(t.title, `<div class="card"><p>${t.url ? `<a href="${esc(t.url)}" target="_blank" rel="noopener">${esc(t.channel_ref)}</a>` : esc(t.channel_ref)}</p><p class="dim">Джерел: ${t.source_count}</p></div>
      <h3>Підпис під постами</h3><label class="field" style="margin:0"><textarea id="signature" placeholder="Без підпису">${esc(t.signature_html)}</textarea></label>
      <p class="dim" style="margin-top:6px">${t.signature_html.includes("<tg-emoji")
        ? "У підписі є преміум-емодзі: тут вони показані кодом. Змінювати такий підпис зручніше в чаті з ботом."
        : "Можна &lt;b&gt;, &lt;i&gt; і посилання &lt;a href=\"https://…\"&gt;. Преміум-емодзі додаються в чаті з ботом."}</p>
      <div class="btns">${button("Зберегти підпис", `data-action="save-signature" data-id="${t.id}"`, "primary")}
      ${t.is_default ? "" : button(labelled("star", "Зробити основним"), `data-action="default-channel" data-id="${t.id}"`)}
      ${button(labelled("trash", "Прибрати канал"), `data-action="remove-channel" data-id="${t.id}"`, "danger")}</div>`);
  }

  function sourceSheet(id) {
    const src = findSource(id);
    const targets = state.channels.targets;
    const choice = targets.length > 1 ? `<p class="dim">Куди публікувати новини з цього каналу?</p><div class="list">${targets.map((t) =>
      row(esc(t.title), { before: `<span class="mark">${icon(src.target_id === t.id ? "dot" : "ring")}</span>`, data: `data-action="route-source" data-id="${src.id}" data-target="${t.id}"` })).join("")}</div>` : "";
    sheet(`<h2>@${esc(src.username)}</h2>${choice}<div class="btns">${button(labelled("trash", "Прибрати джерело"), `data-action="remove-source" data-id="${src.id}"`, "danger")}${button("Закрити", 'data-action="close"', "plain")}</div>`);
  }

  function addChannelSheet() {
    const bot = state.boot.bot_username;
    const native = bot ? `<p class="dim">Telegram покаже твої канали й сам запропонує зробити бота адміністратором.</p><div class="btns">${button(labelled("channel", "Вибрати канал у Telegram"), 'data-action="pick-channel"', "primary")}</div>` : "";
    sheet(`<h2>Куди публікувати?</h2>${native}<label class="field"><span>${native ? "Або встав назву каналу, де бот уже адміністратор" : "Назва каналу, де бот адміністратор"}</span><input type="text" id="channelRef" placeholder="@channel" autocapitalize="off" autocomplete="off"></label>
      <div class="btns">${button("Додати", 'data-action="save-channel"')}${button("Скасувати", 'data-action="close"', "plain")}</div>`);
  }

  function addSourceSheet() {
    sheet(`<h2>Нові джерела</h2><label class="field"><span>Публічні канали, можна кілька</span><textarea id="sourceNames" placeholder="@channel1 @channel2 t.me/channel3" autocapitalize="off"></textarea></label>
      <div class="btns">${button("Додати", 'data-action="save-sources"', "primary")}${button("Скасувати", 'data-action="close"', "plain")}</div>`);
  }

  // ---- settings ------------------------------------------------------------------------------------------------
  const daily = (s) => Object.values(s.quotas).reduce((sum, q) => sum + q.quota, 0);
  const goto = (title, value, name) => row(title, { value: esc(value), cls: "chevron", data: `data-action="page" data-page="${name}"` });

  async function showSettings() {
    const s = state.boot.settings;
    const key = s.openai.custom ? "власний" : s.openai.shared_available ? "спільний" : "немає";
    return `<div class="list">${toggle("Збір новин", "Вимкни, щоб поставити на паузу", "processing_paused", !s.processing_paused)}</div>
      <div class="list">${goto("Публікація", s.selection_mode === "autopilot" ? "автопілот" : "навчання", "mode")}${goto("Кількість постів", `${upTo(daily(s))} на день`, "quota")}</div>
      <div class="list">${goto("Тексти й тематика", "", "ai")}${goto("Фото", s.photo_edit_mode === "auto" ? "автоматично" : "вручну", "photos")}${goto("Ключ OpenAI", key, "key")}</div>
      <div class="list">${goto("Статистика", "", "stats")}${goto("Архів", "", "archive")}${goto("Стан системи", "", "system")}</div>`;
  }

  const prompt = (title, key, hint) => row(title, { note: esc(short(state.boot.settings[key], 120)) || "стандартно", cls: "chevron", data: `data-action="prompt" data-key="${key}" data-title="${esc(title)}" data-hint="${esc(hint)}"` });

  const pages = {
    mode: ["Публікація", () => {
      const s = state.boot.settings;
      const a = s.accuracy;
      const learned = a.total ? `Вгадую твій вибір: ${a.approved} з ${a.total} останніх перших пропозицій. Рішень усього: ${a.decisions}.` : "Рішень ще немає: бери або відхиляй пропозиції, і я вчитимусь.";
      const autopilot = s.selection_mode === "autopilot";
      const after = autopilot ? "" : `<h3>Схвалений і переписаний пост</h3>${segments([["Чекає на мене", 'data-action="set" data-key="publish_mode" data-value="manual"', s.publish_mode !== "auto"], ["Сам у чергу", 'data-action="set" data-key="publish_mode" data-value="auto"', s.publish_mode === "auto"]])}`;
      return `${segments([["Навчання", 'data-action="set" data-key="selection_mode" data-value="approve"', !autopilot], ["Автопілот", 'data-action="set" data-key="selection_mode" data-value="autopilot"', autopilot]])}
        <p class="dim" style="margin:12px 4px 4px">${autopilot ? "Я сам вибираю найцікавішу новину, переписую й ставлю в чергу." : "Коли звільняється місце в розкладі, я пропоную найцікавішу новину без AI. Переписую лише ту, яку ти береш."}</p>
        <p class="dim" style="margin:0 4px 16px">${esc(learned)}</p>${after}
        <div class="list">${toggle("Брати новини без фото", "Інакше такі новини з Telegram пропускаються", "require_media", !s.require_media)}</div>`;
    }],
    quota: ["Кількість постів", () => {
      const s = state.boot.settings;
      const periods = Object.entries(s.quotas).map(([key, q]) => `<h3>${esc(q.label)}</h3><div class="list">${stepper("Постів", `quota_${key}`, q.quota, 1)}${stepper("Пауза між постами", `quota_delay_${key}`, q.delay_minutes, 15, " хв")}</div>
        <p class="dim" style="margin:0 4px">Сьогодні: ${q.count} з ${q.quota}</p>`).join("");
      return `${segments(Object.entries(state.boot.presets).map(([key, p]) => [p.label, `data-action="preset" data-key="${key}"`, s.preset === key]))}
        <p class="dim" style="margin:12px 4px 0">Вночі, з 00:00 до 06:00, бот відпочиває.</p>${periods}`;
    }],
    ai: ["Тексти й тематика", () => `<div class="list">
      ${prompt("Про що канал", "channel_topic", "Одним реченням: про що канал і для кого. Наприклад: футбол, теніс і бокс для українських уболівальників.")}
      ${prompt("Як писати", "text_prompt_custom", "Опиши стиль: довжину, тон, чого уникати. AI дотримуватиметься цього в кожному пості.")}
      ${prompt("Emoji", "emoji_prompt_custom", "Які emoji ставити і скільки. Наприклад: один на початку, прапор країни.")}</div>`],
    photos: ["Фото", () => `<div class="list">${toggle("Обробляти автоматично", "AI прибирає чужі написи й водяні знаки", "photo_edit_mode", state.boot.settings.photo_edit_mode === "auto")}
      ${prompt("Правила", "image_prompt_custom", "Як обробляти фото: що прибирати, а що залишати.")}</div><p class="dim" style="margin:0 4px">Логотип і рамки додаються в чаті з ботом: Налаштування → Фото.</p>`],
    key: ["Ключ OpenAI", () => {
      const { openai } = state.boot.settings;
      const now = openai.custom ? `Використовується твій ключ ${openai.masked}` : openai.shared_available ? "Використовується спільний ключ власника бота" : "Ключа немає, тому AI не працює";
      return `<div class="card"><p>${esc(now)}.</p><p class="dim">Свій ключ перевіряється і зберігається зашифрованим.</p></div>
        <label class="field"><span>Новий ключ</span><input type="password" id="apiKey" placeholder="sk-…" autocomplete="off"></label>
        <div class="btns">${button("Перевірити й зберегти", 'data-action="save-key"', "primary")}${openai.custom ? button(labelled("trash", "Видалити ключ"), 'data-action="remove-key"', "danger") : ""}</div>`;
    }],
    stats: ["Статистика", async () => {
      const [{ days, sources }, boot] = await Promise.all([api("analytics"), api("bootstrap")]);
      const max = Math.max(1, ...days.map((d) => d.total));
      const bars = days.map((d) => `<div><i style="height:${(d.total / max) * 100}%"><b style="height:${d.total ? (d.published / d.total) * 100 : 0}%"></b></i>${d.day.slice(8)}</div>`).join("");
      const line = (label, value) => `<div class="row"><span class="grow">${label}</span><span class="num">${value}</span></div>`;
      const st = boot.stats;
      return `<div class="card"><div class="chart">${bars}</div><div class="legend"><span><i class="all"></i>отримано</span><span><i></i>опубліковано</span></div></div>
        <div class="list">${line("Отримано сьогодні", st.today || 0)}${line("Опубліковано", st.published || 0)}${line("Відхилено", st.rejected || 0)}${line("Повтори", st.duplicate || 0)}${line("Реклама", st.advertising || 0)}${line("Середня оцінка AI", `${st.avg_score || 0}%`)}</div>
        ${sources.length ? `<h3>Джерела за 7 днів</h3><div class="list">${sources.map((s) => line(esc(sourceName(s.source)), `${s.accepted} з ${s.count}`)).join("")}</div>` : ""}`;
    }],
    archive: ["Архів", async () => {
      const items = await loadList("archive");
      const names = { published: "Опубліковано", skipped: "Пропущено", rejected: "Відхилено", ai_error: "Помилка AI", raw: "Закороткий текст", advertising: "Реклама", duplicate: "Повтор" };
      return items.length ? `<div class="list">${items.map((p) => row(esc(short(p.title, 90)) || "—", { note: `${names[p.status] || p.status} · ${esc(sourceName(p.source))}`, data: `data-action="open-post" data-id="${p.id}" data-list="archive"` })).join("")}</div>`
        : empty("Архів порожній", "Тут з’являться опубліковані й відхилені пости.");
    }],
    system: ["Стан системи", async () => {
      await loadBoot();
      const { system, overview: o } = state.boot;
      const names = { bot: "Бот", api: "Сервер застосунку", reader: "Збір із Telegram", premium_publisher: "Premium-акаунт", scheduler: "Черга публікацій", web_discovery: "Новини з сайтів", daily_fixtures: "Матчі дня", collection_report: "Звіт збору", collection: "Збір за 15 хв", storage: "Сховище", backup: "Резервні копії", chat_cleanup: "Прибирання чату", runtime: "Система" };
      const words = { online: "працює", running: "працює", warning: "не налаштовано", error: "помилка", stopped: "зупинено" };
      const services = Object.entries(system.services).map(([name, v]) => {
        const level = v.status === "online" || v.status === "running" ? "ok" : v.status === "error" ? "bad" : "warn";
        return `<div class="row"><i class="dot ${level}"></i><span class="grow">${esc(names[name] || name)}</span><span class="value">${name === "storage" && v.status === "warning" ? "тимчасове" : words[v.status] || esc(v.status)}</span></div>`;
      }).join("");
      const telegram = { online: "працює", offline: "немає зв’язку з Telegram", off: "чекає на сесію Telegram" }[o.telegram];
      return `<div class="list">${services}</div><p class="dim" style="margin:0 4px">Збір із Telegram: ${telegram}. Без перезапуску: ${Math.floor(system.uptime_seconds / 3600)} год. ${system.storage_persistent ? "Дані зберігаються на постійному томі." : "Увага: дані зберігаються тимчасово."}</p>`;
    }],
  };

  async function openPage(name) {
    const el = page(pages[name][0], '<div class="skeleton"></div>', { onClose: () => (viewer.el ? null : show(state.tab, { keepScroll: true })) });
    el.dataset.page = name;
    await renderPage(el);
  }

  async function renderPage(el) {
    const scroll = $(".scroll", el);
    const y = scroll.scrollTop;
    try {
      scroll.innerHTML = await pages[el.dataset.page][1]();
      scroll.scrollTop = y;
    } catch (error) {
      scroll.innerHTML = empty("Не вдалося завантажити", error.message);
    }
  }

  /** Save settings and redraw whatever shows them. */
  async function save(patch, message = "Збережено") {
    const result = await act(null, () => api("settings", "PATCH", patch));
    if (result) {
      state.boot.settings = result;
      if (message) toast(message);
    }
    renderFrame();
    const top = layers[layers.length - 1];
    if (top?.el.dataset.page) await renderPage(top.el);
    else await show(state.tab, { keepScroll: true });
    return result;
  }

  const inverse = new Set(["processing_paused", "require_media"]); // the switch says the opposite of the stored value
  function changeSetting(input) {
    const key = input.dataset.setting;
    if (key === "photo_edit_mode") return save({ [key]: input.checked ? "auto" : "manual" });
    return save({ [key]: inverse.has(key) ? !input.checked : input.checked });
  }

  function stepped(key, delta) {
    const s = state.boot.settings;
    const quota = key.match(/^quota_(delay_)?(\w+)$/);
    const value = quota ? (quota[1] ? s.quotas[quota[2]].delay_minutes : s.quotas[quota[2]].quota) : s[key];
    return Math.max(0, Number(value || 0) + delta);
  }

  // ---- everything else a button can do ------------------------------------------------------------------------------
  const actions = {
    close: () => closeLayer(),
    reload: () => start(),
    review: () => openViewer(state.lists.ready[0].id, "ready"),
    "open-post": (el) => openViewer(Number(el.dataset.id), el.dataset.list),
    page: (el) => openPage(el.dataset.page),
    emoji: (el) => insertEmoji(el.dataset),
    set: (el) => save({ [el.dataset.key]: el.dataset.value }),
    step: (el) => save({ [el.dataset.key]: stepped(el.dataset.key, Number(el.dataset.delta)) }, ""),
    preset(el) {
      const preset = state.boot.presets[el.dataset.key];
      return save(Object.fromEntries(Object.entries(preset.quotas).flatMap(([key, n]) => [[`quota_${key}`, n], [`quota_delay_${key}`, preset.delay]])));
    },
    "enable-web": () => save({ web_sources_enabled: true }, "Новини з сайтів увімкнено"),
    async "offer-now"(el) {
      const result = await act(el, () => api("curation/offer", "POST"));
      if (!result) return;
      const texts = { offered: "Ось найцікавіша новина", waiting: "Пропозиція вже чекає на тебе", published: "Автопілот узяв найкращу новину", empty: "Поки нічого не зібрано", no_channel: "Спершу додай канал" };
      toast(texts[result.result] || "Зараз нічого запропонувати", { bad: ["empty", "no_channel"].includes(result.result) });
      await show("posts");
      const next = (state.lists.proposed || [])[0];
      if (next) openViewer(next.id, "proposed");
    },
    prompt(el) {
      const { key, title, hint } = el.dataset;
      const value = state.boot.settings[key] || "";
      sheet(`<h2>${esc(title)}</h2><p class="dim">${esc(hint)}</p><textarea id="promptText" style="min-height:160px">${esc(value)}</textarea>
        <div class="btns">${button("Зберегти", `data-action="save-prompt" data-key="${esc(key)}"`, "primary")}${value ? button("Повернути стандартне", `data-action="save-prompt" data-key="${esc(key)}" data-clear="1"`) : ""}${button("Скасувати", 'data-action="close"', "plain")}</div>`,
      { canClose: async () => $("#promptText").value === value || ask("Закрити без збереження?") });
    },
    async "save-prompt"(el) {
      const value = el.dataset.clear ? "" : $("#promptText").value.trim();
      await closeLayer(true);
      await save({ [el.dataset.key]: value });
    },
    async "save-key"(el) {
      const value = $("#apiKey").value.trim();
      if (value.length < 20) return toast("Встав ключ, він починається з sk-", { bad: true });
      const result = await act(el, () => api("openai-key", "PUT", { api_key: value }));
      if (!result) return;
      state.boot.settings.openai = result;
      await closeLayer(true);
      toast("Ключ перевірено і збережено");
    },
    async "remove-key"(el) {
      if (!(await ask("Видалити ключ? Якщо спільного ключа немає, AI перестане працювати."))) return;
      const result = await act(el, () => api("openai-key", "DELETE"));
      if (!result) return;
      state.boot.settings.openai = result;
      await closeLayer(true);
      toast("Ключ видалено");
    },
    "add-channel": addChannelSheet,
    "pick-channel"() {
      const url = `https://t.me/${state.boot.bot_username}?start=channel`;
      if (native("6.1")) { tg.openTelegramLink(url); tg.close(); } else window.open(url, "_blank", "noopener");
    },
    async "save-channel"(el) {
      const ref = $("#channelRef").value.trim();
      if (ref.length < 2) return toast("Встав назву каналу, наприклад @channel", { bad: true });
      if (!(await act(el, () => api("channels/targets", "POST", { channel_ref: ref })))) return;
      await closeLayer(true);
      toast("Канал додано");
      show(state.tab, { keepScroll: true });
    },
    channel: (el) => channelPage(el.dataset.id),
    async "save-signature"(el) {
      if (!(await act(el, () => api(`channels/targets/${el.dataset.id}`, "PATCH", { signature_html: $("#signature").value.trim() })))) return;
      await closeLayer(true);
      toast("Підпис збережено");
      show("channels", { keepScroll: true });
    },
    async "default-channel"(el) {
      if (!(await act(el, () => api(`channels/targets/${el.dataset.id}/default`, "POST")))) return;
      await closeLayer(true);
      toast("Тепер це основний канал");
      show("channels", { keepScroll: true });
    },
    async "remove-channel"(el) {
      if (!(await ask("Прибрати канал із бота? Сам канал не зміниться."))) return;
      if (!(await act(el, () => api(`channels/targets/${el.dataset.id}`, "DELETE")))) return;
      await closeLayer(true);
      toast("Канал прибрано");
      show("channels", { keepScroll: true });
    },
    "add-source": addSourceSheet,
    async "save-sources"(el) {
      const names = $("#sourceNames").value.split(/[\s,]+/).filter(Boolean);
      if (!names.length) return toast("Встав хоча б один канал", { bad: true });
      const failed = [];
      el.disabled = true;
      for (const username of names) {
        try { await api("channels/sources", "POST", { username }); } catch (error) { failed.push([username, error.message]); }
      }
      el.disabled = false;
      if (failed.length === names.length) return toast(failed[0][1], { bad: true });
      await closeLayer(true);
      toast(failed.length ? `Не додано: ${failed.map(([name]) => name).join(", ")}` : `Додано: ${names.length}`, { bad: failed.length > 0 });
      show(state.tab, { keepScroll: true });
    },
    source: (el) => sourceSheet(el.dataset.id),
    async "route-source"(el) {
      if (!(await act(el, () => api(`channels/sources/${el.dataset.id}/route`, "POST", { target_id: Number(el.dataset.target) })))) return;
      await closeLayer(true);
      toast("Збережено");
      show("channels", { keepScroll: true });
    },
    async "remove-source"(el) {
      if (!(await ask("Прибрати джерело? Бот перестане його читати."))) return;
      if (!(await act(el, () => api(`channels/sources/${el.dataset.id}`, "DELETE")))) return;
      await closeLayer(true);
      toast("Джерело прибрано");
      show("channels", { keepScroll: true });
    },
  };

  // ---- wiring ------------------------------------------------------------------------------------------------------------
  document.addEventListener("click", (event) => {
    const tab = event.target.closest("[data-tab]");
    if (tab) return show(tab.dataset.tab);
    const mark = event.target.closest("[data-format]");
    if (mark) { event.preventDefault(); return wrapSelection(mark.dataset.format); }
    const el = event.target.closest("[data-action]");
    if (!el) return event.target.classList.contains("sheet") ? closeLayer() : undefined;
    const handler = actions[el.dataset.action] || viewerActions[el.dataset.action];
    return handler?.(el);
  });
  document.addEventListener("mousedown", (event) => { if (event.target.closest("[data-format],[data-action=emoji]")) event.preventDefault(); });
  document.addEventListener("change", (event) => { if (event.target.matches("[data-setting]")) changeSetting(event.target); });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeLayer();
    if (!viewer.el || layers[layers.length - 1]?.el !== viewer.el) return;
    if (event.key === "ArrowRight") move(1);
    if (event.key === "ArrowLeft") move(-1);
  });
  const idle = () => document.visibilityState === "visible" && state.boot && !layers.length && state.tab !== "settings";
  document.addEventListener("visibilitychange", () => { if (idle()) show(state.tab, { keepScroll: true }); });
  setInterval(() => { if (idle()) show(state.tab, { keepScroll: true }); }, REFRESH_MS);

  async function start() {
    if (!tg?.initData) {
      $(".tabbar").hidden = $("#status").hidden = true;
      $("#screen").innerHTML = empty("Відкрий застосунок у Telegram", "Натисни «Застосунок» біля поля вводу в чаті з ботом.");
      return;
    }
    try {
      await loadBoot();
    } catch (error) {
      $("#screen").innerHTML = empty("Не вдалося відкрити", error.message, button("Спробувати ще раз", 'data-action="reload"'));
      return;
    }
    await show("posts");
    const params = new URLSearchParams(location.search);
    const id = Number(params.get("post"));
    if (id && !state.opened) {
      state.opened = true; // a deep link works once, not after every reload of the data
      await openViewer(id, "ready");
      if (params.get("edit") && viewer.post) { state.editOnly = true; openEditor(); }
    }
  }

  if (tg) {
    tg.ready();
    tg.expand();
    if (native("6.1")) {
      tg.setHeaderColor(native("6.9") ? "#050a07" : "bg_color");
      tg.setBackgroundColor("#050a07");
      tg.BackButton.onClick(() => closeLayer());
    }
    if (native("7.10")) tg.setBottomBarColor("#0b1610");
  }
  start();
})();
