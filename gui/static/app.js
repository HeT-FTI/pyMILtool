"use strict";

const WEATHER_KEYS = ["Tamb_db_C", "RH", "Tamb_pool_C"];
const WEATHER_LABELS = {
  Tamb_db_C: "环境干球温度",
  RH: "相对湿度",
  Tamb_pool_C: "泳池环境温度",
};
const STEP_STYLE_LABELS = {
  keyword: "关键字入参",
  payload: "字典入参",
  kwargs: "kwargs 入参",
  none: "无 step 入参",
};
const TYPE_LABELS = { number: "数值", boolean: "布尔", string: "文本", json: "JSON" };
const TIME_UNITS = [
  { id: "s", label: "秒", factor: 1 },
  { id: "min", label: "分钟", factor: 60 },
  { id: "h", label: "小时", factor: 3600 },
  { id: "day", label: "天", factor: 86400 },
];
const AIPUMP_CONTROL_IDS = new Set(["weather_csv", "price_csv"]);

const state = {
  bootstrap: null,
  plant: null,
  controller: null,
  preset: null,
  det: null,
  sessionId: null,
  values: null,
  original: null,
  currentCsvFile: "",
  jobId: null,
  running: false,
  pollTimer: null,
  pollFailures: 0,
  logCollapsed: false,
  batch: {
    xlsxPath: "",
    xlsxName: "",
    validation: null,
    id: null,
    running: false,
    pollTimer: null,
    pollFailures: 0,
    snapshot: null,
    compareColumn: "",
  },
};

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

function basename(path) {
  const text = String(path || "");
  const parts = text.split(/[\\/]/);
  return parts[parts.length - 1] || text;
}

function normPath(path) {
  return String(path || "").replace(/\\/g, "/").toLowerCase();
}

function numberOrNaN(value) {
  if (value === null || value === undefined) return NaN;
  if (typeof value === "string" && value.trim() === "") return NaN;
  return Number(value);
}

function formatNumber(value, digits = 2) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return n.toFixed(digits);
}

function formatLive(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  if (Math.abs(n) >= 1000) return n.toFixed(1);
  if (Math.abs(n) >= 10) return String(parseFloat(n.toFixed(2)));
  return String(parseFloat(n.toPrecision(4)));
}

function formatTime(sec) {
  const n = Number(sec);
  if (!Number.isFinite(n)) return "—";
  if (n >= 86400) return `${(n / 86400).toFixed(2)} 天`;
  if (n >= 3600) return `${(n / 3600).toFixed(2)} h`;
  if (n >= 60) return `${(n / 60).toFixed(1)} min`;
  return `${n.toFixed(1)} s`;
}

function formatCell(value) {
  if (value === null || value === undefined) return "—";
  if (typeof value !== "number") return String(value);
  if (!Number.isFinite(value)) return "—";
  if (Number.isInteger(value)) return String(value);
  const abs = Math.abs(value);
  if (abs >= 1000) return value.toFixed(2);
  if (abs >= 1) return String(parseFloat(value.toFixed(4)));
  if (abs === 0) return "0";
  return String(parseFloat(value.toPrecision(4)));
}

async function api(url, options = {}) {
  const opts = { ...options };
  if (opts.body && !opts.headers) opts.headers = { "Content-Type": "application/json" };
  let response;
  try {
    response = await fetch(url, opts);
  } catch (err) {
    throw new Error("无法连接本地服务，请确认 pyMILtool 窗口仍在运行");
  }
  const text = await response.text();
  let data = {};
  if (text) {
    try { data = JSON.parse(text); } catch (err) { data = { error: text }; }
  }
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || `请求失败（HTTP ${response.status}）`);
  }
  return data;
}

// ---------------------------------------------------------------------
// 提示与忙碌状态
// ---------------------------------------------------------------------
let toastTimer = null;
function showToast(message, type = "") {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast ${type}`.trim();
  el.classList.remove("hidden");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
}

function showAlert(message, type = "error") {
  const el = $("globalAlert");
  if (!message) {
    el.className = "alert hidden";
    el.innerHTML = "";
    return;
  }
  const tag = type === "error" ? "错误" : type === "success" ? "完成" : "提示";
  el.className = `alert ${type}`;
  el.innerHTML = `<strong>${tag}</strong><span>${esc(message)}</span>`;
}

function clearAlert() {
  showAlert("");
}

function setBusy(active) {
  $("topProgress").classList.toggle("active", active);
  $("plantCard").classList.toggle("is-busy", active);
  $("controllerCard").classList.toggle("is-busy", active);
}

// ---------------------------------------------------------------------
// 初始化
// ---------------------------------------------------------------------
async function init() {
  bindEvents();
  try {
    state.bootstrap = await api("/api/bootstrap");
    renderBootstrap();
    const badge = $("backendBadge");
    badge.classList.add("online");
    badge.querySelector("span").textContent = state.bootstrap.frozen ? "本地程序 · 在线" : "本地服务 · 在线";
  } catch (err) {
    const badge = $("backendBadge");
    badge.classList.add("offline");
    badge.querySelector("span").textContent = "本地服务离线";
    showAlert(err.message, "error");
  }
  renderImportCards();
  renderMapping();
  renderBatch();
  updateSections();
  refreshReadiness();
}

function renderBootstrap() {
  const wrap = $("exampleButtons");
  const items = (state.bootstrap && state.bootstrap.examples) || [];
  wrap.innerHTML = items.map((ex, index) => (
    `<button class="example-btn" type="button" data-example-index="${index}" title="${esc(ex.description)}">` +
    `<span class="mini-dot"></span>${esc(ex.label)}</button>`
  )).join("");
  wrap.querySelectorAll("[data-example-index]").forEach((btn) => {
    btn.addEventListener("click", () => loadExample(items[Number(btn.dataset.exampleIndex)]));
  });
}

function bindEvents() {
  // 被控对象导入
  $("plantFmuBtn").addEventListener("click", () => { guardIdle(); $("plantFmuInput").click(); });
  $("plantPyBtn").addEventListener("click", () => { guardIdle(); $("plantPyInput").click(); });
  $("plantPyDirBtn").addEventListener("click", () => { guardIdle(); $("plantPyDirInput").click(); });
  $("plantFmuInput").addEventListener("change", (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = "";
    if (file) importPlant(file, "fmu");
  });
  $("plantPyInput").addEventListener("change", (e) => {
    const entries = inputEntries(e.target);
    if (entries.length) importPlantPython(entries);
  });
  $("plantPyDirInput").addEventListener("change", (e) => {
    const entries = inputEntries(e.target);
    if (entries.length) importPlantPython(entries);
  });
  $("plantReplaceFmuBtn").addEventListener("click", () => {
    if (guardIdle()) $("plantFmuInput").click();
  });
  $("plantReplacePyBtn").addEventListener("click", () => {
    if (guardIdle()) $("plantPyInput").click();
  });
  $("plantClassSelect").addEventListener("change", (e) => {
    if (!guardIdle() || !state.plant) return;
    state.plant.class_name = e.target.value;
    state.preset = null;
    inspectResources();
  });
  $("plantEntrySelect").addEventListener("change", (e) => switchEntryFile("plant", e.target.value));
  setupDrop($("plantDrop"), (entries) => {
    if (!guardIdle()) return;
    const fmu = entries.find((entry) => entry.file.name.toLowerCase().endsWith(".fmu"));
    if (fmu) {
      importPlant(fmu.file, "fmu");
      return;
    }
    const pyEntries = entries.filter((entry) => entry.file.name.toLowerCase().endsWith(".py"));
    if (pyEntries.length) importPlantPython(pyEntries);
    else showAlert("被控对象仅支持 .fmu 模型或 .py 模型脚本", "error");
  });

  // 控制器导入
  $("controllerPickBtn").addEventListener("click", () => { guardIdle(); $("controllerInput").click(); });
  $("controllerPickDirBtn").addEventListener("click", () => { guardIdle(); $("controllerDirInput").click(); });
  $("controllerInput").addEventListener("change", (e) => {
    const entries = inputEntries(e.target);
    if (entries.length) importController(entries);
  });
  $("controllerDirInput").addEventListener("change", (e) => {
    const entries = inputEntries(e.target);
    if (entries.length) importController(entries);
  });
  $("controllerReplaceBtn").addEventListener("click", () => {
    if (guardIdle()) $("controllerInput").click();
  });
  $("controllerClassSelect").addEventListener("change", (e) => {
    if (!guardIdle() || !state.controller) return;
    state.controller.class_name = e.target.value;
    state.preset = null;
    inspectResources();
  });
  $("controllerEntrySelect").addEventListener("change", (e) => switchEntryFile("controller", e.target.value));
  setupDrop($("controllerDrop"), (entries) => {
    if (!guardIdle()) return;
    const pyEntries = entries.filter((entry) => entry.file.name.toLowerCase().endsWith(".py"));
    if (pyEntries.length) importController(pyEntries);
    else showAlert("控制器需要选择 .py 文件（可多选或拖入整个文件夹）", "error");
  });

  $("resetMappingBtn").addEventListener("click", resetMapping);
  $("resetCtrlParamsBtn").addEventListener("click", () => {
    if (!state.det) return;
    state.values.controllerParams = clone(state.original.controllerParams);
    renderControllerParams();
    refreshReadiness();
    showToast("控制器参数已恢复为检测默认值");
  });
  $("runBtn").addEventListener("click", runSimulation);
  $("cancelBtn").addEventListener("click", cancelSimulation);
  $("toggleLogBtn").addEventListener("click", toggleLog);
  $("exitBtn").addEventListener("click", exitApp);

  // 批量测试
  $("batchTemplateBtn").addEventListener("click", downloadBatchTemplate);
  $("batchXlsxBtn").addEventListener("click", () => { if (guardIdle()) $("batchXlsxInput").click(); });
  $("batchXlsxInput").addEventListener("change", (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = "";
    if (file) importBatchXlsx(file);
  });
  $("batchStartBtn").addEventListener("click", startBatch);
  $("batchCancelBtn").addEventListener("click", cancelBatch);
}

function guardIdle() {
  if (state.running || (state.batch && state.batch.running)) {
    showToast("仿真或批量测试运行中，请先停止后再更换模块", "error");
    return false;
  }
  return true;
}

function inputEntries(input) {
  const entries = Array.from(input.files || []).map((file) => ({
    file,
    relativePath: file.webkitRelativePath || "",
  }));
  input.value = "";
  return entries;
}

async function collectDroppedEntries(dataTransfer) {
  const rawEntries = [];
  const items = dataTransfer && dataTransfer.items ? Array.from(dataTransfer.items) : [];
  for (const item of items) {
    if (item.kind !== "file") continue;
    if (typeof item.webkitGetAsEntry === "function") {
      const entry = item.webkitGetAsEntry();
      if (entry) {
        rawEntries.push(entry);
        continue;
      }
    }
    if (typeof item.getAsFile === "function") {
      const file = item.getAsFile();
      if (file) rawEntries.push({ isFile: true, _file: file, name: file.name });
    }
  }
  if (!rawEntries.length) {
    const files = dataTransfer && dataTransfer.files ? Array.from(dataTransfer.files) : [];
    return files.map((file) => ({ file, relativePath: "" }));
  }
  const out = [];
  const walk = async (entry, prefix) => {
    if (entry.isFile) {
      const file = entry._file || await new Promise((resolve, reject) => entry.file(resolve, reject));
      out.push({ file, relativePath: prefix + entry.name });
      return;
    }
    if (entry.isDirectory) {
      const reader = entry.createReader();
      const children = [];
      for (;;) {
        const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
        if (!batch || !batch.length) break;
        children.push(...batch);
      }
      for (const child of children) await walk(child, `${prefix}${entry.name}/`);
    }
  };
  for (const entry of rawEntries) await walk(entry, "");
  return out;
}

function setupDrop(el, onEntries) {
  ["dragenter", "dragover"].forEach((ev) => el.addEventListener(ev, (e) => {
    e.preventDefault();
    e.stopPropagation();
    el.classList.add("drag-over");
  }));
  ["dragleave", "drop"].forEach((ev) => el.addEventListener(ev, (e) => {
    e.preventDefault();
    e.stopPropagation();
    el.classList.remove("drag-over");
  }));
  el.addEventListener("drop", (e) => {
    const dt = e.dataTransfer;
    if (!dt) return;
    collectDroppedEntries(dt)
      .then((entries) => { if (entries.length) onEntries(entries); })
      .catch((err) => showAlert(`读取拖入文件失败：${err.message}`, "error"));
  });
  el.addEventListener("click", (e) => {
    if (e.target.closest("button")) return;
    if (!guardIdle()) return;
    if (el.id === "plantDrop") $("plantFmuInput").click();
    else $("controllerInput").click();
  });
  el.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      el.click();
    }
  });
}

// ---------------------------------------------------------------------
// 上传与检测
// ---------------------------------------------------------------------
function pickEntryFile(files) {
  if (!files || !files.length) return null;
  const hintRe = /(controller|control|algo|algorithm|model|plant|main|ctrl)/i;
  const skipRe = /^(__init__|base|helper|helpers|util|utils|common|config)\.py$/i;
  const scored = files.map((item, index) => {
    const rel = String(item.relative_path || item.name || "").replace(/\\/g, "/");
    const depth = rel.split("/").filter(Boolean).length || 1;
    const base = String(item.name || basename(item.path) || "").toLowerCase();
    let score = 0;
    if (depth === 1) score += 30;
    else if (depth === 2) score += 10;
    if (hintRe.test(base)) score += 50;
    if (skipRe.test(base)) score -= 40;
    if (base === "__init__.py") score -= 60;
    return { item, score, depth, index };
  });
  scored.sort((a, b) => b.score - a.score || a.depth - b.depth || a.index - b.index);
  return scored[0].item;
}

function readFileDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error(`读取本地文件失败：${file.name}`));
    reader.readAsDataURL(file);
  });
}

async function uploadFiles(entries) {
  if (!entries || !entries.length) throw new Error("未选择文件");
  if (entries.length > 200) throw new Error("一次最多上传 200 个文件");
  let total = 0;
  for (const entry of entries) {
    if (entry.file.size > 128 * 1024 * 1024) throw new Error(`文件 ${entry.file.name} 超过 128 MB 上限`);
    total += entry.file.size;
  }
  if (total > 90 * 1024 * 1024) throw new Error("本次上传文件总大小超过约 90 MB 上限");
  const items = [];
  for (const entry of entries) {
    const data = await readFileDataUrl(entry.file);
    const item = { filename: entry.file.name, data_base64: data };
    if (entry.relativePath) item.relative_path = entry.relativePath;
    items.push(item);
  }
  const payload = items.length === 1 && !items[0].relative_path
    ? { filename: items[0].filename, data_base64: items[0].data_base64 }
    : { files: items };
  const res = await api("/api/upload", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (!res.files || !res.files.length) {
    res.files = [{ path: res.path, name: res.name, size: res.size, relative_path: res.name }];
  }
  return res;
}

function uploadFile(file) {
  return uploadFiles([{ file, relativePath: "" }]);
}

async function importPlant(file, type) {
  if (!guardIdle()) return;
  const ext = file.name.toLowerCase().slice(file.name.lastIndexOf("."));
  if (type === "fmu" && ext !== ".fmu") { showAlert("请选择 .fmu 格式的被控对象模型", "error"); return; }
  if (type === "python" && ext !== ".py") { showAlert("Python 模型需要选择 .py 文件", "error"); return; }
  setBusy(true);
  try {
    const up = await uploadFile(file);
    state.plant = { type, path: up.path, name: up.name, size: up.size, class_name: null, files: up.files };
    state.preset = null;
    await inspectResources(true);
  } catch (err) {
    showAlert(`上传被控对象失败：${err.message}`, "error");
  } finally {
    setBusy(false);
  }
}

async function importPlantPython(entries) {
  if (!guardIdle()) return;
  const pyEntries = entries.filter((entry) => entry.file.name.toLowerCase().endsWith(".py"));
  if (!pyEntries.length) { showAlert("Python 模型需要选择 .py 文件", "error"); return; }
  setBusy(true);
  try {
    const up = await uploadFiles(pyEntries);
    const files = (up.files || []).filter((item) => String(item.name || "").toLowerCase().endsWith(".py"));
    const entry = pickEntryFile(files);
    if (!entry) throw new Error("上传结果中没有可用的 .py 文件");
    state.plant = {
      type: "python", path: entry.path, name: entry.name, size: entry.size,
      class_name: null, files,
    };
    state.preset = null;
    await inspectResources(true);
  } catch (err) {
    showAlert(`上传被控对象失败：${err.message}`, "error");
  } finally {
    setBusy(false);
  }
}

async function importController(entries) {
  if (!guardIdle()) return;
  const pyEntries = entries.filter((entry) => entry.file.name.toLowerCase().endsWith(".py"));
  if (!pyEntries.length) { showAlert("控制器需要选择 .py 文件", "error"); return; }
  setBusy(true);
  try {
    const up = await uploadFiles(pyEntries);
    const files = (up.files || []).filter((item) => String(item.name || "").toLowerCase().endsWith(".py"));
    const entry = pickEntryFile(files);
    if (!entry) throw new Error("上传结果中没有可用的 .py 文件");
    state.controller = {
      path: entry.path, name: entry.name, size: entry.size,
      class_name: null, files,
    };
    state.preset = null;
    await inspectResources(true);
  } catch (err) {
    showAlert(`上传控制器失败：${err.message}`, "error");
  } finally {
    setBusy(false);
  }
}

function switchEntryFile(role, path) {
  if (!guardIdle()) return;
  const rec = role === "plant" ? state.plant : state.controller;
  if (!rec || !rec.files) return;
  const chosen = rec.files.find((item) => normPath(item.path) === normPath(path));
  if (!chosen || normPath(rec.path) === normPath(chosen.path)) return;
  rec.path = chosen.path;
  rec.name = chosen.name;
  rec.size = chosen.size;
  rec.class_name = null;
  state.preset = null;
  inspectResources();
}

async function loadExample(example) {
  if (!example || !guardIdle()) return;
  state.plant = { type: example.plant.type, path: example.plant.path, name: basename(example.plant.path), class_name: null, files: [] };
  state.controller = { path: example.controller.path, name: basename(example.controller.path), class_name: example.controller.class_name || null, files: [] };
  state.preset = example.id;
  setBusy(true);
  try {
    await inspectResources(true);
  } finally {
    setBusy(false);
  }
}

function plantRequest() {
  const req = { type: state.plant.type, path: state.plant.path };
  if (state.plant.class_name) req.class_name = state.plant.class_name;
  return req;
}

function controllerRequest() {
  const req = { path: state.controller.path };
  if (state.controller.class_name) req.class_name = state.controller.class_name;
  return req;
}

async function inspectResources(keepBusy = false) {
  if (!state.plant || !state.controller) return;
  if (!keepBusy) setBusy(true);
  try {
    const res = await api("/api/inspect", {
      method: "POST",
      body: JSON.stringify({
        plant: plantRequest(),
        controller: controllerRequest(),
        preset: state.preset || null,
      }),
    });
    state.sessionId = res.session_id;
    state.det = res;
    initValuesFromDetection(res);
    resetBatchSelection();
    clearAlert();
    resetRunView();
    renderAll();
    const nWarnings = (res.warnings || []).length;
    if (nWarnings) showToast(`接口检测完成，有 ${nWarnings} 条提示`, "");
    else showToast("接口检测完成，已自动完成信号映射", "success");
  } catch (err) {
    state.det = null;
    state.sessionId = null;
    state.values = null;
    state.original = null;
    resetRunView();
    renderAll();
    showAlert(`模块检测失败：${err.message}`, "error");
  } finally {
    if (!keepBusy) setBusy(false);
  }
}

function initValuesFromDetection(det) {
  const controllerParams = {};
  (det.controller.params || []).forEach((meta) => {
    const provided = det.parameters && det.parameters.controller
      && Object.prototype.hasOwnProperty.call(det.parameters.controller, meta.name);
    controllerParams[meta.name] = provided ? det.parameters.controller[meta.name]
      : (meta.has_default ? meta.default : null);
  });
  const plantParams = {};
  (det.plant.params || []).forEach((meta) => {
    const provided = det.parameters && det.parameters.plant
      && Object.prototype.hasOwnProperty.call(det.parameters.plant, meta.name);
    plantParams[meta.name] = provided ? det.parameters.plant[meta.name]
      : (meta.has_default ? meta.default : null);
  });
  state.values = {
    controllerParams,
    plantParams,
    controllerInputs: clone(det.wiring.controller_inputs || {}),
    plantInputs: clone(det.wiring.plant_inputs || {}),
    plantInit: clone(det.plant_init || {}),
    initialOutputs: clone(det.initial_outputs || {}),
    plantInitialOutputs: clone(det.plant_initial_outputs || {}),
    simulation: clone(det.simulation),
    weather: clone(det.weather),
  };
  state.original = clone(state.values);
  state.currentCsvFile = (det.weather && det.weather.csv_file) || "";
}

function renderAll() {
  renderImportCards();
  renderMapping();
  renderControllerParams();
  renderPlantConfig();
  renderWeather();
  renderSimSettings();
  renderBatch();
  updateSections();
  refreshReadiness();
}

function updateSections() {
  const locked = !state.det;
  ["mappingSection", "configSection", "runSection", "batchSection"].forEach((id) => {
    $(id).classList.toggle("is-locked", locked);
  });
}

// ---------------------------------------------------------------------
// 导入卡片渲染
// ---------------------------------------------------------------------
function renderImportCards() {
  renderPlantCard();
  renderControllerCard();
}

function fileBundleOf(rec) {
  if (!rec || rec.type === "fmu") return [];
  return Array.isArray(rec.files) ? rec.files : [];
}

function renderFileBundle(boxId, rec) {
  const box = $(boxId);
  const files = fileBundleOf(rec);
  if (files.length <= 1) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = `<span class="bundle-label">已上传 ${files.length} 个文件</span>` + files.map((item) => {
    const rel = item.relative_path || item.name || basename(item.path);
    const isEntry = normPath(item.path) === normPath(rec.path);
    return `<span class="bundle-chip${isEntry ? " entry" : ""}" title="${esc(item.path || "")}">${esc(rel)}${isEntry ? " · 入口" : ""}</span>`;
  }).join("");
}

function renderEntrySelect(wrapId, selectId, rec) {
  const wrap = $(wrapId);
  const select = $(selectId);
  const files = fileBundleOf(rec);
  if (files.length > 1) {
    wrap.classList.remove("hidden");
    select.innerHTML = files.map((item) => {
      const rel = item.relative_path || item.name || basename(item.path);
      return `<option value="${esc(item.path)}" ${normPath(item.path) === normPath(rec.path) ? "selected" : ""}>${esc(rel)}</option>`;
    }).join("");
  } else {
    wrap.classList.add("hidden");
    select.innerHTML = "";
  }
}

function renderPlantCard() {
  const has = !!state.plant;
  $("plantDrop").classList.toggle("hidden", has);
  $("plantLoaded").classList.toggle("hidden", !has);
  if (!has) return;
  const p = state.plant;
  const det = state.det && state.det.plant;
  const files = fileBundleOf(p);
  $("plantFileName").textContent = files.length > 1
    ? `${p.name || basename(p.path)} 等 ${files.length} 个文件`
    : (p.name || basename(p.path));
  $("plantFileName").title = files.length > 1 ? files.map((item) => item.path).join("\n") : (p.path || "");
  $("plantFileGlyph").textContent = p.type === "fmu" ? "FMU" : "PY";
  $("plantFileGlyph").className = `file-glyph ${p.type === "fmu" ? "fmu" : "py"}`;
  $("plantFileType").textContent = p.type === "fmu"
    ? "FMI 2.0 Co-Simulation 模型"
    : `Python 模型${det ? " · " + det.step_signature : ""}`;
  renderFileBundle("plantFilesBox", p);
  renderEntrySelect("plantEntryWrap", "plantEntrySelect", p);

  const classes = det ? det.classes || [] : [];
  const wrap = $("plantClassWrap");
  const select = $("plantClassSelect");
  if (classes.length > 1) {
    wrap.classList.remove("hidden");
    select.innerHTML = classes.map((name) => `<option value="${esc(name)}" ${name === det.class_name ? "selected" : ""}>${esc(name)}</option>`).join("");
  } else {
    wrap.classList.add("hidden");
  }

  const box = $("plantInterface");
  if (!det) {
    box.innerHTML = `<div class="iface-note">接口信息暂不可用，请查看页面上方的错误提示。</div>`;
    return;
  }
  const groups = [];
  groups.push(tagGroup("输入", det.inputs.map((i) => tagHtml("input", i.name, i.unit, i.description)), det.inputs.length ? "" : "无"));
  groups.push(tagGroup("输出", det.outputs.map((o) => tagHtml("output", o.name || o.port, o.unit, o.description || (o.key ? `返回键 ${o.key}` : ""))), det.outputs.length ? "" : "无"));
  if (det.init && det.init.length) {
    groups.push(tagGroup("初始化", det.init.map((i) => tagHtml("init", `${i.name} = ${formatLive(i.value)}`, i.unit, i.description)), ""));
  }
  if (det.params && det.params.length) {
    groups.push(tagGroup("参数", det.params.map((pMeta) => tagHtml("state", pMeta.name + (pMeta.required ? "*" : ""), "", pMeta.annotation)), ""));
  }
  const note = `<div class="iface-note"><b>${esc(det.type === "fmu" ? "FMU 元数据" : "Python 反射")}</b><span class="sep">·</span>` +
    `${det.inputs.length} 输入 / ${det.outputs.length} 输出` +
    (det.type === "fmu" ? `<span class="sep">·</span>仅列出可写 Real 输入与可读 Real 输出` : "") +
    `</div>`;
  box.innerHTML = groups.join("") + note;
}

function renderControllerCard() {
  const has = !!state.controller;
  $("controllerDrop").classList.toggle("hidden", has);
  $("controllerLoaded").classList.toggle("hidden", !has);
  if (!has) return;
  const c = state.controller;
  const det = state.det && state.det.controller;
  const files = fileBundleOf(c);
  $("controllerFileName").textContent = files.length > 1
    ? `${c.name || basename(c.path)} 等 ${files.length} 个文件`
    : (c.name || basename(c.path));
  $("controllerFileName").title = files.length > 1 ? files.map((item) => item.path).join("\n") : (c.path || "");
  $("controllerFileType").textContent = det ? `${det.class_name} · ${det.step_signature}` : "Python 控制器";
  renderFileBundle("controllerFilesBox", c);
  renderEntrySelect("controllerEntryWrap", "controllerEntrySelect", c);

  const classes = det ? det.classes || [] : [];
  const wrap = $("controllerClassWrap");
  const select = $("controllerClassSelect");
  if (classes.length > 1) {
    wrap.classList.remove("hidden");
    select.innerHTML = classes.map((name) => `<option value="${esc(name)}" ${name === det.class_name ? "selected" : ""}>${esc(name)}</option>`).join("");
  } else {
    wrap.classList.add("hidden");
  }

  const box = $("controllerInterface");
  if (!det) {
    box.innerHTML = `<div class="iface-note">接口信息暂不可用，请查看页面上方的错误提示。</div>`;
    return;
  }
  const groups = [];
  groups.push(tagGroup("入参", det.inputs.map((i) => tagHtml("input", i.name, "", "step() 输入")), det.inputs.length ? "" : "无"));
  groups.push(tagGroup("输出", det.outputs.map((o) => {
    const text = o.scalar ? `${o.port} ← 标量返回值` : `${o.port} ← ${o.key}`;
    return tagHtml("output", text, "", o.scalar ? "step() 返回单个数值" : "step() 返回字典的键");
  }), det.outputs.length ? "" : "无"));
  if (det.states && det.states.length) {
    groups.push(tagGroup("状态", det.states.map((s) => tagHtml("state", s, "", "可供结果列引用")), ""));
  }
  const note = `<div class="iface-note"><b>${esc(STEP_STYLE_LABELS[det.step_style] || det.step_style)}</b>` +
    `<span class="sep">·</span>${det.has_reset ? "含 reset()" : "无 reset()"}` +
    `<span class="sep">·</span>${(det.params || []).length} 个构造参数</div>`;
  box.innerHTML = groups.join("") + note;
}

function tagGroup(label, tags, emptyText) {
  const body = tags.length ? tags.join("") : `<span class="iface-note">${esc(emptyText || "无")}</span>`;
  return `<div class="iface-group"><span class="iface-label">${esc(label)}</span><div class="iface-tags">${body}</div></div>`;
}

function tagHtml(kind, text, unit, title) {
  const unitHtml = unit ? `<span class="unit">${esc(unit)}</span>` : "";
  return `<span class="tag ${kind}" title="${esc(title || "")}">${esc(text)}${unitHtml}</span>`;
}

// ---------------------------------------------------------------------
// 接口映射
// ---------------------------------------------------------------------
function resetMapping() {
  if (!state.det) return;
  state.values.controllerInputs = clone(state.det.wiring.controller_inputs || {});
  state.values.plantInputs = clone(state.det.wiring.plant_inputs || {});
  state.values.initialOutputs = clone(state.det.initial_outputs || {});
  state.values.plantInitialOutputs = clone(state.det.plant_initial_outputs || {});
  renderMapping();
  refreshReadiness();
  showToast("已恢复自动映射");
}

function mappingEqual(a, b) {
  if (!a || !b) return false;
  if (a.source !== b.source) return false;
  if (a.source !== "const") return true;
  const na = numberOrNaN(a.value);
  const nb = numberOrNaN(b.value);
  if (!Number.isNaN(na) && !Number.isNaN(nb)) return Math.abs(na - nb) < 1e-12;
  return String(a.value) === String(b.value);
}

function controllerSourceOptions() {
  const det = state.det;
  const options = [{
    value: "const",
    label: "常量（固定数值）",
  }];
  WEATHER_KEYS.forEach((key) => options.push({
    value: `weather.${key}`, label: `工况 · ${key}（${WEATHER_LABELS[key]}）`,
  }));
  (det.plant.outputs || []).forEach((out) => options.push({
    value: `plant.${out.port}`,
    label: `对象输出 · ${out.port}${out.unit ? ` [${out.unit}]` : ""}`,
  }));
  options.push({ value: "time", label: "仿真时间 · time (s)" });
  return options;
}

function plantSourceOptions() {
  const det = state.det;
  const options = [];
  (det.controller.outputs || []).forEach((out) => options.push({
    value: `algo.${out.port}`,
    label: `控制器输出 · algo.${out.port}${out.scalar ? "（标量）" : `（键 ${out.key}）`}`,
  }));
  WEATHER_KEYS.forEach((key) => options.push({
    value: `weather.${key}`, label: `工况 · ${key}（${WEATHER_LABELS[key]}）`,
  }));
  options.push({ value: "time", label: "仿真时间 · time (s)" });
  options.push({ value: "const", label: "常量（固定数值）" });
  return options;
}

function renderMapping() {
  const det = state.det;
  const summary = $("wiringSummary");
  const empty = $("mapEmpty");
  const grid = $("mapGrid");
  const initialArea = $("initialOutputsArea");
  const warningsBox = $("warningsBox");

  if (!det) {
    summary.textContent = "等待导入";
    summary.className = "summary-badge";
    empty.classList.remove("hidden");
    grid.classList.add("hidden");
    initialArea.classList.add("hidden");
    $("controllerInputsMap").innerHTML = "";
    $("plantInputsMap").innerHTML = "";
    warningsBox.classList.add("hidden");
    warningsBox.innerHTML = "";
    return;
  }
  empty.classList.add("hidden");
  grid.classList.remove("hidden");
  initialArea.classList.remove("hidden");

  const warnings = det.warnings || [];
  if (warnings.length) {
    warningsBox.classList.remove("hidden");
    warningsBox.innerHTML = `<strong>自动识别提示（${warnings.length} 条，可继续运行或手动调整）</strong><ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
  } else {
    warningsBox.classList.add("hidden");
    warningsBox.innerHTML = "";
  }

  const ctrlInputs = det.controller.inputs || [];
  const plantInputs = det.plant.inputs || [];
  const cOptions = controllerSourceOptions();
  const pOptions = plantSourceOptions();
  $("controllerInputsMap").innerHTML = ctrlInputs.length
    ? ctrlInputs.map((inp) => mapRowHtml("controller", inp.name, "", cOptions)).join("")
    : `<div class="empty-state small">该控制器 step() 不接收输入。</div>`;
  $("plantInputsMap").innerHTML = plantInputs.length
    ? plantInputs.map((inp) => mapRowHtml("plant", inp.name, inp.unit || inp.description || "", pOptions)).join("")
    : `<div class="empty-state small">该被控对象没有可写的输入端口。</div>`;

  bindMappingEvents($("controllerInputsMap"));
  bindMappingEvents($("plantInputsMap"));
  renderInitialOutputs();

  const allRows = [];
  ctrlInputs.forEach((inp) => allRows.push(["controller", inp.name]));
  plantInputs.forEach((inp) => allRows.push(["plant", inp.name]));
  const constants = allRows.filter(([kind, name]) => getMapping(kind)[name] && getMapping(kind)[name].source === "const").length;
  const originalMaps = { controller: state.original.controllerInputs, plant: state.original.plantInputs };
  const manual = allRows.filter(([kind, name]) => !mappingEqual(getMapping(kind)[name], originalMaps[kind][name])).length;
  summary.textContent = `${allRows.length} 个输入 · ${allRows.length - constants} 路信号 · ${manual ? `${manual} 处手动` : "自动匹配"}`;
  summary.className = `summary-badge ${manual ? "warn" : "good"}`;
}

function getMapping(kind) {
  return kind === "controller" ? state.values.controllerInputs : state.values.plantInputs;
}

function defaultConstFor(kind, name) {
  if (kind === "controller") return 0.0;
  const meta = ((state.det.plant.inputs) || []).find((i) => i.name === name);
  return meta && Number.isFinite(Number(meta.default)) ? Number(meta.default) : 0.0;
}

function mapRowHtml(kind, name, subtitle, options) {
  const map = getMapping(kind);
  const current = map[name] || { source: "const", value: 0.0 };
  const original = (kind === "controller" ? state.original.controllerInputs : state.original.plantInputs)[name];
  const manual = !mappingEqual(current, original);
  const opts = options.map((opt) => (
    `<option value="${esc(opt.value)}" ${opt.value === current.source ? "selected" : ""}>${esc(opt.label)}</option>`
  )).join("");
  const constValue = current.source === "const"
    ? `<input class="const-input" type="number" step="any" data-const-kind="${kind}" data-const-name="${esc(name)}" value="${esc(current.value ?? 0)}" placeholder="常量值" title="固定常量值">`
    : "";
  return `<div class="map-row ${manual ? "manual" : ""}" data-row-kind="${kind}" data-row-name="${esc(name)}">` +
    `<div class="map-name"><code>${esc(name)}</code>${subtitle ? `<small title="${esc(subtitle)}">${esc(subtitle)}</small>` : ""}</div>` +
    `<div class="map-arrow">→</div>` +
    `<div class="map-control"><select class="map-select" data-map-kind="${kind}" data-map-name="${esc(name)}">${opts}</select>${constValue}</div>` +
    `<span class="badge-auto">${manual ? "手动" : "自动"}</span>` +
    `</div>`;
}

function bindMappingEvents(container) {
  container.querySelectorAll(".map-select").forEach((select) => {
    select.addEventListener("change", () => {
      const kind = select.dataset.mapKind;
      const name = select.dataset.mapName;
      const map = getMapping(kind);
      const prev = map[name] || {};
      let value = prev.value;
      if (select.value === "const") {
        if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) {
          value = defaultConstFor(kind, name);
        }
      } else {
        value = null;
      }
      map[name] = { source: select.value, value, auto: false };
      renderMapping();
      refreshReadiness();
    });
  });
  container.querySelectorAll(".const-input").forEach((input) => {
    input.addEventListener("input", () => {
      const kind = input.dataset.constKind;
      const name = input.dataset.constName;
      const map = getMapping(kind);
      const entry = map[name] || { source: "const", value: null };
      entry.value = input.value === "" ? null : input.value;
      map[name] = entry;
      const original = (kind === "controller" ? state.original.controllerInputs : state.original.plantInputs)[name];
      const row = input.closest(".map-row");
      if (row) {
        const manual = !mappingEqual(entry, original);
        row.classList.toggle("manual", manual);
        const badge = row.querySelector(".badge-auto");
        if (badge) badge.textContent = manual ? "手动" : "自动";
      }
      updateWiringSummary();
      refreshReadiness();
    });
  });
}

function updateWiringSummary() {
  const det = state.det;
  if (!det) return;
  const allRows = [];
  (det.controller.inputs || []).forEach((inp) => allRows.push(["controller", inp.name]));
  (det.plant.inputs || []).forEach((inp) => allRows.push(["plant", inp.name]));
  const constants = allRows.filter(([kind, name]) => getMapping(kind)[name] && getMapping(kind)[name].source === "const").length;
  const originalMaps = { controller: state.original.controllerInputs, plant: state.original.plantInputs };
  const manual = allRows.filter(([kind, name]) => !mappingEqual(getMapping(kind)[name], originalMaps[kind][name])).length;
  const summary = $("wiringSummary");
  summary.textContent = `${allRows.length} 个输入 · ${allRows.length - constants} 路信号 · ${manual ? `${manual} 处手动` : "自动匹配"}`;
  summary.className = `summary-badge ${manual ? "warn" : "good"}`;
}

function renderInitialOutputs() {
  const det = state.det;
  const area = $("initialOutputsArea");
  const blocks = [];
  const addBlock = (title, help, bucket, outputs, values) => {
    if (!outputs || !outputs.length) return;
    const items = outputs.map((out) => (
      `<div class="initial-item"><code>${esc(out.port)}</code>` +
      `<input class="initial-input" type="text" data-initial-bucket="${bucket}" data-initial-port="${esc(out.port)}" ` +
      `value="${esc(values[out.port] ?? "")}" title="数值或 state:属性名"></div>`
    )).join("");
    blocks.push(`<div class="initial-title">${esc(title)}<small>${esc(help)}</small></div><div class="initial-grid">${items}</div>`);
  };
  addBlock("控制器输出首步初值", "数值或 state:属性名（如 state:current_freq）", "controller",
    det.controller.outputs, state.values.initialOutputs);
  if (det.plant.type === "python") {
    addBlock("对象输出首步初值", "数值或 state:属性名", "plant",
      det.plant.outputs, state.values.plantInitialOutputs);
  }
  if (!blocks.length) {
    area.classList.add("hidden");
    area.innerHTML = "";
    return;
  }
  area.classList.remove("hidden");
  area.innerHTML = blocks.join("");
  area.querySelectorAll(".initial-input").forEach((input) => {
    input.addEventListener("input", () => {
      const bucket = input.dataset.initialBucket;
      const port = input.dataset.initialPort;
      const target = bucket === "controller" ? state.values.initialOutputs : state.values.plantInitialOutputs;
      target[port] = input.value;
      refreshReadiness();
    });
  });
}

// ---------------------------------------------------------------------
// 参数 / 对象配置
// ---------------------------------------------------------------------
function isValueMissing(meta, value) {
  if (meta.ui_type === "boolean") return false;
  if (value === null || value === undefined) return !!meta.required;
  if (typeof value === "string" && value.trim() === "") {
    if (meta.ui_type === "json" && meta.has_default && meta.default === null) return false;
    return !!meta.required || (meta.ui_type === "number" && meta.has_default && meta.default !== null);
  }
  return false;
}

function renderParamField(meta, value, scope) {
  const type = meta.ui_type;
  const req = meta.required ? `<span class="param-req" title="必填构造参数">*</span>` : "";
  const label = `<span class="param-label"><code>${esc(meta.name)}${req}</code><span class="param-type">${esc(TYPE_LABELS[type] || type)}</span></span>`;
  const hintText = meta.annotation || (meta.required ? "必填构造参数" : (meta.has_default ? "可选 · 有默认值" : "可选"));
  const hint = `<span class="param-hint" title="${esc(hintText)}">${esc(hintText)}</span>`;
  const attrs = `data-param-scope="${scope}" data-param-name="${esc(meta.name)}"`;
  let control = "";
  if (type === "boolean") {
    const current = value === true || value === "true" || value === 1;
    control = `<select ${attrs}><option value="true" ${current ? "selected" : ""}>true</option><option value="false" ${!current ? "selected" : ""}>false</option></select>`;
  } else if (type === "json") {
    let text = "";
    if (value !== null && value !== undefined) {
      text = typeof value === "string" ? value : JSON.stringify(value);
    }
    control = `<textarea rows="2" ${attrs} placeholder="${meta.has_default && meta.default === null ? "留空表示不设置" : "JSON 数组或对象"}">${esc(text)}</textarea>`;
  } else if (type === "number") {
    const text = value === null || value === undefined ? "" : String(value);
    const placeholder = meta.has_default && meta.default !== null ? `默认 ${meta.default}` : (meta.required ? "必填" : "可选");
    control = `<input type="number" step="any" ${attrs} value="${esc(text)}" placeholder="${esc(placeholder)}">`;
  } else {
    const text = value === null || value === undefined ? "" : String(value);
    control = `<input type="text" ${attrs} value="${esc(text)}" placeholder="${meta.has_default && meta.default === "" ? "可留空" : "文本"}">`;
  }
  const missingClass = isValueMissing(meta, value) ? " is-required-empty" : "";
  return `<div class="param-field${missingClass}" data-param-field="${esc(meta.name)}">${label}${control}${hint}</div>`;
}

function updateParamFieldState(input, meta, value) {
  const field = input.closest(".param-field");
  if (field) field.classList.toggle("is-required-empty", isValueMissing(meta, value));
}

function bindParamFields(container, scope) {
  const metas = scope === "controller" ? state.det.controller.params : state.det.plant.params;
  const byName = Object.fromEntries(metas.map((m) => [m.name, m]));
  const store = scope === "controller" ? state.values.controllerParams : state.values.plantParams;
  container.querySelectorAll(`[data-param-scope="${scope}"]`).forEach((input) => {
    const name = input.dataset.paramName;
    const meta = byName[name];
    const eventName = input.tagName === "SELECT" ? "change" : "input";
    input.addEventListener(eventName, () => {
      let value;
      if (meta.ui_type === "boolean") value = input.value === "true";
      else value = input.value;
      store[name] = value;
      updateParamFieldState(input, meta, value);
      refreshReadiness();
    });
  });
}

function renderControllerParams() {
  const wrap = $("controllerParams");
  wrap.classList.add("param-grid");
  if (!state.det) {
    $("ctrlParamCount").textContent = "0";
    wrap.innerHTML = `<div class="empty-state small">导入控制器后显示构造参数。</div>`;
    return;
  }
  const metas = state.det.controller.params || [];
  $("ctrlParamCount").textContent = String(metas.length);
  if (!metas.length) {
    wrap.innerHTML = `<div class="empty-state small">该算法 __init__ 无需构造参数。</div>`;
    return;
  }
  wrap.innerHTML = metas.map((meta) => renderParamField(meta, state.values.controllerParams[meta.name], "controller")).join("");
  bindParamFields(wrap, "controller");
}

function renderPlantConfig() {
  const area = $("plantConfigArea");
  area.classList.remove("param-grid", "compact");
  if (!state.det) {
    area.innerHTML = `<div class="empty-state small">导入被控对象后显示。</div>`;
    return;
  }
  const det = state.det.plant;
  const sections = [];
  if (det.type === "python" && (det.params || []).length) {
    const fields = det.params.map((meta) => renderParamField(meta, state.values.plantParams[meta.name], "plant")).join("");
    sections.push(`<div class="param-subtitle">构造参数</div><div class="param-grid compact" data-plant-params>${fields}</div>`);
  }
  if ((det.init || []).length) {
    const fields = det.init.map((meta) => {
      const value = state.values.plantInit[meta.name];
      const unitHint = [meta.unit, meta.description].filter(Boolean).join(" · ");
      return `<div class="param-field" data-init-field="${esc(meta.name)}">` +
        `<span class="param-label"><code>${esc(meta.name)}</code><span class="param-type">数值</span></span>` +
        `<input type="number" step="any" data-init-name="${esc(meta.name)}" value="${esc(value ?? "")}" placeholder="初始化值">` +
        (unitHint ? `<span class="param-hint" title="${esc(unitHint)}">${esc(unitHint)}</span>` : `<span class="param-hint">${meta.source === "parameter" ? "FMU parameter" : "FMU 初始化输入"}</span>`) +
        `</div>`;
    }).join("");
    sections.push(`<div class="param-subtitle">初始化参数</div><div class="param-grid compact" data-init-params>${fields}</div>`);
  }
  if (!sections.length) {
    area.innerHTML = `<div class="empty-state small">${det.type === "fmu" ? "该 FMU 未声明初始化参数或可写参数。" : "该 Python 对象无需构造参数与初始化参数。"}</div>`;
    return;
  }
  area.innerHTML = sections.join("");
  const plantParamsGrid = area.querySelector("[data-plant-params]");
  if (plantParamsGrid) bindParamFields(plantParamsGrid, "plant");
  area.querySelectorAll("[data-init-name]").forEach((input) => {
    input.addEventListener("input", () => {
      state.values.plantInit[input.dataset.initName] = input.value;
      refreshReadiness();
    });
  });
}

// ---------------------------------------------------------------------
// 工况与时程
// ---------------------------------------------------------------------
function renderWeather() {
  const area = $("weatherArea");
  if (!state.det) {
    area.innerHTML = `<div class="empty-state small">导入后选择工况源。</div>`;
    return;
  }
  const weather = state.values.weather;
  const isConstant = weather.source_type === "constant";
  const options = ((state.bootstrap && state.bootstrap.weather_options) || []);
  const csvOptions = options.filter((o) => o.id !== "constant");
  let matchedId = null;
  csvOptions.forEach((o) => {
    if (!isConstant && normPath(o.csv_file) === normPath(weather.csv_file)) matchedId = o.id;
  });
  const currentCsv = weather.csv_file || state.currentCsvFile || "";
  let selectHtml = "";
  csvOptions.forEach((o) => {
    const selected = !isConstant && o.id === matchedId;
    selectHtml += `<option value="${esc(o.id)}" ${selected ? "selected" : ""}>${esc(o.label)}</option>`;
  });
  if (!isConstant && !matchedId && currentCsv) {
    selectHtml += `<option value="__current" selected>当前文件 · ${esc(basename(currentCsv))}</option>`;
  }
  selectHtml += `<option value="constant" ${isConstant ? "selected" : ""}>恒定工况（手动填写）</option>`;

  let detail = "";
  if (isConstant) {
    const cond = weather.constant_condition || {};
    detail = `<div class="form-grid-2" style="margin-top:10px">` +
      `<div class="form-row"><label>干球温度 Tamb_db_C (℃)</label><input id="weatherTamb" type="number" step="any" value="${esc(cond.Tamb_db_C ?? 25)}"></div>` +
      `<div class="form-row"><label>相对湿度 RH (%)</label><input id="weatherRh" type="number" step="any" value="${esc(cond.RH ?? 70)}"></div>` +
      `</div><div class="field-help">恒定工况覆盖整个仿真时程，RH 范围 0~100。</div>`;
  } else {
    detail = `<div class="csv-file-box" style="margin-top:10px">` +
      `<span class="csv-path" title="${esc(currentCsv)}">${esc(currentCsv || "尚未选择 CSV")}</span>` +
      `<button class="btn secondary sm" id="weatherCsvBtn" type="button">选择 CSV</button></div>` +
      `<input id="weatherCsvInput" type="file" accept=".csv" hidden>` +
      `<div class="field-help">CSV 需包含 time_s 列，以及 Tamb_db_C、RH 等工况列；超出文件时程后保持末值。</div>`;
  }
  area.innerHTML = `<div class="form-row"><label>环境工况来源</label><select id="weatherSelect">${selectHtml}</select></div>${detail}`;

  $("weatherSelect").addEventListener("change", (e) => {
    const value = e.target.value;
    if (value === "constant") {
      const detWeather = (state.det && state.det.weather) || {};
      state.values.weather = {
        source_type: "constant",
        csv_file: state.values.weather.csv_file || state.currentCsvFile || "",
        constant_condition: clone(state.values.weather.constant_condition || detWeather.constant_condition || { Tamb_db_C: 25, RH: 70, Tamb_pool_C: 25 }),
      };
    } else if (value === "__current") {
      state.values.weather.source_type = "csv";
      state.values.weather.csv_file = state.values.weather.csv_file || state.currentCsvFile;
    } else {
      const option = csvOptions.find((o) => o.id === value);
      if (option) {
        state.values.weather.source_type = "csv";
        state.values.weather.csv_file = option.csv_file;
      }
    }
    renderWeather();
    refreshReadiness();
  });
  if (isConstant) {
    $("weatherTamb").addEventListener("input", (e) => {
      ensureConstantCondition();
      state.values.weather.constant_condition.Tamb_db_C = e.target.value;
      refreshReadiness();
    });
    $("weatherRh").addEventListener("input", (e) => {
      ensureConstantCondition();
      state.values.weather.constant_condition.RH = e.target.value;
      refreshReadiness();
    });
  } else {
    $("weatherCsvBtn").addEventListener("click", () => {
      if (guardIdle()) $("weatherCsvInput").click();
    });
    $("weatherCsvInput").addEventListener("change", async (e) => {
      const file = e.target.files && e.target.files[0];
      e.target.value = "";
      if (!file || !guardIdle()) return;
      if (!file.name.toLowerCase().endsWith(".csv")) {
        showAlert("工况文件需要选择 .csv 文件", "error");
        return;
      }
      setBusy(true);
      try {
        const up = await uploadFile(file);
        state.values.weather.source_type = "csv";
        state.values.weather.csv_file = up.path;
        state.currentCsvFile = up.path;
        renderWeather();
        refreshReadiness();
        showToast("已导入工况 CSV", "success");
      } catch (err) {
        showAlert(`上传工况文件失败：${err.message}`, "error");
      } finally {
        setBusy(false);
      }
    });
  }
}

function ensureConstantCondition() {
  if (!state.values.weather.constant_condition) {
    state.values.weather.constant_condition = { Tamb_db_C: 25, RH: 70, Tamb_pool_C: 25 };
  }
}

function chooseStopUnit(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value <= 0) return TIME_UNITS[0];
  for (let i = TIME_UNITS.length - 1; i >= 0; i -= 1) {
    const unit = TIME_UNITS[i];
    const q = value / unit.factor;
    if (q >= 1 && Math.abs(q - Math.round(q)) < 1e-9) return unit;
  }
  return TIME_UNITS[0];
}

function renderSimSettings() {
  const area = $("simSettingsArea");
  if (!state.det) {
    area.innerHTML = `<div class="empty-state small">导入后设置时程。</div>`;
    return;
  }
  const sim = state.values.simulation;
  const unit = chooseStopUnit(sim.stop_time);
  const stopDisplay = Number(sim.stop_time) / unit.factor;
  const unitOptions = TIME_UNITS.map((u) => `<option value="${u.id}" ${u.id === unit.id ? "selected" : ""}>${u.label}</option>`).join("");
  area.innerHTML = `
    <div class="form-grid-2">
      <div class="form-row"><label for="simStart">起始时间 (s)</label><input id="simStart" type="number" step="any" value="${esc(sim.start_time)}"></div>
      <div class="form-row"><label for="simStop">仿真结束时间</label><div class="with-unit"><input id="simStop" type="number" step="any" value="${esc(parseFloat(stopDisplay.toPrecision(10)))}"><select id="simStopUnit">${unitOptions}</select></div></div>
    </div>
    <div class="form-grid-3" style="margin-top:10px">
      <div class="form-row"><label for="simStep">全局步长 (s)</label><input id="simStep" type="number" step="any" value="${esc(sim.step_size)}"></div>
      <div class="form-row"><label for="simPlantSample">对象采样 (s)</label><input id="simPlantSample" type="number" step="any" value="${esc(sim.plant_sample_time)}"></div>
      <div class="form-row"><label for="simAlgoSample">控制器采样 (s)</label><input id="simAlgoSample" type="number" step="any" value="${esc(sim.algo_sample_time)}"></div>
    </div>
    <div id="simPreview" class="sim-preview"></div>`;

  const bindText = (id, key) => {
    $(id).addEventListener("input", (e) => {
      state.values.simulation[key] = e.target.value;
      updateSimPreview();
      refreshReadiness();
    });
  };
  bindText("simStart", "start_time");
  bindText("simStep", "step_size");
  bindText("simPlantSample", "plant_sample_time");
  bindText("simAlgoSample", "algo_sample_time");
  $("simStop").addEventListener("input", (e) => {
    const factor = TIME_UNITS.find((u) => u.id === $("simStopUnit").value).factor;
    const n = numberOrNaN(e.target.value);
    state.values.simulation.stop_time = Number.isFinite(n) ? n * factor : "";
    updateSimPreview();
    refreshReadiness();
  });
  $("simStopUnit").addEventListener("change", (e) => {
    const factor = TIME_UNITS.find((u) => u.id === e.target.value).factor;
    const seconds = numberOrNaN(state.values.simulation.stop_time);
    if (Number.isFinite(seconds)) {
      $("simStop").value = String(parseFloat((seconds / factor).toPrecision(10)));
    }
    updateSimPreview();
  });
  updateSimPreview();
}

function simNumbers() {
  const sim = state.values.simulation;
  return {
    start: numberOrNaN(sim.start_time),
    stop: numberOrNaN(sim.stop_time),
    step: numberOrNaN(sim.step_size),
    plantSample: numberOrNaN(sim.plant_sample_time),
    algoSample: numberOrNaN(sim.algo_sample_time),
  };
}

function updateSimPreview() {
  const el = $("simPreview");
  if (!el || !state.values) return;
  const s = simNumbers();
  const valid = Object.values(s).every((v) => Number.isFinite(v)) && s.step > 0 && s.stop > s.start && s.plantSample > 0 && s.algoSample > 0;
  if (!valid) {
    el.className = "sim-preview bad";
    el.innerHTML = "时程参数不完整：步长与采样周期需大于 0，结束时间需大于起始时间。";
    return;
  }
  const points = Math.round((s.stop - s.start) / s.step) + 1;
  const aligned = Math.abs(s.algoSample / s.step - Math.round(s.algoSample / s.step)) < 1e-9;
  const notes = [];
  if (!aligned) notes.push("控制器采样不是全局步长的整数倍，引擎会自动向上对齐");
  el.className = `sim-preview${notes.length ? " bad" : ""}`;
  el.innerHTML = `共 <b>${points.toLocaleString()}</b> 个数据点 · 时程 <b>${formatTime(s.stop - s.start)}</b> · 控制器每 <b>${s.algoSample} s</b> 计算一次` +
    (notes.length ? `<br>${esc(notes[0])}` : "");
}

// ---------------------------------------------------------------------
// 收集表单 -> 覆盖项
// ---------------------------------------------------------------------
function collectParams(metas, values, label) {
  const out = {};
  const errors = [];
  (metas || []).forEach((meta) => {
    const name = meta.name;
    const value = values[name];
    if (meta.ui_type === "boolean") {
      out[name] = value === true || value === "true";
      return;
    }
    if (meta.ui_type === "number") {
      if (value === null || value === undefined || (typeof value === "string" && value.trim() === "")) {
        if (meta.required) errors.push(`${label}：${name} 为必填数值`);
        else if (meta.has_default && meta.default !== null) errors.push(`${label}：${name} 需要数值（可点击“恢复默认”）`);
        return;
      }
      const n = numberOrNaN(value);
      if (!Number.isFinite(n)) errors.push(`${label}：${name} 需要数值`);
      else out[name] = n;
      return;
    }
    if (meta.ui_type === "json") {
      if (value === null || value === undefined || (typeof value === "string" && value.trim() === "")) {
        if (meta.required) errors.push(`${label}：${name} 为必填 JSON`);
        return;
      }
      if (typeof value === "string") {
        try {
          out[name] = JSON.parse(value);
        } catch (err) {
          errors.push(`${label}：${name} 不是合法 JSON`);
        }
      } else {
        out[name] = value;
      }
      return;
    }
    const text = value === null || value === undefined ? "" : String(value);
    if (meta.required && text.trim() === "") {
      errors.push(`${label}：${name} 为必填参数`);
      return;
    }
    out[name] = text;
  });
  return { out, errors };
}

function collectMapping(kind) {
  const out = {};
  const errors = [];
  const metas = kind === "controller" ? state.det.controller.inputs : state.det.plant.inputs;
  const map = getMapping(kind);
  const label = kind === "controller" ? "控制器输入" : "对象输入";
  (metas || []).forEach((meta) => {
    const name = meta.name;
    const entry = map[name];
    if (!entry || !entry.source) {
      errors.push(`${label} ${name} 尚未选择数据来源`);
      return;
    }
    if (entry.source === "const") {
      const n = numberOrNaN(entry.value);
      if (!Number.isFinite(n)) errors.push(`${label} ${name} 的常量值需要数值`);
      else out[name] = { source: "const", value: n };
    } else {
      out[name] = { source: entry.source };
    }
  });
  return { out, errors };
}

function collectInitialOutputs(outputs, values, label) {
  const out = {};
  const errors = [];
  (outputs || []).forEach((outMeta) => {
    const port = outMeta.port;
    const raw = values[port];
    const text = raw === null || raw === undefined ? "" : String(raw).trim();
    if (!text) {
      errors.push(`${label} ${port} 的首步初值不能为空`);
      return;
    }
    if (text.startsWith("state:")) {
      if (text.length <= 6) errors.push(`${label} ${port} 的 state: 后缺少属性名`);
      else out[port] = text;
      return;
    }
    const n = Number(text);
    if (!Number.isFinite(n)) errors.push(`${label} ${port} 的初值需为数值或 state:属性名`);
    else out[port] = n;
  });
  return { out, errors };
}

function collectWeather(errors) {
  const weather = state.values.weather;
  if (weather.source_type === "csv") {
    if (!weather.csv_file) {
      errors.push("工况源：请选择工况 CSV 文件");
      return { source_type: "csv", csv_file: "" };
    }
    return { source_type: "csv", csv_file: weather.csv_file };
  }
  const cond = weather.constant_condition || {};
  const tamb = numberOrNaN(cond.Tamb_db_C);
  const rh = numberOrNaN(cond.RH);
  if (!Number.isFinite(tamb)) errors.push("恒定工况：干球温度 Tamb_db_C 需要数值");
  if (!Number.isFinite(rh) || rh < 0 || rh > 100) errors.push("恒定工况：相对湿度 RH 需在 0~100 之间");
  return {
    source_type: "constant",
    constant_condition: { Tamb_db_C: Number.isFinite(tamb) ? tamb : 25, RH: Number.isFinite(rh) ? rh : 70, Tamb_pool_C: Number.isFinite(tamb) ? tamb : 25 },
  };
}

function collectPayload() {
  if (!state.det || !state.sessionId || !state.values) {
    return { overrides: null, errors: ["请先导入被控对象与控制器"] };
  }
  const errors = [];
  const controllerParams = collectParams(state.det.controller.params, state.values.controllerParams, "控制器参数");
  errors.push(...controllerParams.errors);
  const plantParams = collectParams(state.det.plant.params, state.values.plantParams, "对象参数");
  errors.push(...plantParams.errors);

  const plantInit = {};
  (state.det.plant.init || []).forEach((meta) => {
    const n = numberOrNaN(state.values.plantInit[meta.name]);
    if (!Number.isFinite(n)) errors.push(`初始化参数 ${meta.name} 需要数值`);
    else plantInit[meta.name] = n;
  });

  const ci = collectMapping("controller");
  errors.push(...ci.errors);
  const pi = collectMapping("plant");
  errors.push(...pi.errors);
  const initOut = collectInitialOutputs(state.det.controller.outputs, state.values.initialOutputs, "控制器");
  errors.push(...initOut.errors);
  const plantInitOut = state.det.plant.type === "python"
    ? collectInitialOutputs(state.det.plant.outputs, state.values.plantInitialOutputs, "对象")
    : { out: {}, errors: [] };
  errors.push(...plantInitOut.errors);

  const s = simNumbers();
  if (!Number.isFinite(s.start)) errors.push("仿真起始时间需要数值");
  if (!Number.isFinite(s.stop)) errors.push("仿真结束时间需要数值");
  if (!Number.isFinite(s.step) || s.step <= 0) errors.push("全局步长必须大于 0");
  if (Number.isFinite(s.stop) && Number.isFinite(s.start) && s.stop <= s.start) errors.push("仿真结束时间必须大于起始时间");
  if (!Number.isFinite(s.plantSample) || s.plantSample <= 0) errors.push("对象采样周期必须大于 0");
  if (!Number.isFinite(s.algoSample) || s.algoSample <= 0) errors.push("控制器采样周期必须大于 0");
  if (Number.isFinite(s.stop) && Number.isFinite(s.start) && Number.isFinite(s.step) && s.step > 0) {
    const steps = (s.stop - s.start) / s.step;
    if (steps > 2000000) errors.push("仿真步数超过 200 万，请增大步长或缩短时程");
  }
  const weather = collectWeather(errors);

  const overrides = {
    controller_params: controllerParams.out,
    plant_params: plantParams.out,
    plant_init: plantInit,
    controller_inputs: ci.out,
    plant_inputs: pi.out,
    initial_outputs: initOut.out,
    plant_initial_outputs: plantInitOut.out,
    simulation: {
      start_time: Number.isFinite(s.start) ? s.start : 0,
      stop_time: Number.isFinite(s.stop) ? s.stop : 0,
      step_size: Number.isFinite(s.step) ? s.step : 0,
      plant_sample_time: Number.isFinite(s.plantSample) ? s.plantSample : 0,
      algo_sample_time: Number.isFinite(s.algoSample) ? s.algoSample : 0,
    },
    weather,
  };
  return { overrides, errors };
}

function refreshReadiness() {
  const runBtn = $("runBtn");
  const hint = $("runHint");
  if (state.running) {
    runBtn.disabled = true;
    hint.textContent = "仿真运行中，可查看实时进度与日志；需要中止请点击“停止仿真”。";
    hint.classList.remove("error-text");
    return;
  }
  if (state.batch && state.batch.running) {
    runBtn.disabled = true;
    hint.textContent = "批量测试运行中，单次仿真暂不可用；可在下方查看批量进度。";
    hint.classList.remove("error-text");
    return;
  }
  if (!state.det || !state.values) {
    runBtn.disabled = true;
    hint.textContent = "请先导入被控对象与控制器。";
    hint.classList.remove("error-text");
    return;
  }
  const { errors } = collectPayload();
  if (errors.length) {
    runBtn.disabled = true;
    hint.textContent = `${errors[0]}${errors.length > 1 ? `（另有 ${errors.length - 1} 项待处理）` : ""}`;
    hint.classList.add("error-text");
  } else {
    runBtn.disabled = false;
    hint.textContent = "配置就绪：控制器与被控对象闭环，点击右侧按钮开始联合仿真。";
    hint.classList.remove("error-text");
  }
}

// ---------------------------------------------------------------------
// 运行、轮询与结果
// ---------------------------------------------------------------------
function updateRunControls() {
  $("cancelBtn").classList.toggle("hidden", !state.running);
  const span = $("runBtn").querySelector("span");
  if (span) span.textContent = state.running ? "仿真运行中…" : "开始联合仿真";
  refreshReadiness();
}

function resetRunView() {
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
  state.jobId = null;
  state.running = false;
  state.pollFailures = 0;
  $("progressBar").style.width = "0%";
  $("progressBar").className = "progress-fill";
  $("progressLabel").textContent = "等待运行";
  $("progressPercent").textContent = "0%";
  $("liveMetrics").innerHTML = "";
  $("resultArea").classList.add("hidden");
  $("metricsGrid").innerHTML = "";
  $("previewTable").querySelector("thead").innerHTML = "";
  $("previewTable").querySelector("tbody").innerHTML = "";
  $("resultMeta").textContent = "";
  $("plotWrap").innerHTML = `<img id="plotImage" alt="闭环仿真曲线">`;
  $("logOutput").textContent = "尚无运行日志。";
  $("logOutput").classList.add("empty");
  $("cancelBtn").classList.add("hidden");
  $("cancelBtn").disabled = false;
  const span = $("runBtn").querySelector("span");
  if (span) span.textContent = "开始联合仿真";
}

async function runSimulation() {
  if (state.running) return;
  const { overrides, errors } = collectPayload();
  if (errors.length || !overrides) {
    showAlert(errors[0] || "配置尚未就绪", "error");
    refreshReadiness();
    return;
  }
  clearAlert();
  state.running = true;
  state.pollFailures = 0;
  state.jobId = null;
  $("resultArea").classList.add("hidden");
  $("metricsGrid").innerHTML = "";
  $("progressBar").style.width = "0%";
  $("progressBar").className = "progress-fill running";
  $("progressLabel").textContent = "正在提交仿真任务…";
  $("progressPercent").textContent = "0%";
  $("liveMetrics").innerHTML = "";
  $("logOutput").textContent = "正在初始化模型与算法，请稍候…";
  $("logOutput").classList.remove("empty");
  updateRunControls();
  try {
    const res = await api("/api/run", {
      method: "POST",
      body: JSON.stringify({ session_id: state.sessionId, overrides }),
    });
    state.jobId = res.job_id;
    schedulePoll(120);
  } catch (err) {
    state.running = false;
    updateRunControls();
    $("progressLabel").textContent = "任务提交失败";
    $("progressBar").className = "progress-fill failed";
    showAlert(`无法启动仿真：${err.message}`, "error");
  }
}

function schedulePoll(delay) {
  if (state.pollTimer) clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(pollJob, delay);
}

async function pollJob() {
  state.pollTimer = null;
  if (!state.jobId) return;
  try {
    const data = await api(`/api/jobs/${state.jobId}`);
    state.pollFailures = 0;
    const job = data.job;
    renderJob(job);
    if (["succeeded", "failed", "cancelled"].includes(job.status)) {
      state.running = false;
      state.pollTimer = null;
      updateRunControls();
      if (job.status === "succeeded") {
        showToast(`仿真完成，共 ${Number(job.row_count).toLocaleString()} 个数据点`, "success");
      } else if (job.status === "failed") {
        showAlert(`仿真失败：${job.error || "未知错误"}\n请查看运行日志中的异常堆栈，或调整参数后重试。`, "error");
      } else {
        showToast("仿真已停止");
      }
      return;
    }
    schedulePoll(350);
  } catch (err) {
    state.pollFailures += 1;
    if (state.pollFailures >= 5) {
      state.running = false;
      state.pollTimer = null;
      updateRunControls();
      showAlert(`与本地服务的连接中断：${err.message}`, "error");
      return;
    }
    schedulePoll(700);
  }
}

function renderJob(job) {
  $("progressBar").style.width = `${Math.max(0, Math.min(100, Number(job.progress) || 0))}%`;
  $("progressBar").className = `progress-fill ${job.status}`;
  $("progressPercent").textContent = `${formatNumber(job.progress, 1)}%`;
  let label = "等待运行";
  if (job.status === "queued") label = "任务排队中…";
  else if (job.status === "running") {
    label = `仿真运行中 · t = ${formatTime(job.current_time)} / ${formatTime(job.stop_time)} · 已用 ${formatNumber(job.elapsed, 1)} s`;
  } else if (job.status === "succeeded") {
    label = `仿真完成 · ${Number(job.row_count || 0).toLocaleString()} 个数据点 · 用时 ${formatNumber(job.elapsed, 2)} s`;
  } else if (job.status === "failed") {
    label = `仿真失败：${job.error || "未知错误"}`;
  } else if (job.status === "cancelled") {
    label = "仿真已停止";
  }
  $("progressLabel").textContent = label;

  const live = job.live || {};
  const keys = Object.keys(live);
  $("liveMetrics").innerHTML = keys.map((key) => (
    `<span class="live-chip">${esc(key)} <b>${esc(formatLive(live[key]))}</b></span>`
  )).join("");

  const logEl = $("logOutput");
  if (job.log) {
    logEl.textContent = job.log;
    logEl.classList.remove("empty");
    if (job.status === "running" || job.status === "queued") {
      logEl.scrollTop = logEl.scrollHeight;
    }
  }
  if (job.status === "succeeded" && job.columns) {
    renderResults(job);
    $("resultArea").classList.remove("hidden");
  } else {
    $("resultArea").classList.add("hidden");
  }
}

function renderResults(job) {
  $("resultMeta").textContent = `共 ${Number(job.row_count).toLocaleString()} 行数据 · ${job.columns.length} 列 · 运行用时 ${formatNumber(job.elapsed, 2)} s · 输出目录：${job.output_dir || "—"}`;

  $("metricsGrid").innerHTML = (job.metrics || []).map((m) => (
    `<div class="metric-card"><div class="metric-label">${esc(m.label)}</div>` +
    `<div class="metric-value-row"><span class="metric-value">${esc(m.value)}</span><span class="metric-unit">${esc(m.unit || "")}</span></div></div>`
  )).join("");

  $("downloadCsv").href = job.csv_url;
  $("downloadPlot").href = job.plot_url;
  $("downloadConfig").href = job.config_url;
  $("openPlot").href = job.plot_url;
  const plotWrap = $("plotWrap");
  plotWrap.innerHTML = `<img id="plotImage" alt="闭环仿真曲线">`;
  const img = $("plotImage");
  img.addEventListener("error", () => {
    plotWrap.innerHTML = `<div class="plot-error">曲线图生成失败或结果中没有可绘制的数值列，可下载 CSV 查看完整数据。</div>`;
  });
  img.src = `${job.plot_url}?t=${Date.now()}`;

  const table = $("previewTable");
  const thead = table.querySelector("thead");
  const tbody = table.querySelector("tbody");
  const columns = job.columns || [];
  thead.innerHTML = `<tr>${columns.map((c) => `<th>${esc(c)}</th>`).join("")}</tr>`;
  tbody.innerHTML = (job.preview || []).map((row) => (
    `<tr>${row.map((cell) => `<td>${esc(formatCell(cell))}</td>`).join("")}</tr>`
  )).join("");
  $("tableCaption").textContent = `前 ${(job.preview || []).length} 行 / 共 ${Number(job.row_count).toLocaleString()} 行 · 支持横向滚动`;
}

async function cancelSimulation() {
  if (!state.jobId || !state.running) return;
  const btn = $("cancelBtn");
  btn.disabled = true;
  try {
    const res = await api(`/api/jobs/${state.jobId}/cancel`, { method: "POST", body: "{}" });
    if (res.cancelled) showToast("已发送停止请求，正在终止当前步");
    else showToast("任务已结束，无需停止");
  } catch (err) {
    showAlert(`停止仿真失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

function toggleLog() {
  state.logCollapsed = !state.logCollapsed;
  const card = $("toggleLogBtn").closest(".log-card");
  card.classList.toggle("collapsed", state.logCollapsed);
  $("toggleLogBtn").textContent = state.logCollapsed ? "展开" : "收起";
}

// ---------------------------------------------------------------------
// 批量测试（xlsx 用例）
// ---------------------------------------------------------------------
function batchStatusLabel(status) {
  return ({
    queued: "排队中", running: "运行中", succeeded: "成功", failed: "失败",
    skipped: "已跳过", cancelled: "已停止", completed: "已完成",
  })[status] || status;
}

function formatBatchValue(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "TRUE" : "FALSE";
  if (typeof value === "number") return formatCell(value);
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function resetBatchSelection() {
  const b = state.batch;
  if (!b || b.running) return;
  if (b.pollTimer) {
    clearTimeout(b.pollTimer);
    b.pollTimer = null;
  }
  b.xlsxPath = "";
  b.xlsxName = "";
  b.validation = null;
  b.id = null;
  b.snapshot = null;
  b.compareColumn = "";
  $("batchXlsxName").textContent = "未选择文件";
  $("batchValidateBox").classList.add("hidden");
  $("batchValidateBox").innerHTML = "";
  $("batchResultArea").classList.add("hidden");
  $("batchProgressBar").style.width = "0%";
  $("batchProgressBar").className = "progress-fill";
  $("batchProgressLabel").textContent = "等待批量测试";
  $("batchProgressPercent").textContent = "0%";
  $("batchCurrentCase").classList.add("hidden");
  $("batchProgressLabel").textContent = "等待批量测试";
}

function renderBatch() {
  const b = state.batch;
  if (!b) return;
  const hasDet = !!state.det && !!state.values;
  $("batchTemplateBtn").disabled = !hasDet || b.running;
  $("batchXlsxBtn").disabled = !hasDet || b.running;
  const v = b.validation;
  const startReady = hasDet && v && v.valid && v.enabled_count > 0 && !b.running && !state.running;
  $("batchStartBtn").disabled = !startReady;
  $("batchCancelBtn").classList.toggle("hidden", !b.running);
  $("batchCancelBtn").disabled = false;

  const badge = $("batchSummaryBadge");
  if (!v) {
    badge.textContent = hasDet ? "尚未选择用例表" : "等待导入模块";
    badge.className = "summary-badge";
  } else if (!v.valid) {
    badge.textContent = `校验失败 · ${v.errors.length} 处问题`;
    badge.className = "summary-badge warn";
  } else {
    badge.textContent = `${v.case_count} 个用例 · ${v.enabled_count} 个启用` + (v.warnings.length ? ` · ${v.warnings.length} 条提示` : "");
    badge.className = "summary-badge good";
  }
  renderBatchValidation();
}

function renderBatchValidation() {
  const box = $("batchValidateBox");
  const v = state.batch.validation;
  if (!v) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  const parts = [];
  parts.push(`<div class="batch-validate-head">` +
    `<span class="summary-badge ${v.valid ? "good" : "warn"}">${v.valid ? "校验通过" : "校验未通过"}</span>` +
    `<span>共 ${v.case_count} 个用例，${v.enabled_count} 个启用</span>` +
    (v.warnings && v.warnings.length ? `<span>· ${v.warnings.length} 条提示</span>` : "") +
    `</div>`);
  if (v.errors && v.errors.length) {
    parts.push(`<ul class="batch-issue-list errors">` + v.errors.map((err) => {
      const where = err.row ? `第 ${err.row} 行` : "";
      const id = err.case_id ? `（${err.case_id}）` : "";
      return `<li>${esc(where + id)} ${esc(err.message)}</li>`;
    }).join("") + `</ul>`);
  }
  if (v.warnings && v.warnings.length) {
    parts.push(`<ul class="batch-issue-list warnings">` + v.warnings.map((w) => `<li>${esc(w)}</li>`).join("") + `</ul>`);
  }
  if (v.cases && v.cases.length) {
    const cols = (v.columns || []).filter((col) => v.cases.some((c) => c.values && c.values[col.header] !== null && c.values[col.header] !== undefined && c.values[col.header] !== ""));
    const shownCols = cols.slice(0, 14);
    parts.push(`<div class="table-wrap"><table class="batch-table"><thead><tr>` +
      `<th>case_id</th><th>启用</th><th>备注</th>` +
      shownCols.map((col) => `<th>${esc(col.header)}</th>`).join("") +
      `</tr></thead><tbody>` +
      v.cases.map((c) => `<tr>` +
        `<td><code>${esc(c.case_id)}</code></td>` +
        `<td>${c.enabled ? "1" : "0"}</td>` +
        `<td>${esc(c.note || "")}</td>` +
        shownCols.map((col) => `<td>${esc(formatBatchValue(c.values[col.header]))}</td>`).join("") +
        `</tr>`).join("") +
      `</tbody></table></div>`);
    if (cols.length > shownCols.length) {
      parts.push(`<div class="field-help">仅预览前 ${shownCols.length} 个非空参数列，另有 ${cols.length - shownCols.length} 列已解析。</div>`);
    }
  }
  box.className = "batch-validate" + (v.valid ? "" : " has-error");
  box.innerHTML = parts.join("");
}

async function downloadBatchTemplate() {
  const { overrides, errors } = collectPayload();
  if (errors.length || !overrides) {
    showAlert(`无法生成模板：${errors[0] || "配置尚未就绪"}`, "error");
    return;
  }
  try {
    const resp = await fetch("/api/batch/template", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: state.sessionId, overrides }),
    });
    if (!resp.ok) {
      let message = `请求失败（HTTP ${resp.status}）`;
      try {
        const data = await resp.json();
        if (data && data.error) message = data.error;
      } catch (err) { /* 非 JSON 响应 */ }
      throw new Error(message);
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "pyMILtool_batch_template.xlsx";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    showToast("模板已下载：修改或新增 case 后重新上传", "success");
  } catch (err) {
    showAlert(`生成模板失败：${err.message}`, "error");
  }
}

async function importBatchXlsx(file) {
  if (!guardIdle()) return;
  if (!file.name.toLowerCase().endsWith(".xlsx")) {
    showAlert("批量测试用例表需要选择 .xlsx 文件", "error");
    return;
  }
  const { overrides, errors } = collectPayload();
  if (errors.length || !overrides) {
    showAlert(`请先完善当前配置：${errors[0] || "配置尚未就绪"}`, "error");
    return;
  }
  setBusy(true);
  try {
    const up = await uploadFiles([{ file, relativePath: "" }]);
    state.batch.xlsxPath = up.path;
    state.batch.xlsxName = up.name || file.name;
    state.batch.validation = null;
    state.batch.id = null;
    state.batch.snapshot = null;
    $("batchXlsxName").textContent = state.batch.xlsxName;
    $("batchResultArea").classList.add("hidden");
    await validateBatch();
  } catch (err) {
    showAlert(`上传用例表失败：${err.message}`, "error");
  } finally {
    setBusy(false);
  }
}

async function validateBatch() {
  const b = state.batch;
  if (!b.xlsxPath || !state.sessionId) return false;
  const { overrides, errors } = collectPayload();
  if (errors.length || !overrides) {
    showAlert(`请先完善当前配置：${errors[0] || "配置尚未就绪"}`, "error");
    return false;
  }
  try {
    const res = await api("/api/batch/validate", {
      method: "POST",
      body: JSON.stringify({ session_id: state.sessionId, xlsx_path: b.xlsxPath, overrides }),
    });
    b.validation = res;
    renderBatch();
    if (res.valid) showToast(`用例表校验通过：${res.case_count} 个用例，${res.enabled_count} 个启用`, "success");
    else showAlert(`用例表有 ${res.errors.length} 处问题，请修改后重新上传`, "error");
    return res.valid;
  } catch (err) {
    b.validation = null;
    renderBatch();
    showAlert(`校验用例表失败：${err.message}`, "error");
    return false;
  }
}

async function startBatch() {
  const b = state.batch;
  if (b.running || state.running) return;
  const { overrides, errors } = collectPayload();
  if (errors.length || !overrides) {
    showAlert(errors[0] || "配置尚未就绪", "error");
    return;
  }
  if (!b.xlsxPath) {
    showAlert("请先选择批量测试用例表 .xlsx", "error");
    return;
  }
  if (!b.validation || !b.validation.valid) {
    showAlert("用例表尚未通过校验，请先上传并通过校验", "error");
    return;
  }
  clearAlert();
  b.running = true;
  b.pollFailures = 0;
  b.id = null;
  b.snapshot = null;
  b.compareColumn = "";
  $("batchResultArea").classList.add("hidden");
  $("batchProgressBar").style.width = "0%";
  $("batchProgressBar").className = "progress-fill running";
  $("batchProgressLabel").textContent = "正在提交批量测试任务…";
  $("batchProgressPercent").textContent = "0%";
  $("batchCurrentCase").classList.add("hidden");
  renderBatch();
  refreshReadiness();
  try {
    const res = await api("/api/batch/start", {
      method: "POST",
      body: JSON.stringify({ session_id: state.sessionId, xlsx_path: b.xlsxPath, overrides }),
    });
    b.id = res.batch_id;
    scheduleBatchPoll(150);
  } catch (err) {
    b.running = false;
    renderBatch();
    refreshReadiness();
    $("batchProgressLabel").textContent = "批量任务提交失败";
    $("batchProgressBar").className = "progress-fill failed";
    showAlert(`无法启动批量测试：${err.message}`, "error");
  }
}

function scheduleBatchPoll(delay) {
  const b = state.batch;
  if (b.pollTimer) clearTimeout(b.pollTimer);
  b.pollTimer = setTimeout(pollBatch, delay);
}

async function pollBatch() {
  const b = state.batch;
  b.pollTimer = null;
  if (!b.id || !b.running) return;
  try {
    const data = await api(`/api/batch/${b.id}`);
    b.pollFailures = 0;
    b.snapshot = data.batch;
    renderBatchJob(data.batch);
    if (["completed", "failed", "cancelled"].includes(data.batch.status)) {
      b.running = false;
      b.pollTimer = null;
      renderBatch();
      refreshReadiness();
      if (data.batch.status === "completed") {
        showToast(`批量测试完成：${data.batch.completed_cases}/${data.batch.enabled_cases} 个用例已执行`, "success");
      } else if (data.batch.status === "failed") {
        showAlert(`批量测试失败：${data.batch.error || "未知错误"}`, "error");
      } else {
        showToast("批量测试已停止");
      }
      return;
    }
    scheduleBatchPoll(450);
  } catch (err) {
    b.pollFailures += 1;
    if (b.pollFailures >= 5) {
      b.running = false;
      b.pollTimer = null;
      renderBatch();
      refreshReadiness();
      showAlert(`与本地服务的连接中断：${err.message}`, "error");
      return;
    }
    scheduleBatchPoll(800);
  }
}

async function cancelBatch() {
  const b = state.batch;
  if (!b.id || !b.running) return;
  const btn = $("batchCancelBtn");
  btn.disabled = true;
  try {
    const res = await api(`/api/batch/${b.id}/cancel`, { method: "POST", body: "{}" });
    if (res.cancelled) showToast("已发送停止请求，当前用例完成后停止");
    else showToast("批量任务已结束，无需停止");
  } catch (err) {
    showAlert(`停止批量测试失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

function renderBatchJob(batch) {
  const total = batch.enabled_cases || 0;
  const done = batch.completed_cases || 0;
  let label = "等待批量测试";
  if (batch.status === "queued") label = "批量任务排队中…";
  else if (batch.status === "running") {
    label = `批量运行中 · 已完成 ${done}/${total} 个用例` +
      (batch.current_case ? ` · 当前 ${batch.current_case}` : "") +
      ` · 已用 ${formatNumber(batch.elapsed, 1)} s`;
  } else if (batch.status === "completed") {
    const cases = batch.cases || [];
    const ok = cases.filter((c) => c.status === "succeeded").length;
    const failed = cases.filter((c) => c.status === "failed").length;
    label = `批量测试完成 · 成功 ${ok} 个` + (failed ? ` · 失败 ${failed} 个` : "") +
      ` · 用时 ${formatNumber(batch.elapsed, 1)} s`;
  } else if (batch.status === "cancelled") {
    label = `批量测试已停止 · 已完成 ${done}/${total} 个用例`;
  } else if (batch.status === "failed") {
    label = `批量测试失败：${batch.error || "未知错误"}`;
  }
  $("batchProgressLabel").textContent = label;
  $("batchProgressPercent").textContent = `${formatNumber(batch.progress, 1)}%`;
  $("batchProgressBar").style.width = `${Math.max(0, Math.min(100, Number(batch.progress) || 0))}%`;
  $("batchProgressBar").className = `progress-fill ${batch.status === "completed" ? "succeeded" : batch.status}`;

  const current = (batch.cases || []).find((c) => c.status === "running");
  const currentEl = $("batchCurrentCase");
  if (current) {
    currentEl.textContent = `当前用例：${current.case_id} · 进度 ${formatNumber(current.progress, 1)}%${current.note ? ` · 备注：${current.note}` : ""}`;
    currentEl.classList.remove("hidden");
  } else {
    currentEl.classList.add("hidden");
  }

  renderBatchCasesTable(batch);
  if (batch.status === "running" || batch.status === "queued") return;
  $("batchResultArea").classList.remove("hidden");
  renderBatchResults(batch);
}

function renderBatchCasesTable(batch) {
  const table = $("batchCasesTable");
  const thead = table.querySelector("thead");
  const tbody = table.querySelector("tbody");
  thead.innerHTML = `<tr><th>#</th><th>case_id</th><th>状态</th><th>进度</th><th>耗时 (s)</th><th>备注</th><th>结果</th><th>错误信息</th></tr>`;
  tbody.innerHTML = (batch.cases || []).map((c) => {
    const links = [];
    if (c.csv_url) links.push(`<a href="${c.csv_url}" download>CSV</a>`);
    if (c.plot_url) links.push(`<a href="${c.plot_url}" target="_blank" rel="noopener">曲线</a>`);
    if (c.config_url) links.push(`<a href="${c.config_url}" download>配置</a>`);
    if (c.log_url) links.push(`<a href="${c.log_url}" target="_blank" rel="noopener">日志</a>`);
    const progress = c.status === "running" || c.status === "succeeded"
      ? `<span class="batch-cell-progress"><span class="bar"><i style="width:${Math.max(0, Math.min(100, Number(c.progress) || 0))}%"></i></span><span>${formatNumber(c.progress, 0)}%</span></span>`
      : "—";
    return `<tr>` +
      `<td>${Number(c.index) + 1}</td>` +
      `<td><code>${esc(c.case_id)}</code></td>` +
      `<td><span class="batch-status ${esc(c.status)}">${esc(batchStatusLabel(c.status))}</span></td>` +
      `<td>${progress}</td>` +
      `<td class="num">${c.status === "running" || c.status === "succeeded" || c.status === "failed" || c.status === "cancelled" ? formatNumber(c.elapsed, 2) : "—"}</td>` +
      `<td>${esc(c.note || "")}</td>` +
      `<td>${links.length ? `<span class="batch-links">${links.join("")}</span>` : "—"}</td>` +
      `<td>${c.error ? `<span class="batch-ellipsis" title="${esc(c.error)}">${esc(c.error)}</span>` : "—"}</td>` +
      `</tr>`;
  }).join("");
}

function renderBatchResults(batch) {
  const cases = batch.cases || [];
  const folder = batch.folder || "";
  $("batchResultMeta").textContent = `共 ${batch.total_cases} 个用例（启用 ${batch.enabled_cases}，完成 ${batch.completed_cases}）· 用时 ${formatNumber(batch.elapsed, 2)} s · 输出目录：${folder}`;
  $("batchDownloadXlsx").href = batch.summary_url || "#";
  $("batchDownloadCsv").href = batch.summary_csv_url || "#";

  const warningsBox = $("batchWarnings");
  const warnings = batch.warnings || [];
  if (warnings.length) {
    warningsBox.classList.remove("hidden");
    warningsBox.innerHTML = `<strong>批量测试提示（${warnings.length} 条）</strong><ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
  } else {
    warningsBox.classList.add("hidden");
    warningsBox.innerHTML = "";
  }
  renderBatchCasesTable(batch);

  const metrics = batch.metrics || [];
  const okCases = cases.filter((c) => c.status === "succeeded");
  const baseline = okCases.length ? okCases[0] : null;

  // ---- 指标对比表：值 + 相对基准差值 ----
  const mTable = $("batchMetricsTable");
  const mHead = `<tr><th>case_id</th><th>状态</th>` +
    metrics.map((m) => `<th class="num">${esc(m.label)}${m.unit ? ` (${esc(m.unit)})` : ""}</th>`).join("") +
    `</tr>`;
  mTable.querySelector("thead").innerHTML = mHead;
  mTable.querySelector("tbody").innerHTML = cases.map((c) => {
    const isBaseline = baseline && c.index === baseline.index;
    const cells = metrics.map((m) => {
      const value = c.metrics ? c.metrics[m.key] : null;
      if (c.status !== "succeeded" || value === null || value === undefined || !Number.isFinite(Number(value))) {
        return `<td class="num">—</td>`;
      }
      const num = Number(value);
      let deltaHtml = "";
      if (baseline && !isBaseline && baseline.metrics) {
        const baseVal = baseline.metrics[m.key];
        if (baseVal !== null && baseVal !== undefined && Number.isFinite(Number(baseVal))) {
          const diff = num - Number(baseVal);
          if (Math.abs(diff) > 1e-9) {
            const shown = parseFloat(diff.toPrecision(3));
            const sign = shown > 0 ? "+" : "";
            deltaHtml = `<span class="batch-delta ${diff > 0 ? "pos" : "neg"}" title="相对基准 ${esc(baseline.case_id)} 的变化">${sign}${shown}</span>`;
          }
        }
      }
      return `<td class="num">${esc(formatCell(num))}${isBaseline ? `<span class="batch-base-tag">基准</span>` : ""}${deltaHtml}</td>`;
    }).join("");
    return `<tr class="${isBaseline ? "is-baseline" : ""}">` +
      `<td><code>${esc(c.case_id)}</code></td>` +
      `<td><span class="batch-status ${esc(c.status)}">${esc(batchStatusLabel(c.status))}</span></td>` +
      cells + `</tr>`;
  }).join("");

  // ---- 用例参数表 ----
  const pTable = $("batchParamsTable");
  const paramCols = (batch.columns || []).filter((header) => cases.some((c) => {
    const val = c.values ? c.values[header] : undefined;
    return val !== null && val !== undefined && val !== "";
  }));
  pTable.querySelector("thead").innerHTML = `<tr><th>case_id</th><th>状态</th>` +
    paramCols.map((h) => `<th>${esc(h)}</th>`).join("") + `</tr>`;
  pTable.querySelector("tbody").innerHTML = cases.map((c) => `<tr>` +
    `<td><code>${esc(c.case_id)}</code></td>` +
    `<td><span class="batch-status ${esc(c.status)}">${esc(batchStatusLabel(c.status))}</span></td>` +
    paramCols.map((h) => `<td>${esc(formatBatchValue(c.values ? c.values[h] : null))}</td>`).join("") +
    `</tr>`).join("");

  // ---- 曲线对比 ----
  const select = $("batchCompareCol");
  const options = batch.available_columns || [];
  if (!options.length) {
    select.innerHTML = "";
    $("batchCompareWrap").innerHTML = `<div class="plot-error">没有可对比的数值结果列</div>`;
    $("batchOpenCompare").href = "#";
    return;
  }
  let chosen = state.batch.compareColumn;
  if (!chosen || !options.includes(chosen)) {
    chosen = options[0];
    state.batch.compareColumn = chosen;
  }
  select.innerHTML = options.map((col) => `<option value="${esc(col)}" ${col === chosen ? "selected" : ""}>${esc(col)}</option>`).join("");
  select.onchange = () => {
    state.batch.compareColumn = select.value;
    updateBatchCompareImage(batch.id, select.value);
  };
  updateBatchCompareImage(batch.id, chosen);
}

function updateBatchCompareImage(batchId, column) {
  const wrap = $("batchCompareWrap");
  const url = `/api/batch/${batchId}/compare/${encodeURIComponent(column)}.png?t=${Date.now()}`;
  $("batchOpenCompare").href = url;
  wrap.innerHTML = `<img id="batchCompareImg" alt="批量对比曲线 ${esc(column)}">`;
  const img = $("batchCompareImg");
  img.addEventListener("error", () => {
    wrap.innerHTML = `<div class="plot-error">对比曲线生成失败，该信号可能没有成功用例数据。</div>`;
  });
  img.src = url;
}

async function exitApp() {
  if (!window.confirm("确定停止 pyMILtool 本地服务并退出程序吗？\n未下载的仿真结果仍保存在工作目录 results/gui 下。")) return;
  try {
    await api("/api/shutdown", { method: "POST", body: "{}" });
    showAlert("本地服务已停止，现在可以直接关闭此浏览器标签页。", "info");
    $("exitBtn").disabled = true;
    $("runBtn").disabled = true;
    const badge = $("backendBadge");
    badge.className = "status-pill offline";
    badge.querySelector("span").textContent = "服务已停止";
  } catch (err) {
    showAlert(`退出失败：${err.message}`, "error");
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
