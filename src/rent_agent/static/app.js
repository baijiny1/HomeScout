"use strict";

const $ = (id) => document.getElementById(id);
const editor = $("message");
const workspace = $("workspace");
const threadsPath = "/api/threads";
const threadPath = (id) => `${threadsPath}/${encodeURIComponent(id)}`;
const drafts = new Map();
const views = new Map();
const operations = new Map();
const megabyte = 1024 * 1024;
const names = {
  city: "城市", district: "区域", districts: "区域", max_rent: "最高月租", monthly_rent: "月租",
  room: "租住类型", room_type: "租住类型", deposit: "押付", deposit_months: "押金月数",
  deposit_amount: "押金", payment_months: "支付周期", near_metro: "近地铁", metro_walk_seconds: "步行到地铁",
  metro_walk_meters: "地铁步行距离", commute_seconds: "单程通勤", commute_mode: "交通方式",
  has_elevator: "电梯", has_private_bathroom: "独立卫生间", address: "地址", area_sqm: "面积",
  anchor_text: "位置锚点", departure: "出发时间", elevator: "电梯", private_bathroom: "独立卫生间",
  unsupported: "扩展条件",
};
const modes = { transit: "公共交通", walking: "步行", bicycling: "骑行" };
const groups = { matched: "符合条件", pending: "待核验", rejected: "不符合" };
const decisions = { satisfied: "满足", not_satisfied: "不满足", not_evaluated: "待核验" };
const statuses = {
  ok: "已取得", pending: "待处理", imported: "已导入", complete: "已导入", completed: "已完成", failed: "失败",
  missing: "缺少证据", conflict: "有冲突", expired: "已过期", unavailable: "暂不可用",
  success: "成功", blocked: "受限", timed_out: "超时", not_started: "尚未开始", cancelled: "已停止",
  empty: "无可用记录", partial: "部分完成", extracted: "已提取", registered: "已登记",
  candidate: "待核验", confirmed: "已确认", not_evaluated: "待核验", ready: "可核验", needs_user: "需要补充",
  stated: "资料说明", unclear: "待确认", corrected: "用户更正",
  unsupported: "不支持", skipped: "已跳过", source_failed: "来源失败", page_limit: "达到翻页上限",
  target_met: "已达到采样目标", target_reached: "已达到采样目标", exhausted: "已采完当前范围", deadline: "达到采集时限",
};
const platforms = {
  lianjia: "链家", beike: "贝壳", "58": "58同城", "5i5j": "我爱我家",
  anjuke: "安居客", ziroom: "自如", user: "用户提供", user_provided: "用户提供",
};
let history = [];
let selected = null;
let loading = true;
let requestNumber = 0;
let historyNumber = 0;
let polling = false;
let actionError = "";
let renderedResults = { id: undefined, signature: undefined };

function el(tag, className = "", content = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== "") node.textContent = String(content);
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

async function api(path, method = "GET", body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const error = new Error(typeof data?.detail === "string" ? data.detail : "暂时无法连接 HomeScout。请确认服务正在运行后重试。");
    error.status = response.status;
    throw error;
  }
  return data;
}

function draft(id = selected) {
  if (!drafts.has(id)) drafts.set(id, { text: "", attachments: [] });
  return drafts.get(id);
}

function covers(value) {
  return value != null && value !== "" && value !== "unknown" && (!Array.isArray(value) || value.length > 0);
}

function money(amount) {
  return typeof amount === "number" && amount > 0 ? amount.toLocaleString("zh-CN") : null;
}

function duration(value) {
  const rest = Math.round(value) % 60;
  const minutes = Math.floor(Math.round(value) / 60);
  return `${minutes ? `${minutes} 分钟` : ""}${rest || !minutes ? `${rest} 秒` : ""}`;
}

function display(key, value) {
  if (!covers(value)) return "待核验";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (["has_elevator", "has_private_bathroom", "elevator", "private_bathroom"].includes(key)) {
    if (value === "yes") return "有";
    if (value === "no") return "无";
  }
  if (key === "near_metro" && value === "requested") return "希望靠近地铁";
  if (Array.isArray(value)) return value.join("、");
  if (key.endsWith("_seconds") && typeof value === "number") return duration(value);
  if (key.endsWith("_meters") && typeof value === "number") return `${value} 米`;
  if (["max_rent", "monthly_rent", "deposit_amount"].includes(key)) return `${Number(value).toLocaleString("zh-CN")} 元`;
  if (["deposit_months", "payment_months"].includes(key)) return `${value} 个月`;
  if (key === "area_sqm") return `${value} ㎡`;
  if (key === "commute_mode") return modes[value] || value;
  if (key === "departure") return value.replace("T", " ");
  if (key === "deposit") return { yfy1: "押一付一", yfy3: "押一付三", yfy2_1: "押二付一", none: "免押" }[value] || value;
  return String(value);
}

function safeLink(raw, label) {
  let url;
  try { url = new URL(raw); } catch { return null; }
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) return null;
  const link = el("a", "", label);
  link.href = url.href;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function inline(container, text) {
  const pattern = /\[([^\]\n]+)\]\((https?:\/\/[^)\s]+)\)|\*\*([^*\n]+)\*\*/g;
  let end = 0;
  for (const match of text.matchAll(pattern)) {
    container.append(text.slice(end, match.index));
    container.append(match[3] ? el("strong", "", match[3]) : safeLink(match[2], match[1]) || match[0]);
    end = match.index + match[0].length;
  }
  container.append(text.slice(end));
}

function formattedMessage(text) {
  const block = el("div", "message-format");
  const lines = text.split(/\r?\n/);
  const rowCells = (line) => line.trim().replace(/^\||\|$/g, "").split("|").map((cell) => cell.trim());
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) { index += 1; continue; }
    if (/^\s*\|/.test(line) && /^\s*\|[\s:|\-]+$/.test(lines[index + 1] || "")) {
      const scroll = el("div", "table-scroll");
      const table = el("table");
      const head = table.createTHead().insertRow();
      for (const value of rowCells(line)) {
        const cell = el("th");
        cell.scope = "col";
        inline(cell, value);
        head.append(cell);
      }
      const body = table.createTBody();
      index += 2;
      while (index < lines.length && /^\s*\|/.test(lines[index])) {
        const row = body.insertRow();
        for (const value of rowCells(lines[index])) inline(row.insertCell(), value);
        index += 1;
      }
      scroll.append(table);
      block.append(scroll);
      continue;
    }
    if (/^\s*[-*] /.test(line)) {
      const list = el("ul");
      while (index < lines.length && /^\s*[-*] /.test(lines[index])) {
        const item = el("li");
        inline(item, lines[index].replace(/^\s*[-*] /, ""));
        while (index + 1 < lines.length && /^\s{2,}\S/.test(lines[index + 1])) {
          index += 1;
          item.append(el("br"));
          inline(item, lines[index].trim());
        }
        list.append(item);
        index += 1;
      }
      block.append(list);
      continue;
    }
    const paragraph = el("p");
    inline(paragraph, line);
    block.append(paragraph);
    index += 1;
  }
  return block;
}

function renderMessages(view, operation, scrollDown) {
  const messages = [...(view?.messages || [])];
  if (operation?.kind === "send" && !operation.confirmed && operation.dispatched) {
    messages.push({ role: "user", text: operation.text, files: operation.names, status: "running" });
  }
  $("welcome").hidden = messages.length > 0;
  const container = $("messages");
  const scroller = $("chat-scroll");
  const nearBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 85;
  const fragment = document.createDocumentFragment();
  for (const message of messages) {
    const user = message.role === "user";
    const row = el("article", `message ${user ? "user" : "assistant"}`);
    row.dataset.status = message.status;
    row.setAttribute("aria-label", user ? "你" : "HomeScout");
    if (!user) {
      const avatar = el("span", "assistant-avatar");
      avatar.append(icon("home"));
      row.append(avatar);
    }
    const body = el("div", "message-body");
    if (!user) body.append(el("span", "message-label", "HomeScout"));
    if (message.text) {
      const plain = user || ["cancelled", "failed"].includes(message.status);
      body.append(plain ? el("p", "message-text", message.text) : formattedMessage(message.text));
    }
    if (message.files?.length) {
      const list = el("ul", "message-files");
      for (const filename of message.files) {
        const item = el("li");
        item.append(icon("image"), filename);
        list.append(item);
      }
      body.append(list);
    }
    row.append(body);
    fragment.append(row);
  }
  if (view?.running || operation?.dispatched) {
    const pending = el("div", "message assistant pending");
    const avatar = el("span", "assistant-avatar");
    const body = el("div", "message-body");
    avatar.append(icon("home"));
    body.append(el("span", "message-label", "HomeScout"));
    body.append(el("p", "message-text", operation?.stopRequested ? "正在停止本轮…" : "正在处理你的需求…"));
    pending.append(avatar, body);
    fragment.append(pending);
  }
  container.replaceChildren(fragment);
  if (scrollDown || nearBottom) scroller.scrollTop = scroller.scrollHeight;
}

function resultSection(title) {
  const section = el("section", "result-section");
  section.append(el("h3", "", title));
  return section;
}

function facts(entries) {
  const list = el("dl", "facts");
  for (const [label, value] of entries) list.append(el("dt", "", label), el("dd", "", value));
  return list;
}

function resultList(items) {
  const list = el("ul", "result-list");
  for (const item of items) list.append(el("li", "", item));
  return list;
}

function requirements(info) {
  const directKeys = ["city", "district", "districts", "max_rent", "room", "deposit", "anchor_text", "departure"];
  const rows = directKeys.filter((key) => covers(info[key])).map((key) => [names[key], display(key, info[key])]);
  for (const condition of info.conditions || []) {
    const preference = condition.strength === "preference" ? "（偏好）" : "";
    const bound = condition.operator === "lte" && condition.key !== "max_rent" ? "至多 " : "";
    rows.push([`${names[condition.key] || condition.key}${preference}`, `${bound}${display(condition.key, condition.value)}`]);
  }
  for (const rule of info.unsupported || []) {
    const value = rule.label || rule.text || rule.quote || rule.key;
    if (value) rows.push(["待核验条件", value]);
  }
  return rows;
}

function evidenceLines(item, importSources) {
  const items = [];
  for (const decision of item.evaluation?.decisions || []) {
    const actual = covers(decision.actual) ? ` · ${display(decision.key, decision.actual)}` : "";
    const reason = decision.reason ? ` · ${decision.reason}` : "";
    const label = decision.key === "unsupported" ? decision.expected : names[decision.key];
    items.push(`${label || decision.key} · ${decisions[decision.state] || "待核验"}${actual}${reason}`);
  }
  for (const [key, evidence] of Object.entries(item.evidence || {})) {
    const fragments = [names[key] || key];
    if (covers(evidence.value)) fragments.push(display(key, evidence.value));
    if (evidence.status) fragments.push(statuses[evidence.status] || evidence.status);
    const tracked = importSources[evidence.source_ref];
    const source = evidence.filename || evidence.source || (tracked ? (tracked.filename || "用户文字") : "");
    if (source) fragments.push(source);
    const raw = evidence.quote || evidence.raw || evidence.excerpt;
    if (raw) fragments.push(raw);
    items.push(fragments.join(" · "));
  }
  for (const key of ["deposit_months", "deposit_amount", "payment_months"]) {
    const value = item.attributes?.[key];
    if (covers(value) && !item.attributes.conflicts?.includes(key) && !(key in (item.evidence || {}))) {
      items.push(`${names[key]} · ${display(key, value)}`);
    }
  }
  return items;
}

function candidateCard(item, fallbackGroup, commute, imported, importSources, expanded) {
  const card = el("article", "candidate");
  const head = el("div", "candidate-title");
  head.append(el("h4", "", item.title || "待确认房源"));
  const group = item.evaluation?.group || fallbackGroup;
  if (group && groups[group]) head.append(el("span", `badge ${group}`, groups[group]));
  card.append(head);
  const rent = money(item.monthly_rent);
  const amount = el("p", "candidate-rent", rent || "月租待核验");
  if (rent) amount.append(el("small", "", " 元 / 月"));
  card.append(amount);
  const source = platforms[item.source_platform] || (imported ? "用户提供" : item.source_platform);
  const areaRoom = item.area_room?.replace(/unknown(?:㎡)?/g, "待核验");
  const properties = [item.district, areaRoom || [covers(item.room_type) ? item.room_type : "租住类型待核验", covers(item.area_sqm) ? display("area_sqm", item.area_sqm) : "面积待核验"].join(" · "), source].filter(covers);
  if (properties.length) card.append(el("p", "result-note", properties.join(" · ")));
  if (covers(item.address)) card.append(el("p", "result-note", `地址 ${item.address}`));
  if (item.reason) card.append(el("p", "result-note", item.reason));
  const route = item.route;
  const fresh = (evidence) => evidence?.status === "ok" && evidence.expires_at * 1000 > Date.now();
  if (!commute && fresh(route) && covers(route.duration_seconds)) {
    const parts = [modes[route.mode] || "通勤", duration(route.duration_seconds), "地图估算"];
    if (route.includes_taxi) parts.push("包含打车段");
    if (route.summary) parts.push(route.summary);
    card.append(el("p", "result-note", parts.join(" · ")));
  } else if (!commute && item.route_gap?.message) {
    card.append(el("p", "result-note", `通勤待核验 · ${item.route_gap.message}`));
  } else if (!commute && route) {
    const reason = route.message || (route.status === "ok" ? "路线证据已过期" : statuses[route.status]);
    if (reason) card.append(el("p", "result-note", `通勤待核验 · ${reason}`));
  }
  const transit = item.transit;
  if (fresh(transit) && fresh(transit.station) && transit.station.name) {
    const parts = [transit.station.name, transit.station.precision === "entrance" ? "地铁入口" : "地铁站参考位置"];
    if (covers(transit.walking_seconds)) parts.push(`步行约 ${duration(transit.walking_seconds)}`);
    if (covers(transit.walking_meters)) parts.push(`${transit.walking_meters} 米`);
    card.append(el("p", "result-note", parts.join(" · ")));
  }
  if (commute) {
    card.append(el("p", "result-note", `双人单程通勤 · 地图估算 · ${commute.origin || "起点待确认"}`));
    for (const [person, row] of Object.entries(commute.people || {})) {
      const routeLine = el("div", "route-row");
      const label = [person, row.destination || "终点待确认", modes[row.mode] || "方式待确认"];
      routeLine.append(el("strong", "", label.join(" · ")));
      const value = covers(row.duration_seconds) ? `约 ${duration(row.duration_seconds)}` : "耗时待核验";
      const limit = covers(row.limit_seconds) ? `上限 ${duration(row.limit_seconds)}` : "上限待确认";
      routeLine.append(el("p", "result-note", [value, limit, row.reason].filter(Boolean).join(" · ")));
      if (row.summary) routeLine.append(el("p", "result-note", row.summary));
      card.append(routeLine);
    }
  }
  const link = safeLink(item.source_url, "查看房源来源");
  if (link) {
    link.className = "source-link";
    link.append(icon("external"));
    card.append(link);
  }
  const audit = evidenceLines(item, importSources);
  if (audit.length) {
    const detail = el("details", "result-details");
    detail.dataset.candidate = item.listing_id;
    detail.open = expanded.has(String(item.listing_id));
    detail.append(el("summary", "", "查看核验依据"), resultList(audit));
    card.append(detail);
  }
  return card;
}

function renderResults(result) {
  const box = $("results-content");
  const signature = JSON.stringify(result);
  if (renderedResults.id === selected && renderedResults.signature === signature) return;
  const expanded = new Set(renderedResults.id === selected
    ? [...box.querySelectorAll("details[open]")].map((detail) => detail.dataset.candidate) : []);
  renderedResults = { id: selected, signature };
  const requirementsRows = requirements({ ...result?.pending, ...result?.requirements });
  const sections = [];
  const imported = Array.isArray(result?.items);
  const byCategory = imported ? [["用户提供的房源", result.items, ""]] : [
    ["房源对比", result?.comparison || [], ""],
    ["符合条件", result?.recommendations || [], "matched"],
    ["待核验房源", result?.pending_candidates || [], "pending"],
    ["不符合条件", result?.rejected_candidates || [], "rejected"],
  ];
  const count = new Set(byCategory.flatMap(([, items]) => items.map((item) => item.listing_id))).size;
  const countBadge = $("result-count");
  countBadge.hidden = count === 0;
  countBadge.textContent = `${count} 套`;
  $("results-view").lastChild.textContent = count ? `结果 · ${count}` : "结果";
  const missing = result?.missing_fields || [];
  if (requirementsRows.length || missing.length) {
    const section = resultSection("当前需求");
    if (requirementsRows.length) section.append(facts(requirementsRows));
    if (missing.length) section.append(el("p", "result-note", `待补充 · ${missing.join("、")}`));
    sections.push(section);
  }
  if (result?.message) {
    const section = resultSection("核验进展");
    section.append(el("p", "result-note result-box", result.message));
    sections.push(section);
  }
  if (result?.sample_requires_search) {
    const section = resultSection("采样范围");
    section.append(el("p", "result-note result-box", "现有样本按之前的条件采集。如需覆盖更新后的范围，请在对话中发起补查。"));
    sections.push(section);
  }
  const commutes = new Map((result?.commute_results || []).map((row) => [row.candidate_id, row]));
  const importSources = result?.task?.import_sources || {};
  for (const [label, items, group] of byCategory) {
    if (!items.length) continue;
    const section = resultSection(label);
    for (const item of items) section.append(candidateCard(item, group, commutes.get(item.listing_id), imported, importSources, expanded));
    sections.push(section);
  }
  const imports = Object.values(importSources);
  if (imports.length) {
    const section = resultSection("资料处理记录");
    const rows = imports.map((source) => [source.filename || "对话文字", statuses[source.status] || source.status, source.message].filter(Boolean).join(" · "));
    section.append(resultList(rows));
    sections.push(section);
  }
  const nextSteps = [...new Set((result?.task?.next_actions || [])
    .filter((action) => action.reason && action.status === "needs_user")
    .map((action) => action.reason))];
  if (nextSteps.length) {
    const section = resultSection("待补充或核验");
    section.append(resultList(nextSteps));
    sections.push(section);
  }
  const sourceLabel = (source) => [source.label || platforms[source.platform] || source.platform,
    statuses[source.status] || source.status, source.detail || source.reason || source.message].filter(Boolean).join(" · ");
  const sourceRows = (result?.sources || []).map(sourceLabel);
  const coverage = result?.task?.coverage || [];
  for (const row of coverage) {
    const area = [row.city, row.district].filter(Boolean).join(" ");
    if (row.sources?.length) for (const source of row.sources) sourceRows.push([area, sourceLabel(source)].filter(Boolean).join(" · "));
    else sourceRows.push([area, statuses[row.stop_reason]].filter(Boolean).join(" · "));
  }
  if (sourceRows.some(Boolean) || result?.captured_at) {
    const section = resultSection("采样与来源");
    if (result.captured_at) {
      const date = new Date(result.captured_at);
      if (!Number.isNaN(date.getTime())) section.append(el("p", "result-note", `采集时间 · ${date.toLocaleString("zh-CN")}`));
    }
    if (sourceRows.some(Boolean)) section.append(resultList(sourceRows.filter(Boolean)));
    sections.push(section);
  }
  const meaningful = sections.length > 0 || (result?.revision || 0) > 0;
  if (!count) {
    const copy = {
      needs_clarification: ["等待补充条件", "在对话中补充所需信息后，可继续查找或比较房源。"],
      needs_search: ["还没有采集到房源", "搜索完成后，这里会显示符合条件的房源及待核实的信息。"],
      needs_import: ["还没有可比较的房源", "发送房源文字或截图后，这里会显示提取结果。"],
      empty: ["本次采样暂无符合条件的房源", "可以在对话中调整条件或扩大采样范围。"],
      unavailable: ["本次来源暂不可用", "稍后可以在对话中发起补查。"],
    };
    const initial = ["等你开始找房", "搜索房源或上传截图后，这里会汇总房源和待核验的信息。"];
    const [title, description] = (meaningful && copy[result?.status]) || initial;
    const blank = el("div", "results-empty");
    const marking = el("span", "results-mark");
    marking.append(icon("search"));
    blank.append(marking, el("h3", "", title), el("p", "", description));
    sections.unshift(blank);
  }
  if (meaningful && result?.limitations?.length) {
    const section = resultSection("结果说明");
    section.append(resultList(result.limitations));
    sections.push(section);
  }
  box.replaceChildren(...sections);
}

function renderHistory() {
  const list = $("thread-list");
  if (!history.length) {
    list.replaceChildren(el("p", "history-empty", loading ? "正在加载…" : "暂无会话"));
    return;
  }
  const buttons = history.map((thread) => {
    const button = el("button", "thread-button");
    button.type = "button";
    button.title = thread.title;
    button.setAttribute("aria-current", String(thread.id === selected));
    button.append(icon("chat"), el("span", "", thread.title));
    button.addEventListener("click", () => openThread(thread.id));
    return button;
  });
  list.replaceChildren(...buttons);
}

function renderAttachments(disabled) {
  const container = $("attachments");
  const currentDraft = draft();
  const cards = currentDraft.attachments.map((attachment) => {
    const card = el("div", "attachment");
    const image = el("img");
    image.src = attachment.preview;
    image.alt = "";
    const filename = el("span", "", attachment.file.name);
    filename.title = attachment.file.name;
    const remove = el("button", "icon-button");
    remove.type = "button";
    remove.disabled = disabled;
    remove.setAttribute("aria-label", `移除 ${attachment.file.name}`);
    remove.append(icon("close"));
    remove.addEventListener("click", () => {
      URL.revokeObjectURL(attachment.preview);
      currentDraft.attachments = currentDraft.attachments.filter((item) => item !== attachment);
      actionError = "";
      renderControls();
    });
    card.append(image, filename, remove);
    return card;
  });
  container.hidden = cards.length === 0;
  container.replaceChildren(...cards);
}

function renderControls(refreshAttachments = true) {
  const view = views.get(selected);
  const operation = operations.get(selected);
  const isRunning = Boolean(view?.running || operation);
  const disabled = loading || isRunning;
  const input = draft();
  $("new-thread").disabled = loading;
  editor.disabled = disabled;
  $("attach-button").disabled = disabled;
  $("send-button").disabled = disabled || (!input.text.trim() && !input.attachments.length);
  $("stop-button").hidden = !isRunning;
  $("stop-button").disabled = !view?.running && !operation?.dispatched || Boolean(operation?.stopRequested);
  $("retry-button").hidden = !view?.can_retry || isRunning;
  const status = $("turn-status");
  status.hidden = !disabled;
  const statusCopy = loading ? "正在加载" : operation?.stopRequested ? "正在停止" : !operation || operation.dispatched ? "正在处理" : "准备发送";
  if (status.textContent !== statusCopy) status.textContent = statusCopy;
  const error = $("action-error");
  error.hidden = !actionError;
  error.textContent = actionError;
  if (refreshAttachments) renderAttachments(disabled);
}

function render(scrollDown = false) {
  const view = views.get(selected);
  const thread = history.find((item) => item.id === selected);
  $("thread-title").textContent = view?.title || thread?.title || "找房对话";
  if (editor.value !== draft().text) editor.value = draft().text;
  renderHistory();
  renderMessages(view, operations.get(selected), scrollDown);
  renderResults(view?.results);
  renderControls();
}

function showPane(pane) {
  workspace.dataset.pane = pane;
  $("chat-view").setAttribute("aria-pressed", String(pane === "chat"));
  $("results-view").setAttribute("aria-pressed", String(pane === "results"));
}

function showHistory(open, focus = true) {
  $("history").classList.toggle("drawer-open", open);
  $("drawer-overlay").hidden = !open;
  $("open-history").setAttribute("aria-expanded", String(open));
  if (focus) $(open ? "close-history" : "open-history").focus();
}

function rememberThread(id) {
  try {
    if (id) localStorage.setItem("homescout.thread", id);
    else localStorage.removeItem("homescout.thread");
  } catch { /* Conversation loading also works without local storage. */ }
}

async function refreshHistory() {
  const version = ++historyNumber;
  const data = await api(threadsPath);
  if (version === historyNumber) {
    history = data.threads;
    renderHistory();
  }
}

async function openThread(id, closeDrawer = true) {
  if (closeDrawer) showHistory(false, false);
  showPane("chat");
  if (selected === id && views.has(id) && !loading) return;
  const version = ++requestNumber;
  selected = id;
  rememberThread(id);
  loading = !views.has(id);
  actionError = "";
  render(true);
  try {
    const view = await api(threadPath(id));
    if (version === requestNumber && !operations.has(id)) views.set(id, view);
  } catch (error) {
    if (version === requestNumber) actionError = error.message;
  } finally {
    if (version === requestNumber) {
      loading = false;
      render(true);
    }
  }
}

async function makeThread(moveDraft = false) {
  const version = ++requestNumber;
  const original = selected;
  loading = true;
  actionError = "";
  renderControls();
  try {
    const thread = await api(threadsPath, "POST");
    history.unshift(thread);
    views.set(thread.id, { ...thread, messages: [], running: false, can_retry: false });
    if (version !== requestNumber) {
      renderHistory();
      return null;
    }
    if (moveDraft) {
      drafts.set(thread.id, draft(original));
      drafts.delete(original);
    }
    selected = thread.id;
    rememberThread(selected);
    showHistory(false, false);
    showPane("chat");
    return thread.id;
  } catch (error) {
    if (version === requestNumber) actionError = error.message;
    return null;
  } finally {
    if (version === requestNumber) {
      loading = false;
      render(true);
    }
  }
}

function addFiles(files) {
  const attachments = draft().attachments;
  const errors = [];
  const maxFiles = 10;
  let total = attachments.reduce((size, item) => size + item.file.size, 0);
  for (const file of files) {
    if (attachments.length >= maxFiles) {
      errors.push("一轮最多 10 张截图。");
      break;
    }
    if ((file.type && !["image/jpeg", "image/png", "image/webp"].includes(file.type)) ||
        (!file.type && !/\.(?:jpe?g|png|webp)$/i.test(file.name))) {
      errors.push(`${file.name} · 请使用 PNG、JPEG 或 WebP。`);
      continue;
    }
    if (file.size === 0 || file.size > 8 * megabyte) {
      errors.push(`${file.name} · 请使用有效图片，单张最多 8 MB。`);
      continue;
    }
    if (total + file.size > 20 * megabyte) {
      errors.push(`${file.name} · 一轮截图合计最多 20 MB。`);
      continue;
    }
    if (file.name.length > 140 || /[\x00-\x1f/\\:*?"<>|]|[ .]$/.test(file.name) || /^(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)/i.test(file.name)) {
      errors.push(`${file.name} · 请更换文件名后上传。`);
      continue;
    }
    if (attachments.some((item) => item.file.name.toLowerCase() === file.name.toLowerCase())) {
      errors.push(`${file.name} · 文件名重复。`);
      continue;
    }
    attachments.push({ file, preview: URL.createObjectURL(file) });
    total += file.size;
  }
  actionError = errors.join(" ");
  renderControls();
}

function encode(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({ name: file.name, data: reader.result.split(",", 2)[1] });
    reader.onerror = () => reject(new Error(`无法读取 ${file.name}。请重新选择文件。`));
    reader.readAsDataURL(file);
  });
}

function clearSentDraft(id, operation) {
  if (operation.kind !== "send" || operation.confirmed) return;
  operation.confirmed = true;
  const input = draft(id);
  for (const item of input.attachments) URL.revokeObjectURL(item.preview);
  drafts.delete(id);
}

function isPersistedTurn(view, operation) {
  const last = view.messages.findLast((row) => row.role === "user");
  if (operation.kind === "send") return Boolean(last && last.id !== operation.previousUser);
  const assistant = view.messages.findLast((row) => row.role === "assistant");
  return view.running || assistant?.id !== operation.previousAssistant;
}

async function send(text, attachments) {
  let id = selected;
  if (!id) id = await makeThread(true);
  if (!id) return;
  return runTurn(id, "send", text, attachments);
}

async function runTurn(id, kind, text = "", attachments = []) {
  const messages = views.get(id)?.messages || [];
  const operation = {
    kind, text, names: attachments.map((item) => item.file.name), dispatched: false,
    previousUser: messages.findLast((row) => row.role === "user")?.id,
    previousAssistant: messages.findLast((row) => row.role === "assistant")?.id,
  };
  operations.set(id, operation);
  actionError = "";
  renderControls();
  try {
    const body = kind === "send" ? { text, files: await Promise.all(attachments.map((item) => encode(item.file))) } : undefined;
    operation.dispatched = true;
    if (selected === id) render(true);
    const view = await api(`${threadPath(id)}/${kind === "send" ? "messages" : "retry"}`, "POST", body);
    if (operations.get(id) === operation) {
      clearSentDraft(id, operation);
      views.set(id, view);
    }
  } catch (error) {
    if (operation.dispatched && !error.status && operations.get(id) === operation) {
      try {
        const view = await api(threadPath(id));
        if (isPersistedTurn(view, operation)) {
          clearSentDraft(id, operation);
          views.set(id, view);
        }
      } catch { /* Keep the draft available if the message could not be confirmed. */ }
    }
    if (operations.get(id) === operation && selected === id && !operation.confirmed) actionError = error.message;
  } finally {
    if (operations.get(id) === operation) operations.delete(id);
    if (selected === id) render();
    void refreshHistory().catch(() => {});
  }
}

async function submitStop(id, operation) {
  if (operation.stopping) return;
  operation.stopping = true;
  try {
    const view = await api(`${threadPath(id)}/stop`, "POST");
    if (operations.get(id) === operation && !view.running) {
      clearSentDraft(id, operation);
      views.set(id, view);
      operations.delete(id);
    }
  } catch (error) {
    if (operations.get(id) === operation) {
      if (selected === id) actionError = error.message;
      if (operation.kind === "observed") operations.delete(id);
    }
    operation.stopRequested = false;
  } finally {
    operation.stopping = false;
    if (id === selected) render();
    void refreshHistory().catch(() => {});
  }
}

async function reconcile(id) {
  const operation = operations.get(id);
  if (operation && !operation.dispatched) return;
  const view = await api(threadPath(id));
  if (operations.get(id) !== operation) return;
  if (operation) {
    if (operation.kind !== "observed" && !isPersistedTurn(view, operation)) return;
    if (operation.stopping) return;
    clearSentDraft(id, operation);
    if (!view.running) operations.delete(id);
  }
  views.set(id, view);
  if (selected === id) render();
  if (operation?.stopRequested && view.running) await submitStop(id, operation);
}

async function poll() {
  if (polling) return;
  const running = [...views].filter(([, view]) => view.running).map(([id]) => id);
  const ids = new Set([...operations.keys(), ...running]);
  if (!ids.size) return;
  polling = true;
  await Promise.allSettled([...ids].map(reconcile));
  polling = false;
}

async function initialize() {
  render();
  try {
    await refreshHistory();
    let saved;
    try { saved = localStorage.getItem("homescout.thread"); } catch { /* Continue with latest conversation. */ }
    const last = history.find((thread) => thread.id === saved) || history[0];
    if (last) await openThread(last.id, false);
  } catch (error) {
    actionError = error.message;
  } finally {
    loading = false;
    render();
  }
}

$("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  if ($("send-button").disabled) return;
  const input = draft();
  void send(input.text.trim(), [...input.attachments]);
});

editor.addEventListener("input", () => {
  draft().text = editor.value;
  actionError = "";
  renderControls(false);
});

editor.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229 &&
      window.matchMedia("(pointer: fine)").matches) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});

$("attach-button").addEventListener("click", () => $("file-input").click());
$("file-input").addEventListener("change", (event) => {
  if (!$("attach-button").disabled) addFiles(event.target.files);
  event.target.value = "";
});
$("new-thread").addEventListener("click", async () => {
  const id = await makeThread();
  if (id) editor.focus();
});
$("retry-button").addEventListener("click", () => {
  if (selected && views.get(selected)?.can_retry && !operations.has(selected)) void runTurn(selected, "retry");
});
$("stop-button").addEventListener("click", () => {
  const id = selected;
  if (!id || $("stop-button").disabled) return;
  let operation = operations.get(id);
  if (!operation) {
    operation = { kind: "observed", dispatched: true };
    operations.set(id, operation);
  }
  operation.stopRequested = true;
  render();
  if (views.get(id)?.running) void submitStop(id, operation);
  else void poll();
});
$("chat-view").addEventListener("click", () => showPane("chat"));
$("results-view").addEventListener("click", () => showPane("results"));
$("open-history").addEventListener("click", () => showHistory(true));
$("close-history").addEventListener("click", () => showHistory(false));
$("drawer-overlay").addEventListener("click", () => showHistory(false));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && $("history").classList.contains("drawer-open")) showHistory(false);
});

for (const button of document.querySelectorAll(".prompt-card")) {
  button.addEventListener("click", () => {
    if (editor.disabled) return;
    draft().text = button.dataset.prompt;
    editor.value = draft().text;
    actionError = "";
    renderControls(false);
    editor.focus();
    if (button.dataset.attach) $("file-input").click();
  });
}

void initialize();
window.setInterval(poll, 1100);
