import PhotoSwipe from "/static/vendor/photoswipe.esm.min.js";

const $ = (s) => document.querySelector(s);
const state = { dishes: [], categories: [], q: "", cat: "", fav: false, sort: "gen_desc" };
const PREF = "caipu.prefs";

// ---------- 小工具 ----------
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k != null && k !== false) el.append(k instanceof Node ? k : String(k));
  return el;
}
const fileUrl = (rel) => "/files/" + rel.split("/").map(encodeURIComponent).join("/");
const day = (iso) => (iso ? new Date(iso).toLocaleDateString("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit" }) : "—");
const stamp = (iso) => (iso ? new Date(iso).toLocaleString("zh-CN", { hour12: false }) : "—");
const latest = (d) => d.versions[d.versions.length - 1];
const genTime = (v) => v.generated_at || v.synced_at;
const size = (b) => (b >= 1048576 ? (b / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(b / 1024)) + " KB");

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (t.hidden = true), 2600);
}

async function api(method, path, body) {
  const opt = { method, headers: { "X-Caipu": "1" } };
  if (body instanceof FormData) opt.body = body;
  else if (body !== undefined) { opt.body = JSON.stringify(body); opt.headers["Content-Type"] = "application/json"; }
  const r = await fetch(path, opt);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || "HTTP " + r.status);
  return data;
}

function savePrefs() {
  try { localStorage.setItem(PREF, JSON.stringify({ sort: state.sort, fav: state.fav })); } catch {}
}
function loadPrefs() {
  try { Object.assign(state, JSON.parse(localStorage.getItem(PREF) || "{}")); } catch {}
}

// ---------- 数据 ----------
async function load() {
  const data = await api("GET", "/api/dishes");
  state.dishes = data.dishes;
  state.categories = data.categories;
  for (const d of state.dishes) {
    const parts = [d.name, d.category];
    for (const v of d.versions) {
      parts.push(v.version_note, v.notes, v.fulltext);
      for (const i of v.ingredients) parts.push(i.name);
    }
    d._hay = parts.filter(Boolean).join(" ").toLowerCase();
    d._gen = genTime(latest(d));
    d._sync = d.versions.reduce((m, v) => (v.synced_at > m ? v.synced_at : m), "");
  }
  render();
}

function filtered() {
  const tokens = state.q.toLowerCase().split(/\s+/).filter(Boolean);
  let list = state.dishes.filter((d) =>
    (!state.cat || d.category === state.cat) && (!state.fav || d.favorite) && tokens.every((t) => d._hay.includes(t)));
  const by = {
    gen_desc: (a, b) => b._gen.localeCompare(a._gen),
    gen_asc: (a, b) => a._gen.localeCompare(b._gen),
    sync_desc: (a, b) => b._sync.localeCompare(a._sync),
    name: (a, b) => a.name.localeCompare(b.name, "zh-CN"),
  }[state.sort];
  return list.sort(by);
}

// ---------- 渲染 ----------
function renderChips() {
  const counts = {};
  for (const d of state.dishes) counts[d.category] = (counts[d.category] || 0) + 1;
  const chip = (label, value, n) =>
    h("button", { class: "chip", "aria-pressed": String(state.cat === value),
      onclick: () => { state.cat = state.cat === value && value ? "" : value; render(); } },
      label, n != null ? h("small", {}, n) : null);
  $("#cats").replaceChildren(chip("全部", "", state.dishes.length),
    ...Object.keys(counts).sort((a, b) => a.localeCompare(b, "zh-CN")).map((c) => chip(c, c, counts[c])));
}

function card(d) {
  const v = latest(d);
  const src = fileUrl(v.thumb || v.file);
  return h("article", { class: "card" },
    h("button", { class: "cover", title: "全屏查看", onclick: () => openViewer(d, d.versions.length - 1) },
      h("img", { src, width: v.width, height: v.height, loading: "lazy", alt: d.name, style: `aspect-ratio:${v.width}/${v.height}` }),
      d.versions.length > 1 ? h("span", { class: "badge" }, `${d.versions.length} 个版本`) : null),
    h("button", { class: "star" + (d.favorite ? " on" : ""), title: d.favorite ? "取消收藏" : "收藏",
      onclick: (e) => { e.stopPropagation(); toggleFav(d); } }, d.favorite ? "★" : "☆"),
    h("div", { class: "meta", onclick: () => openDetail(d.id) },
      h("div", { class: "name" }, d.name),
      h("div", { class: "sub" }, `${d.category} · ${day(d._gen)}`)));
}

function render() {
  renderChips();
  $("#favBtn").setAttribute("aria-pressed", String(state.fav));
  $("#favBtn").textContent = state.fav ? "★" : "☆";
  $("#sort").value = state.sort;
  const list = filtered();
  $("#grid").replaceChildren(...list.map(card));
  const nVer = state.dishes.reduce((n, d) => n + d.versions.length, 0);
  $("#summary").textContent = state.dishes.length
    ? `共 ${state.dishes.length} 道菜、${nVer} 个版本` + (list.length !== state.dishes.length ? `,当前显示 ${list.length} 道` : "")
    : "";
  const empty = $("#empty");
  empty.hidden = list.length > 0;
  empty.textContent = state.dishes.length ? "没有符合条件的菜谱" : "还没有菜谱。ChatGPT 推送过来后会自动出现在这里。";
}

// ---------- 全屏查看(PhotoSwipe,读原图) ----------
let wakeLock = null;
async function keepAwake(on) {
  try {
    if (on && !wakeLock && "wakeLock" in navigator) wakeLock = await navigator.wakeLock.request("screen");
    if (!on && wakeLock) { await wakeLock.release(); wakeLock = null; }
  } catch { wakeLock = null; }
}

function openViewer(d, index) {
  const n = d.versions.length;
  const dlg = $("#detail");
  const reopen = dlg.open;
  if (reopen) dlg.close(); // <dialog> 在顶层,不关会盖住查看器
  const pswp = new PhotoSwipe({
    dataSource: d.versions.map((v) => ({
      src: fileUrl(v.file), msrc: v.thumb ? fileUrl(v.thumb) : undefined, width: v.width, height: v.height,
      alt: d.name,
      caption: `${d.name}` + (n > 1 ? ` · v${v.no}/${n}` : "") + ` · ${day(genTime(v))}` + (v.version_note ? ` · ${v.version_note}` : ""),
    })),
    index,
    bgOpacity: 0.96,
    secondaryZoomLevel: 2,
    maxZoomLevel: 5,
    wheelToZoom: true,
    showHideAnimationType: "fade",
    closeTitle: "关闭", zoomTitle: "缩放", arrowPrevTitle: "上一版", arrowNextTitle: "下一版",
  });
  pswp.on("uiRegister", () => {
    pswp.ui.registerElement({
      name: "caption", order: 9, isButton: false, appendTo: "root",
      onInit: (el) => {
        el.className = "pswp__caption";
        pswp.on("change", () => (el.textContent = pswp.currSlide.data.caption));
      },
    });
  });
  pswp.on("close", () => { keepAwake(false); if (reopen) openDetail(d.id); });
  pswp.init();
  keepAwake(true);
}

// ---------- 详情与编辑 ----------
async function toggleFav(d) {
  try {
    await api("PATCH", `/api/dishes/${d.id}`, { favorite: !d.favorite });
    d.favorite = d.favorite ? 0 : 1;
    render();
    if ($("#detail").open) openDetail(d.id);
  } catch (e) { toast("操作失败:" + e.message); }
}

function ingTable(list) {
  if (!list.length) return h("div", { class: "sub" }, "(未记录食材)");
  return h("table", { class: "ing" }, h("tbody", {}, list.map((i) => h("tr", {}, h("td", {}, i.name), h("td", {}, i.amount)))));
}

function openDetail(id) {
  const d = state.dishes.find((x) => x.id === id);
  const dlg = $("#detail");
  if (!d) { if (dlg.open) dlg.close(); return; }
  history.replaceState(null, "", `#dish-${id}`);
  const versions = [...d.versions].reverse(); // 最新在上
  dlg.replaceChildren(
    h("div", { class: "sheet-head" },
      h("h2", {}, d.name),
      h("button", { class: "icon" + (d.favorite ? " toggle" : ""), "aria-pressed": String(!!d.favorite),
        title: "收藏", onclick: () => toggleFav(d) }, d.favorite ? "★" : "☆"),
      h("button", { class: "icon", title: "编辑菜名/分类", onclick: () => editDish(d) }, "✎"),
      h("button", { class: "icon", title: "关闭", onclick: () => dlg.close() }, "✕")),
    h("div", { class: "sheet-body" },
      h("div", { class: "kv" },
        h("span", {}, `分类:${d.category}`),
        h("span", {}, `${d.versions.length} 个版本`),
        h("span", {}, `最近生成:${day(d._gen)}`)),
      h("div", { class: "versions" }, versions.map((v) => verBlock(d, v)))));
  if (!dlg.open) dlg.showModal();
}

function verBlock(d, v) {
  const n = d.versions.length;
  return h("section", { class: "ver" },
    h("img", { src: fileUrl(v.thumb || v.file), width: v.width, height: v.height, loading: "lazy", alt: `${d.name} v${v.no}`,
      onclick: () => openViewer(d, v.no - 1) }),
    h("div", {},
      h("h3", {}, n > 1 ? `第 ${v.no} 版` : "教程", v.version_note ? h("span", { class: "note" }, ` · ${v.version_note}`) : null),
      h("div", { class: "kv" },
        h("span", {}, `生成 ${stamp(v.generated_at)}`),
        h("span", {}, `同步 ${stamp(v.synced_at)}`),
        h("span", {}, `${v.width}×${v.height} · ${size(v.bytes)}`),
        v.origin === "manual" ? h("span", {}, "手动上传") : null,
        v.provenance === "generated" ? h("span", {}, "原始生成图(含 OpenAI 签名)")
          : v.provenance === "processed" ? h("span", {}, "加工图(无签名)") : null),
      ingTable(v.ingredients),
      v.notes ? h("p", {}, v.notes) : null,
      h("div", { class: "actions" },
        h("button", { class: "btn primary", onclick: () => openViewer(d, v.no - 1) }, "全屏查看"),
        v.conversation_url ? h("a", { class: "btn", href: v.conversation_url, target: "_blank", rel: "noopener" }, "原始会话") : null,
        h("a", { class: "btn", href: fileUrl(v.file) + "?dl=" + encodeURIComponent(`${d.name}-v${v.no}`) }, "下载原图"),
        h("button", { class: "btn", onclick: () => editVersion(d, v) }, "编辑"),
        h("button", { class: "btn", onclick: () => moveVersion(d, v) }, "移到其他菜"),
        h("button", { class: "btn danger", onclick: () => deleteVersion(d, v) }, "删除"))));
}

function formSheet(title, fields, onSave) {
  const dlg = $("#menu");
  const inputs = {};
  const body = h("div", { class: "sheet-body" },
    fields.map((f) => {
      const el = f.multiline
        ? h("textarea", { placeholder: f.placeholder || "" })
        : h("input", { type: "text", list: f.list || null, placeholder: f.placeholder || "" });
      el.value = f.value || "";
      inputs[f.key] = el;
      return h("label", { class: "field" }, h("span", {}, f.label), el);
    }),
    h("datalist", { id: "catlist" }, state.categories.map((c) => h("option", { value: c }))),
    h("div", { class: "actions" },
      h("button", { class: "btn primary", onclick: async () => {
        const vals = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]));
        try { await onSave(vals); dlg.close(); } catch (e) { toast("保存失败:" + e.message); }
      } }, "保存"),
      h("button", { class: "btn", onclick: () => dlg.close() }, "取消")));
  dlg.replaceChildren(h("div", { class: "sheet-head" }, h("h2", {}, title)), body);
  if (!dlg.open) dlg.showModal();
}

function editDish(d) {
  formSheet("编辑菜谱", [
    { key: "name", label: "菜名(改成已有菜名会把两道菜合并)", value: d.name },
    { key: "category", label: "分类", value: d.category, list: "catlist" },
  ], async (v) => {
    const r = await api("PATCH", `/api/dishes/${d.id}`, { name: v.name, category: v.category });
    await load();
    openDetail(r.dish_id);
    toast(r.dish_id !== d.id ? "已合并到同名菜谱" : "已保存");
  });
}

function editVersion(d, v) {
  formSheet(`编辑 ${d.name} 第 ${v.no} 版`, [
    { key: "version_note", label: "版本说明(如:鸡腿 600g / 少油版)", value: v.version_note },
    { key: "ingredients", label: "食材及用量(每行一项,如:鸡腿 600g)", multiline: true,
      value: v.ingredients.map((i) => `${i.name} ${i.amount}`.trim()).join("\n") },
    { key: "notes", label: "备注", multiline: true, value: v.notes },
    { key: "conversation_url", label: "原始会话链接(chatgpt.com/c/… 或分享链接)", value: v.conversation_url },
  ], async (vals) => {
    await api("PATCH", `/api/versions/${v.id}`, vals);
    await load();
    openDetail(d.id);
    toast("已保存");
  });
}

function moveVersion(d, v) {
  formSheet(`把第 ${v.no} 版移到…`, [
    { key: "target", label: "目标菜名(已有菜名=并入;新名字=拆成新菜)", placeholder: "输入菜名", list: "dishlist" },
  ], async (vals) => {
    const name = vals.target.trim();
    if (!name) throw new Error("请输入菜名");
    const hit = state.dishes.find((x) => x.name === name);
    const r = await api("POST", `/api/versions/${v.id}/move`, hit ? { dish_id: hit.id } : { new_name: name });
    await load();
    openDetail(r.dish_id);
    toast("已移动");
  });
  $("#menu .sheet-body").append(h("datalist", { id: "dishlist" }, state.dishes.filter((x) => x.id !== d.id).map((x) => h("option", { value: x.name }))));
}

async function deleteVersion(d, v) {
  const last = d.versions.length === 1;
  if (!confirm(last ? `删除「${d.name}」?这是最后一个版本,整道菜会一起删除。` : `删除「${d.name}」第 ${v.no} 版?`)) return;
  try {
    await api("DELETE", `/api/versions/${v.id}`);
    await load();
    if (last) { $("#detail").close(); history.replaceState(null, "", "#"); } else openDetail(d.id);
    toast("已删除(之后重推同一张图也不会再收回)");
  } catch (e) { toast("删除失败:" + e.message); }
}

// ---------- 菜单:手动上传 / 同步日志 / 设置 ----------
async function openMenu() {
  const dlg = $("#menu");
  const info = await api("GET", "/api/info").catch(() => ({ stats: {} }));
  const s = info.stats || {};
  dlg.replaceChildren(
    h("div", { class: "sheet-head" }, h("h2", {}, "更多"), h("button", { class: "icon", onclick: () => dlg.close() }, "✕")),
    h("div", { class: "sheet-body" },
      h("div", { class: "kv" },
        h("span", {}, `${s.dishes ?? "?"} 道菜 / ${s.versions ?? "?"} 个版本`),
        h("span", {}, `原图共 ${size(s.bytes || 0)}`),
        h("span", {}, `最近入库 ${stamp(s.last_synced)}`)),
      h("div", { class: "menu-list" },
        h("button", { class: "btn", onclick: openUpload }, "手动上传图片…"),
        h("button", { class: "btn", onclick: openEvents }, "同步日志"),
        h("label", { class: "btn", style: "display:flex;align-items:center;gap:8px" },
          h("input", { type: "checkbox", checked: info.notify_new !== false, onchange: async (e) => {
            try { await api("PATCH", "/api/settings", { notify_new: e.target.checked }); toast("已保存"); }
            catch (err) { toast("保存失败:" + err.message); }
          } }), "新菜谱入库时推送到手机"))));
  if (!dlg.open) dlg.showModal();
}

function openUpload() {
  const dlg = $("#menu");
  const file = h("input", { type: "file", accept: "image/png,image/jpeg,image/webp", multiple: true });
  const fields = { dish_name: "", category: "", version_note: "", ingredients: "" };
  const inputs = {};
  const mk = (k, label, multi) => {
    const el = multi ? h("textarea", {}) : h("input", { type: "text", list: k === "category" ? "catlist" : null });
    inputs[k] = el;
    return h("label", { class: "field" }, h("span", {}, label), el);
  };
  dlg.replaceChildren(
    h("div", { class: "sheet-head" }, h("h2", {}, "手动上传"), h("button", { class: "icon", onclick: () => dlg.close() }, "✕")),
    h("div", { class: "sheet-body" },
      h("label", { class: "field" }, h("span", {}, "图片(原图,可多选;同一道菜的多个版本)"), file),
      mk("dish_name", "菜名(必填)"), mk("category", "分类"), mk("version_note", "版本说明"),
      mk("ingredients", "食材及用量(每行一项)", true),
      h("datalist", { id: "catlist" }, state.categories.map((c) => h("option", { value: c }))),
      h("div", { class: "actions" }, h("button", { class: "btn primary", onclick: async (e) => {
        if (!file.files.length || !inputs.dish_name.value.trim()) return toast("请选择图片并填写菜名");
        e.target.disabled = true;
        let ok = 0;
        for (const f of file.files) {
          const fd = new FormData();
          for (const k of Object.keys(fields)) fd.append(k, inputs[k].value);
          fd.append("generated_at", new Date(f.lastModified).toISOString());
          fd.append("image", f, f.name);
          try { await api("POST", "/api/upload", fd); ok++; } catch (err) { toast(`${f.name}:${err.message}`); }
        }
        e.target.disabled = false;
        await load();
        dlg.close();
        toast(`已上传 ${ok} 张`);
      } }, "上传"))));
}

async function openEvents() {
  const dlg = $("#menu");
  const { events } = await api("GET", "/api/events?limit=300");
  dlg.replaceChildren(
    h("div", { class: "sheet-head" }, h("h2", {}, "同步日志"), h("button", { class: "icon", onclick: () => dlg.close() }, "✕")),
    h("div", { class: "sheet-body" },
      h("table", { class: "events" }, h("tbody", {}, events.map((e) =>
        h("tr", { class: e.level }, h("td", { style: "white-space:nowrap" }, stamp(e.time)), h("td", {}, e.message)))))));
  if (!dlg.open) dlg.showModal();
}

// ---------- 事件绑定 ----------
loadPrefs();
let qTimer;
$("#q").addEventListener("input", (e) => { clearTimeout(qTimer); qTimer = setTimeout(() => { state.q = e.target.value; render(); }, 120); });
$("#favBtn").addEventListener("click", () => { state.fav = !state.fav; savePrefs(); render(); });
$("#sort").addEventListener("change", (e) => { state.sort = e.target.value; savePrefs(); render(); });
$("#menuBtn").addEventListener("click", openMenu);
$("#detail").addEventListener("close", () => { if (location.hash.startsWith("#dish-")) history.replaceState(null, "", "#"); });
for (const dlg of document.querySelectorAll("dialog")) {
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); }); // 点遮罩关闭
}
// 页面重新可见时刷新(厨房平板长时间挂着)
document.addEventListener("visibilitychange", () => { if (!document.hidden && !document.querySelector("dialog[open]")) load(); });

load().then(() => {
  const m = location.hash.match(/^#dish-(\d+)$/);
  if (m) openDetail(Number(m[1]));
}).catch((e) => toast("加载失败:" + e.message));
