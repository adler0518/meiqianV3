// 预约页面脚本：固定 3 参 [action, rule, pick]；不发起任何网络请求。
const [action, rule, pick] = arguments;
const clean = text => String(text || "").replace(/\s+/g, " ").trim();
const isOwned = el => !!(el && el.closest && el.closest("#usvisa-v3-banner,#usvisa-v3-style,.usvisa-v3-own"));
const all = (selector, root = document) => [...root.querySelectorAll(selector)].filter(el => !isOwned(el));
const shown = el => !isOwned(el) && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";
const enabled = el => shown(el) && !el.matches(":disabled,[aria-disabled=true]") && !el.closest(".ui-state-disabled,[aria-disabled=true]");
const here = location;
const officialHost = ["www.usvisascheduling.com", "usvisascheduling.com"];
const httpsOk = here.protocol === "https:" && officialHost.includes(here.host);
const testOk = !!(rule && rule.test_origin && rule.test_origin === location.origin && location.hostname === "127.0.0.1");
if (!httpsOk && !testOk) return {kind: "access"};
const norm = value => clean(value).replace(/[（]/g, "(").replace(/[）]/g, ")").toUpperCase();
const compact = value => norm(value).replace(/\s+/g, "");

function applyHighlight() {
  const oldBanner = document.getElementById("usvisa-v3-banner");
  const oldStyle = document.getElementById("usvisa-v3-style");
  for (const el of [...document.querySelectorAll(".usvisa-v3-hit")]) el.classList.remove("usvisa-v3-hit");
  const hl = rule && rule.highlight;
  if (!hl) {
    if (oldBanner) oldBanner.remove();
    if (oldStyle) oldStyle.remove();
    return;
  }
  if (!oldStyle) {
    const style = document.createElement("style");
    style.id = "usvisa-v3-style";
    style.textContent = [
      "#usvisa-v3-banner{position:fixed;left:0;right:0;top:0;z-index:2147483647;padding:8px 12px;font:14px/1.4 sans-serif;",
      "color:#fff;background:#14532d;text-align:center;pointer-events:none;white-space:pre-wrap}",
      "#usvisa-v3-banner.usvisa-v3-kind-submitting{background:#1d4ed8}",
      "#usvisa-v3-banner.usvisa-v3-kind-paused{background:#b45309}",
      "#usvisa-v3-banner.usvisa-v3-kind-hit{background:#15803d}",
      ".usvisa-v3-hit{outline:3px solid #f59e0b !important;outline-offset:2px !important}"
    ].join("");
    (document.head || document.documentElement).appendChild(style);
  }
  let banner = oldBanner;
  if (!banner) {
    banner = document.createElement("div");
    banner.id = "usvisa-v3-banner";
    banner.setAttribute("role", "status");
    (document.body || document.documentElement).appendChild(banner);
  }
  banner.className = "usvisa-v3-own usvisa-v3-kind-" + clean(hl.kind || "hit");
  banner.style.pointerEvents = "none";
  const text = clean(hl.text || "");
  if (banner.textContent !== text) banner.textContent = text;
}
applyHighlight();

const bannerText = (() => {
  const b = document.getElementById("usvisa-v3-banner");
  return b && b.innerText ? String(b.innerText) : "";
})();
const bodyText = (() => {
  const raw = document.body ? String(document.body.innerText || "") : "";
  return bannerText ? raw.replace(bannerText, "") : raw;
})();
const lines = bodyText.split(/\n+/).map(clean).filter(Boolean);
const title = clean(document.querySelector("h1")?.innerText).replace(/[:：]$/, "");

const planned = (rule && rule.route) || "auto";
const verifiedRoute = !!(rule && rule.route_verified === true && (planned === "interview" || planned === "waiver"));
const waiverConfirmation = /^(?:免面(?:谈|签|试)(?:递交|预约)?确认(?:单|信|函)?|Interview Waiver (?:Appointment |Document Submission )?Confirmation(?: Letter)?|Document Drop[- ]off Confirmation)$/i;
const interviewConfirmation = /^(?:面签确认(?:单|信|函)?|面谈(?:预约)?确认(?:单|信|函)?|Interview Appointment Confirmation)$/i;
const genericConfirmation = /^(?:预约确认(?:单|信|函)?|Appointment Confirmation)$/i;
const qualifiedCalendar = /^(?:免面(?:谈|签|试)(?:递交)?预约|预约递交材料|Interview Waiver(?: Appointment)?|Document Drop[- ]off Appointment|Schedule (?:Document Drop[- ]off|Interview Waiver)(?: Appointment)?)$/i;
const genericCalendar = /^(?:申请人安排\s*(?:OFC\s*)?预约|安排预约|(?:Applicant )?Schedule (?:OFC )?Appointment)$/i;
const interviewCalendar = /^(?:安排面签|安排面谈|面谈预约|Schedule (?:an Interview|Interview Appointment|Consular Appointment))$/i;
const paymentTitle = /^(?:付款单|付款选项|支付选项|支付签证费|缴费单|Payment Slip|(?:Single\/Family )?Payment Options|Payment Details)$/i;
const confirmTextRe = /确认单|确认预约|确认信|Appointment Confirmation|Print Confirmation|Confirmation Letter/i;
const cancelRe = /^(?:(?:预约状态|Status)\s*[:：]?\s*)?(?:已取消|预约已取消|取消成功|Appointment Cancelled|Cancelled|Canceled)$/i;
const successStatusRe = /^(?:已确认|已预约|预约成功|已安排|confirmed|booked|scheduled)$/i;

function postAliases() {
  const raw = (rule && Array.isArray(rule.post_aliases) && rule.post_aliases.length) ? rule.post_aliases : [];
  const list = [];
  for (const item of raw) {
    if (!item || !item.post) continue;
    const zh = clean(item.post);
    const en = clean(item.post_en || "");
    const forms = [zh, en, en ? en + "(" + zh + ")" : "", zh ? zh + "(" + en + ")" : ""].filter(Boolean).map(compact);
    list.push({post: zh, forms});
  }
  return list;
}
const aliases = postAliases();
const knownPosts = [...new Set(aliases.map(a => a.post).concat((rule && rule.post) ? [rule.post] : []))];
function canonicalPost(value) {
  const c = compact(value);
  if (!c) return "";
  for (const alias of aliases) {
    if (alias.forms.some(f => f === c)) return alias.post;
  }
  if (rule && rule.post) {
    const zh = compact(rule.post);
    const en = compact(rule.post_en || "");
    if (c === zh || (en && (c === en || c === en + "(" + zh + ")" || c === zh + "(" + en + ")"))) return rule.post;
  }
  return "";
}
function listCanonical(value) {
  const c = compact(value);
  if (!c) return "";
  for (const alias of aliases) {
    if (alias.forms.some(f => f === c)) return alias.post;
  }
  if (rule && rule.post) {
    const zh = compact(rule.post);
    const en = compact(rule.post_en || "");
    if (c === zh || (en && (c === en || c === en + "(" + zh + ")" || c === zh + "(" + en + ")"))) return rule.post;
  }
  for (const item of (rule && rule.posts) || []) {
    const cp = compact(item);
    if (c === cp) return item;
  }
  return "";
}
function routeIssue(observed) {
  if (observed && planned !== "auto" && planned !== observed) return {kind: "route_mismatch", route: observed};
  if (!observed && planned !== "auto" && !verifiedRoute) return {kind: "route_unverified"};
  return null;
}

function fields(label) {
  const output = [];
  for (const el of all("th,td,dt,label,span,strong,b").filter(shown)) {
    if (!label.test(clean(el.innerText).replace(/[:：]$/, ""))) continue;
    const column = el.tagName === "TH" && (el.closest("thead") || el.getAttribute("scope") === "col");
    if (!column && el.nextElementSibling) output.push(clean(el.nextElementSibling.innerText));
    if (column) {
      const table = el.closest("table");
      const index = el.cellIndex;
      for (const row of table?.tBodies[0]?.rows || []) {
        if (row.cells[index]?.tagName === "TD") output.push(clean(row.cells[index].innerText));
      }
    }
  }
  return output.filter(Boolean);
}
function iso(value) {
  const m = clean(value).match(/^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?$/);
  if (!m) return "";
  const day = m[1] + "-" + m[2].padStart(2, "0") + "-" + m[3].padStart(2, "0");
  const parsed = new Date(day + "T00:00:00Z");
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === day ? day : "";
}
function clockOf(value) {
  const m = clean(value).match(/^(\d{1,2}):([0-5]\d)(?:\s*(AM|PM))?$/i);
  if (!m || (m[3] ? +m[1] < 1 || +m[1] > 12 : +m[1] > 23)) return "";
  const h = m[3] ? +m[1] % 12 + (/pm/i.test(m[3]) ? 12 : 0) : +m[1];
  return String(h).padStart(2, "0") + ":" + m[2];
}
const sameSet = (a, b) => {
  const aa = [...new Set(a)].sort();
  const bb = [...new Set(b)].sort();
  return aa.length === bb.length && aa.every((v, i) => v === bb[i]);
};
const sameList = (a, b) => JSON.stringify([...a].sort()) === JSON.stringify([...b].sort());

function confirmationKind() {
  if (waiverConfirmation.test(title)) return "waiver";
  if (interviewConfirmation.test(title)) return "interview";
  if (genericConfirmation.test(title)) return "generic";
  return "";
}
function parseConfirmation({forStatus = false} = {}) {
  const kind = confirmationKind();
  const observed = kind === "waiver" ? "waiver" : kind === "interview" ? "interview" : "";
  if (!forStatus) {
    const issue = routeIssue(observed);
    if (issue) return issue;
  }
  if (lines.some(line => cancelRe.test(line))) return {kind: "unverified_confirmation", detail: "cancelled"};
  const names = fields(/^(申请人姓名|Applicant Name|Passport Name)$/i).map(norm);
  const days = fields(/^(预约日期|递交日期|材料递交日期|Appointment Date|Document Submission Date|Drop[- ]off Date)$/i).map(iso);
  const times = fields(/^(预约时间|递交时间|Appointment Time|Document Submission Time|Drop[- ]off Time)$/i).map(clockOf);
  const status = fields(/^(预约状态|Appointment Status|Status)$/i);
  const counts = fields(/^(申请人数量|申请人数|Number of Applicants)$/i);
  const posts = fields(/^(领馆|Consular Post|Post)$/i);
  const refs = fields(/^(确认号|预约确认编号|Confirmation Number|Appointment Confirmation Number)$/i);
  const expectedNames = (rule.names || []).map(norm).filter(Boolean);
  if (expectedNames.length) {
    if (!names.length || !sameList(names, expectedNames) || new Set(names).size !== names.length)
      return {kind: "unverified_confirmation", detail: "members"};
    if (!counts.every(n => /^\d+$/.test(n) && Number(n) === names.length))
      return {kind: "unverified_confirmation", detail: "counts"};
  }
  if (!status.length || !status.every(s => successStatusRe.test(s)))
    return {kind: "unverified_confirmation", detail: "status"};
  if (!posts.length) return {kind: "unverified_confirmation", detail: "post_missing"};
  const mapped = posts.map(listCanonical);
  if (mapped.some(p => !p) || new Set(mapped).size !== 1 || !mapped[0])
    return {kind: "unverified_confirmation", detail: "post_unmapped"};
  if (!days.length || new Set(days).size !== 1 || !days[0]) return {kind: "unverified_confirmation", detail: "date"};
  if (!times.length || new Set(times).size > 1 || !times[0]) return {kind: "unverified_confirmation", detail: "time"};
  if (!refs.length || new Set(refs).size !== 1 || !/^[A-Z0-9-]{5,64}$/i.test(refs[0]))
    return {kind: "unverified_confirmation", detail: "reference"};
  let route = observed;
  if (kind === "generic") {
    if (forStatus) route = null;
    else if (verifiedRoute) route = planned;
    else route = null;
  }
  if (!forStatus) {
    if (verifiedRoute && observed && observed !== planned) return {kind: "route_mismatch", route: observed};
    if (kind === "generic" && !verifiedRoute) route = null;
  }
  return {
    kind: "confirmation", post: mapped[0], members: names, date: days[0], time_slot: times[0],
    reference: refs[0], route: route || null
  };
}

const pagePath = here.pathname || "";
const isSchedule = /^\/(?:zh-CN|en-US)\/schedule\/?$/i.test(pagePath);
const isHome = /^\/(?:zh-CN|en-US)\/?$/i.test(pagePath);

if (action === "appointment_status") {
  return appointmentStatus();
}
if (action === "open_confirmation") {
  return openConfirmation();
}

if (action === "select_post" || action === "choose_day" || action === "choose_time" || action === "submit" ||
    action === "open_days" || action === "next_month" || action === "inspect") {
  if (paymentTitle.test(title)) return {kind: "payment_gate"};
  const ck = confirmationKind();
  if (ck) {
    if (action === "inspect") return parseConfirmation();
    return {kind: "access"};
  }
}

if (!isSchedule) return {kind: "access"};
if (!(genericCalendar.test(title) || qualifiedCalendar.test(title) || interviewCalendar.test(title)))
  return {kind: "access"};
const pageRoute = qualifiedCalendar.test(title) ? "waiver" : interviewCalendar.test(title) ? "interview" : "";
const issue = routeIssue(pageRoute);
if (issue) return issue;

const header = all("h2,h3,h4,legend,th,td,div,span").filter(el => shown(el) && /^(团体成员|Group Members)$/i.test(clean(el.innerText)))
  .sort((a, b) => a.contains(b) ? 1 : b.contains(a) ? -1 : 0)[0];
let group = header;
while (group && group !== document.body && clean(group.innerText) === clean(header.innerText)) group = group.parentElement;
const groupLines = group && !String(group.innerText || "").includes("Calendar") && group !== document.body ? String(group.innerText || "") : "";
const people = groupLines.split(/\n+/).map(norm).filter(x => x && !/^(团体成员|GROUP MEMBERS)$/.test(x));
const expectedPeople = (rule.names || []).map(norm).filter(Boolean);
if (expectedPeople.length && people.length && !sameList(people, expectedPeople)) return {kind: "wrong_group"};

const posts = all("select").filter(el => shown(el) && [...el.options].some(option => listCanonical(option.text)));
let samplePost = "";
let postSelect = null;
if (posts.length > 1) return {kind: "post_missing"};
if (posts.length === 1) {
  const post = posts[0];
  const choices = [...post.options].filter(o => compact(o.text) && compact(o.text) === compact(rule.post) ||
    listCanonical(o.text) === rule.post);
  const targetOptions = [...post.options].filter(o => listCanonical(o.text) === rule.post);
  const selectedText = post.selectedOptions[0]?.text || "";
  const selectedCanonical = listCanonical(selectedText);
  if (targetOptions.length !== 1) return {kind: "post_missing"};
  if (selectedCanonical !== rule.post) {
    if (action === "select_post" && enabled(post)) {
      post.value = targetOptions[0].value;
      post.dispatchEvent(new Event("change", {bubbles: true}));
      return {kind: "clicked", post: rule.post};
    }
    return {kind: "choose_post", post: selectedCanonical || ""};
  }
  postSelect = post;
  samplePost = rule.post;
} else {
  if ((rule.posts || []).length > 1) {
    if (!people.length) return {kind: "loading"};
    return {kind: "post_missing"};
  }
  samplePost = rule.post;
}
if (!people.length) return {kind: "loading"};
if (action === "select_post") return {kind: "already_selected", post: rule.post};
if (lines.some(s => /^(无可用时段|No slots available|No appointments available)[.!。]?$/i.test(s)))
  return {kind: "empty", route: pageRoute, post: samplePost};

let calendar = postSelect ? postSelect.parentElement : null;
while (calendar && calendar !== document.body && !String(calendar.innerText || "").split(/\n+/).some(line => clean(line) === "Calendar"))
  calendar = calendar.parentElement;
if (!calendar || calendar === document.body) {
  if (!postSelect) {
    const marker = all("h2,h3,h4,legend,label,div,span").filter(shown)
      .find(el => /^(日历|Calendar|选择日期|Select Date)$/i.test(clean(el.innerText)));
    calendar = marker ? (marker.closest("form,section,div") || marker.parentElement) : document.body;
  }
}
if (!calendar || calendar === document.body) return {kind: "unrecognized_calendar"};
const calendarInput = all("input", calendar).filter(el => enabled(el) && (el.classList.contains("hasDatepicker") ||
  (el.labels && [...el.labels].some(label => /^(日期|Date)\s*[(（]YYYY\/MM\/DD[)）]$/i.test(clean(label.innerText))))));
const controls = [calendar];
if (calendarInput.length === 1) {
  const input = calendarInput[0];
  const popup = document.getElementById(input.getAttribute("aria-controls") || "ui-datepicker-div");
  if (popup && shown(popup) && (input.getAttribute("aria-controls") === popup.id ||
      (input.classList.contains("hasDatepicker") && (document.activeElement === input || popup.contains(document.activeElement)))))
    controls.push(popup);
}
const calendarNodes = selector => [...new Set(controls.flatMap(root => all(selector, root)))];
const dates = [], times = [];
let insufficient = false;
let disabledTime = false;
let hasTimeControl = false;
const optionLabel = el => el.tagName === "OPTION" ? el.text : (el.labels?.[0]?.innerText || el.innerText);
function control(el) { return el.tagName === "OPTION" ? el.parentElement : el; }
function choose(el) {
  if (el.tagName === "OPTION") {
    el.parentElement.value = el.value;
    el.parentElement.dispatchEvent(new Event("change", {bubbles: true}));
  } else el.click();
}
function selected(el) {
  return el.selected || el.checked || el.getAttribute("aria-selected") === "true" ||
    !!el.closest(".ui-datepicker-current-day,.active.day") || el.getAttribute("aria-pressed") === "true";
}
const hl = rule && rule.highlight;
for (const el of calendarNodes("select option,input[type=radio],button,a,[role=gridcell]")) {
  const label = optionLabel(el);
  const row = el.closest("tr");
  const t = clockOf(label) || (el.matches("input[type=radio]") && clockOf(row?.cells[1]?.innerText));
  if (shown(control(el)) && t) {
    hasTimeControl = true;
    if (!enabled(control(el)) || el.disabled) disabledTime = true;
  }
  if (!enabled(control(el)) || el.disabled) continue;
  const cell = el.closest("td[data-year][data-month]");
  let day = iso(el.getAttribute("aria-label")) || iso(el.getAttribute("data-date")) || iso(label);
  if (!day && cell && /^\d{1,2}$/.test(clean(label)))
    day = iso(cell.dataset.year + "/" + (Number(cell.dataset.month) + 1) + "/" + clean(label));
  if (day) {
    dates.push({el, value: day});
    if (hl && hl.date && day === hl.date) el.classList.add("usvisa-v3-hit");
  }
  if (t) {
    const headers = row ? all("thead th", row.closest("table")) : [];
    const capacity = headers.findIndex(h => /^(剩余名额|可用名额|Available|Slots Available)$/i.test(clean(h.innerText)));
    if (capacity >= 0) {
      const remaining = clean(row.cells[capacity]?.innerText);
      if (!/^\d+$/.test(remaining)) continue;
      if (Number(remaining) < people.length) { insufficient = true; continue; }
    }
    times.push({el, value: t});
    if (hl && hl.time_slot && t === hl.time_slot) el.classList.add("usvisa-v3-hit");
  }
}
const dayField = all("input", calendar).filter(shown).map(e => iso(e.value)).filter(Boolean);
const selectedDay = [...new Set([...dates.filter(x => selected(x.el)).map(x => x.value), ...dayField])];
const activeDay = selectedDay.length === 1 ? selectedDay[0] : "";
const staleTimes = calendarNodes("table[aria-label],fieldset[aria-label],[role=group][aria-label]").some(groupEl => {
  if (!shown(groupEl) || !groupEl.querySelector("input[type=radio]")) return false;
  const labelDay = String(groupEl.getAttribute("aria-label") || "").match(/\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?/);
  return labelDay && iso(labelDay[0]) !== activeDay;
});
if (staleTimes) return {kind: action === "submit" ? "changed" : "loading"};

const buttons = all("button,input[type=submit],input[type=button]").filter(e => enabled(e) && /^(Submit|提交)$/i.test(clean(e.innerText || e.value)));
const pickDay = dates.filter(x => x.value === pick.date), pickTime = times.filter(x => x.value === pick.time_slot);
if (action === "choose_day" && pickDay.length === 1) choose(pickDay[0].el);
if (action === "choose_time" && activeDay === pick.date && pickTime.length === 1) choose(pickTime[0].el);
const timePrompt = all("label,legend,th", calendar).filter(shown).some(el => /^(预约时间|可用时段|选择时段|Appointment Time|Time Slots?|Available Times?)\s*[:：]?$/i.test(clean(el.innerText)));
const busy = all("[aria-busy=true],[role=progressbar]").some(shown);
const dateOnly = Boolean(activeDay && !busy && !timePrompt && !hasTimeControl && !insufficient && !times.length && buttons.length === 1);
if (action === "submit") {
  if (busy || activeDay !== pick.date || buttons.length !== 1 ||
      (pick.time_slot ? pickTime.length !== 1 || !selected(pickTime[0].el) : !dateOnly)) return {kind: "changed"};
  buttons[0].click();
  return {kind: "clicked"};
}
const canOpen = calendarInput.length === 1 && !dates.length && !times.length && !activeDay;
if (action === "open_days" && canOpen) calendarInput[0].click();
const next = calendarNodes("a.ui-datepicker-next,button[aria-label='Next month'],button[aria-label='下个月']").filter(enabled);
if (action === "next_month" && next.length === 1) next[0].click();
return {
  kind: "calendar", route: pageRoute, post: samplePost,
  dates: [...new Set([...dates.map(x => x.value), ...selectedDay])],
  times: times.map(x => x.value), selected_day: activeDay,
  selected_times: times.filter(x => selected(x.el)).map(x => x.value),
  next: next.length === 1, date_only: dateOnly,
  full: !busy && ((insufficient || disabledTime) && !times.length),
  open_days: canOpen, submit: !busy && buttons.length === 1,
  month: calendarNodes(".ui-datepicker-title").filter(shown).map(el => clean(el.getAttribute("aria-label") || el.innerText)).join("|")
};

function markerItems(value) {
  const list = Array.isArray(value) ? value : [];
  const out = [];
  for (const item of list) {
    if (typeof item === "string") {
      if (clean(item)) out.push({selector: clean(item), text: ""});
    } else if (item && typeof item === "object") {
      const selector = clean(item.selector || "");
      const text = clean(item.text || "");
      if (selector) {
        out.push({selector, text});
      } else if (text) {
        out.push({selector: 'a,button,[role="button"],span,div,p,li,h1,h2,h3,h4', text});
      }
    }
  }
  return out;
}
function visibleMatches(item) {
  let found = [];
  try { found = all(item.selector).filter(shown); } catch (_) { found = []; }
  const wanted = item.text ? clean(item.text).toLowerCase() : "";
  if (!wanted) return found;
  return found.filter(el => clean(el.innerText).toLowerCase().includes(wanted));
}
function authPositive() {
  if (here.host === "atlasauth.b2clogin.com") return false;
  if (/\/signin/i.test(pagePath)) return false;
  if (all("input").some(el => shown(el) && el.type === "password")) return false;
  const allLinks = all("a[href]");
  if (allLinks.some(a => { try { const u = new URL(a.href, here.href); return u.origin === here.origin && /\/(?:signout|logout)(?:[/?#]|$)/i.test(u.pathname); } catch (_) { return false; } })) return true;
  const links = all("a").filter(shown);
  if (links.some(a => { try { const u = new URL(a.href, here.href); return u.origin === here.origin && (/\/applicant_details\/application_details/i.test(u.pathname) || /\/schedule\/?$/i.test(u.pathname) || /\/manage_applications/i.test(u.pathname)); } catch (_) { return false; } })) return true;
  if (links.some(a => a.classList.contains("dropdown-toggle") && clean(a.getAttribute("title")))) return true;
  return false;
}
function calendarContext() {
  if (isSchedule && (genericCalendar.test(title) || qualifiedCalendar.test(title) || interviewCalendar.test(title))) return true;
  if (all("select").some(el => shown(el) && [...el.options].some(o => listCanonical(o.text)))) return true;
  const headerEl = all("h2,h3,h4,legend,th,td,div,span").find(el => shown(el) && /^(团体成员|Group Members)$/i.test(clean(el.innerText)));
  return !!headerEl;
}
function confirmationEntries(templates) {
  const entries = [];
  const push = el => { if (el && shown(el) && enabled(el) && !isOwned(el) && !entries.includes(el)) entries.push(el); };
  for (const el of all('a[href],button,[role="button"],input[type="button"],input[type="submit"]')) {
    if (!shown(el) || isOwned(el)) continue;
    const txt = clean(el.innerText || el.value || "");
    let hrefOk = false;
    if (el.tagName === "A" && el.getAttribute("href")) {
      try { hrefOk = /\/confirmation/i.test(new URL(el.href, here.href).pathname); } catch (_) { hrefOk = false; }
    }
    if (confirmTextRe.test(txt) || hrefOk) push(el);
  }
  const interactive = el => ["A", "BUTTON"].includes(el.tagName) ||
    el.getAttribute("role") === "button" ||
    (el.tagName === "INPUT" && /^(button|submit)$/i.test(el.type || ""));
  for (const item of markerItems(templates.appointment_markers)) {
    for (const el of visibleMatches(item)) if (interactive(el)) push(el);
  }
  return entries;
}
function appointmentStatus() {
  const templates = (rule && rule.portal_templates && typeof rule.portal_templates === "object") ? rule.portal_templates : {};
  const busy = all("[aria-busy=true],[role=progressbar]").some(shown);
  if (busy) return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "busy"};
  const unknown = markerItems(templates.unknown_containers);
  for (const item of unknown) {
    if (visibleMatches(item).length) return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "unknown_container"};
  }
  if (all("iframe").some(shown)) return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "iframe"};
  if (all("input").some(el => shown(el) && el.type === "password")) return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "login_page"};
  if (lines.some(s => /Just a moment|Access Denied|请完成安全验证|验证您是人类/i.test(s))) return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "challenge"};

  const ck = confirmationKind();
  if (ck) {
    const parsed = parseConfirmation({forStatus: true});
    if (parsed.kind === "confirmation") {
      return {kind: "appointment_status", status: "confirmed", confirmation: {
        post: parsed.post, members: parsed.members, date: parsed.date, time_slot: parsed.time_slot,
        reference: parsed.reference, route: parsed.route
      }, link_selector: null, positive_marker: null, detail: ""};
    }
    return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: parsed.detail || "confirmation_parse"};
  }

  const entries = confirmationEntries(templates);
  const markers = markerItems(templates.appointment_markers);
  const markerHits = markers.flatMap(item => visibleMatches(item));
  const contextOk = authPositive() || calendarContext();
  if (entries.length === 1) {
    if (!contextOk && !authPositive()) {
      return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "no_context"};
    }
    const el = entries[0];
    const token = "v3-" + Math.random().toString(36).slice(2) + Date.now().toString(36);
    for (const old of [...document.querySelectorAll("[data-usvisa-v3-status-link]")]) old.removeAttribute("data-usvisa-v3-status-link");
    el.setAttribute("data-usvisa-v3-status-link", token);
    return {kind: "appointment_status", status: "has_confirmation_link", confirmation: null,
      link_selector: '[data-usvisa-v3-status-link="' + token + '"]', positive_marker: null, detail: ""};
  }
  if (entries.length > 1) {
    return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "multiple_confirmation_links"};
  }
  if (markerHits.length) {
    return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "appointment_marker_without_link"};
  }
  const positive = markerItems(templates.no_appointment_positive);
  if (!positive.length) {
    return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "empty_state_uncalibrated"};
  }
  if (!contextOk) {
    return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "no_context"};
  }
  let hit = null;
  for (const item of positive) {
    const found = visibleMatches(item);
    if (found.length) { hit = item; break; }
  }
  if (!hit) {
    return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "empty_marker_not_found"};
  }
  if (lines.some(s => /Just a moment|Access Denied|请完成安全验证/i.test(s))) {
    return {kind: "appointment_status", status: "indeterminate", confirmation: null, link_selector: null, positive_marker: null, detail: "challenge"};
  }
  return {kind: "appointment_status", status: "no_appointment", confirmation: null, link_selector: null,
    positive_marker: hit.text || hit.selector, detail: ""};
}
function openConfirmation() {
  if (paymentTitle.test(title)) return {kind: "payment_gate"};
  const ck = confirmationKind();
  if (ck) return {kind: "already_confirmation"};
  if (!isHome && !isSchedule) return {kind: "access"};
  if (all("input").some(el => shown(el) && el.type === "password")) return {kind: "access"};
  const templates = (rule && rule.portal_templates && typeof rule.portal_templates === "object") ? rule.portal_templates : {};
  const badTags = new Set(["SCRIPT", "STYLE", "IFRAME", "OBJECT", "EMBED", "LINK", "META", "HTML", "BODY", "HEAD"]);
  const clickable = el => el && el.nodeType === 1 && !badTags.has(el.tagName) && shown(el) && enabled(el) && !isOwned(el) && el.isConnected;
  const selector = clean(pick && pick.selector || "");
  if (selector) {
    let found = [];
    try { found = [...document.querySelectorAll(selector)]; } catch (_) { found = []; }
    if (found.length === 1 && clickable(found[0])) {
      found[0].click();
      return {kind: "clicked"};
    }
  }
  const entries = confirmationEntries(templates);
  if (entries.length === 1 && clickable(entries[0])) {
    entries[0].click();
    return {kind: "clicked"};
  }
  return {kind: "not_found"};
}
