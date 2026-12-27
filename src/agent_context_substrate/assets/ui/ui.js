"use strict";
const $ = selector => document.querySelector(selector);
const view = $("#view"), notice = $("#status"), input = $("input"), project = $("#projects");
const secret = location.hash.slice(1) || sessionStorage.getItem("acs");
if (location.hash) {
  sessionStorage.setItem("acs", secret);
  history.replaceState(null, "", "/");
}
const pages = ["프로젝트 홈", "기억 탐색", "검토함", "운영 · 비용"];
const paths = [
  "M3 10 12 3l9 7v11h-7v-7h-4v7H3z",
  "M4 4h6v6H4zM14 14h6v6h-6zM7 10v7h7M14 7h6m-3-3v6",
  "M3 5h18v15H3zM3 14h5l2 3h4l2-3h5M8 9h8",
  "M2 12h5l3-9 4 18 3-9h5"
];
let page = 0, generation = 0, selected = "", selection = 0;

function el(tag, cls, ...children) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  n.append(...children);
  return n;
}
function button(label, fn, cls = "") {
  const b = el("button", cls, label);
  b.onclick = fn;
  return b;
}
function icon(i) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const path = document.createElementNS(svg.namespaceURI, "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  path.setAttribute("d", paths[i]);
  svg.append(path);
  return svg;
}
const muted = value => el("small", "", value);
const empty = value => el("p", "empty", value);
const row = (...children) => el("div", "bar", ...children);
const panel = (title, ...children) => el("section", "", el("h2", "", title), ...children);
const list = items => items.length ? el("ul", "", ...items.map(t => el("li", "", t))) : empty("기록 없음");
const amount = n => n == null ? "미확인" : n.toLocaleString("ko-KR");
function date(t) {
  if (!t || isNaN(Date.parse(t))) return "시각 미상";
  return new Date(t).toLocaleString("ko-KR", {dateStyle: "short", timeStyle: "short"});
}
function explanation(reason) {
  return reason.replace(/^Matched (.+?)\. /, (_, fields) => "검색 일치 · " +
    fields.replace("task", "작업").replace("topic", "주제").replace("evidence ID", "근거 ID")
      .replace("relation", "관계") + " — ")
    .replace("Passing check in scoped evidence", "연결된 근거에서 검증 통과 기록을 찾았습니다.")
    .replace("Linked in project registry", "프로젝트 작업 명세에 연결된 기록입니다.")
    .replace("Source restricted", "허용 범위 밖의 원문입니다.")
    .replace("Source withdrawn", "철회된 근거입니다.")
    .replace("Source missing", "원문을 찾을 수 없습니다.");
}
function eventLabel(data, event) {
  const task = data.tasks.find(t => t.id === event.task);
  return task ? task.title + " · " + event.title : event.title;
}
async function get(action, params = {}) {
  const response = await fetch("/query", {
    method: "POST", headers: {"Content-Type": "application/json", "X-ACS": secret || ""},
    body: JSON.stringify({action, ...params})
  });
  if (!response.ok) {
    const msg = {403:"접근이 거부됐습니다. 실행 주소와 허용 경로를 확인하세요.",
      404:"해당 기록을 찾을 수 없습니다.", 400:"기록이 변경됐거나 조회할 수 없는 형식입니다."};
    throw new Error(msg[response.status] || "기록을 읽지 못했습니다.");
  }
  return response.json();
}
function showText(title, text) {
  $("#modal-title").textContent = title;
  $("dialog pre").textContent = text || "표시할 내용이 없습니다.";
  $("dialog").showModal();
}
function source(action, params) {
  return button("마스킹된 원문 열기", async e => {
    const b = e.currentTarget, stamp = generation;
    b.disabled = true;
    b.textContent = "원문 확인 중…";
    try {
      const result = await get(action, params);
      if (stamp !== generation || !b.isConnected) return;
      const text = action === "evidence" ? JSON.parse(result.text).map(r =>
        "#" + r.id + " · " + r.role + "\n" + (r.content ?? "")).join("\n\n") : result.text;
      showText("원문 근거 · 민감 정보 자동 마스킹", text);
    } catch (error) {
      if (b.isConnected) showText("근거 확인 불가", error.message);
    } finally {
      b.disabled = false;
      b.textContent = "마스킹된 원문 열기";
    }
  }, "primary");
}
$("#close").onclick = () => $("dialog").close();
$("dialog").onclose = () => { $("dialog pre").textContent = ""; };

function metrics(pairs) {
  return el("section", "metrics", ...pairs.map(([name, value, tone]) =>
    el("div", tone, muted(name), el("strong", "", value))));
}
function gapList(gaps) {
  if (!gaps.length) return empty("기록된 수집 공백이 없습니다.");
  return el("div", "", ...gaps.map(g => el("article", "gap",
    row(el("b", "", g.stage), muted(date(g.time))), el("p", "", g.reason))));
}
function taskButton(t, fn) {
  const names = {active:"진행 중", blocked:"차단", completed:"완료", unknown:"미확인"};
  return button(row(el("span", "", t.title), el("small", "tag " + t.status, names[t.status] || t.status)), fn, "item");
}
function home(data) {
  const {ops, tasks, verified, events} = data;
  const active = tasks.filter(t => ["active","blocked"].includes(t.status));
  const open = t => { selected = t.id; input.value = ""; load(1); };
  view.append(metrics([
    ["진행 · 차단 작업", amount(active.length)], ["작업 기록", amount(events.length)],
    ["마지막 검증", verified ? date(verified) : "기록 없음", "time"],
    ["수집 공백 · 저장소 전체", amount(ops.gaps.length), ops.gaps.length ? "warn" : ""]
  ]));
  const work = panel("작업 현황");
  if (!tasks.length) work.append(empty("등록된 작업이 없습니다. memory-index --spec으로 작업 명세를 등록하세요."));
  const ordered = [...active, ...tasks.filter(t => !active.includes(t))];
  work.append(...ordered.slice(0, 6).map(t => taskButton(t, () => open(t))),
    button("기억 탐색으로 이동 →", () => navigate(1), "link"));
  const gaps = panel("수집 진단", muted("저장소 전체 · 최근 성공 " + date(ops.last_success)),
    gapList(ops.gaps.slice(0, 4)), button("운영 기록 보기 →", () => navigate(3), "link"));
  view.append(el("div", "split", work, gaps));
  const recent = panel("최근 작업 기록");
  if (!events.length) recent.append(empty("표시할 작업 기록이 없습니다."));
  for (const event of events.slice(0, 5)) {
    recent.append(button(row(el("span", "", eventLabel(data, event)), muted(date(event.time))), () => {
      input.value = ""; selected = ""; load(1, event.id);
    }, "item"));
  }
  view.append(recent);
}
function choose(container, b) {
  container.querySelectorAll("button").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
}
function explore(data, initial) {
  const tree = panel("작업 트리"), timeline = panel("시간순 기록"), detail = panel("선택한 기록");
  view.append(el("div", "explore", tree, timeline, detail));
  function inspect(event, btn) {
    choose(timeline, btn);
    detail.replaceChildren(el("h2", "", event.title), muted(date(event.time)),
      el("h3", "", "선택 이유"), el("p", "", explanation(event.reason)),
      el("h3", "", "한 단계 관계"), list(event.relations),
      el("h3", "", "변경 · 정정 이력"), list(event.history),
      source("evidence", {project:project.value, item:event.id}));
  }
  function select(id, b) {
    selected = id;
    choose(tree, b);
    const events = data.events.filter(e => !id || (e.tasks || [e.task]).includes(id));
    timeline.replaceChildren(el("h2", "", "시간순 기록 · " + events.length));
    detail.replaceChildren(empty("기록을 선택하면 근거와 이력을 볼 수 있습니다."));
    if (!events.length) timeline.append(empty("일치하는 기록이 없습니다."));
    events.forEach((event, index) => {
      const btn = button(el("div", "", el("b", "", eventLabel(data, event)), muted(date(event.time))),
        () => inspect(event, btn), "item");
      timeline.append(btn);
      if (!index || event.id === initial) inspect(event, btn);
    });
  }
  const all = button("전체 작업", () => select("", all), "item");
  tree.append(all);
  let start = all;
  for (const group of new Set(data.tasks.map(t => t.parent))) {
    if (group) tree.append(el("h3", "", group));
    for (const t of data.tasks.filter(t => t.parent === group)) {
      const b = taskButton(t, () => select(t.id, b));
      tree.append(b);
      if (selected === t.id) start = b;
    }
  }
  start.click();
}

// No raw HTML, remote images or active links from a document.
function markdown(text) {
  const doc = el("div", "markdown");
  let code;
  for (const line of text.split(/\r?\n/)) {
    if (line.startsWith("```")) {
      if (code) code = null;
      else { code = el("pre"); doc.append(code); }
    } else if (code) code.append(line + "\n");
    else if (/^#{1,6} /.test(line)) doc.append(el(line.startsWith("# ") ? "h2" : "h3", "", line.replace(/^#+ /, "")));
    else if (line.trim()) {
      const p = el("p");
      line.replace(/^[-*] /, "• ").split("**").forEach((s, i) => p.append(i % 2 ? el("strong", "", s) : s));
      doc.append(p);
    }
  }
  return doc;
}
function inbox(items) {
  if (!items.length) return view.append(empty("검토할 문서가 없습니다."));
  const queue = panel("검토 기록 · " + items.length), detail = el("div", "detail");
  view.append(el("div", "inbox", queue, detail));
  async function inspect(item, b) {
    choose(queue, b);
    const stamp = ++selection;
    detail.replaceChildren(empty("문서를 불러오는 중입니다."));
    try {
      const r = await get("review", {item:item.id});
      if (selection !== stamp || !detail.isConnected) return;
      const links = el("div", "links", source("review-evidence", {item:item.id}));
      if (r.file) {
        const a = el("a", "link", "Obsidian에서 열기");
        a.href = "obsidian://open?vault=" + encodeURIComponent(r.vault) + "&file=" + encodeURIComponent(r.file);
        links.append(button("Markdown 파일 보기", () => showText(r.file, r.current)), a);
      }
      const diff = el("pre", "diff");
      for (const line of r.diff.split("\n")) {
        diff.append(el("span", line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "", line + "\n"));
      }
      detail.replaceChildren(panel(item.title, links, el("h3", "", "영향 문서 · 섹션"), list(r.impact),
        el("h3", "", "근거 참조"), list(r.sources)),
        el("div", "split", panel("현재 문서", r.current ? markdown(r.current) : empty("현재 본문 없음")),
          panel("제안 변경 사항", r.diff ? diff : empty("변경 사항 없음"))));
    } catch (e) {
      if (stamp === selection) detail.replaceChildren(empty(e.message));
    }
  }
  items.forEach((item, index) => {
    const status = {pending:"검토 필요", waiting:"대기", applied:"적용됨", resolved:"해결됨"};
    const b = button(el("div", "", item.title, muted(Object.hasOwn(status, item.status) ? status[item.status] : item.status)),
      () => inspect(item, b), "item");
    queue.append(b);
    if (!index) b.click();
  });
}
function operations(o) {
  view.append(metrics([["마지막 수집 성공", o.last_success ? date(o.last_success) : "기록 없음", "time"],
    ["대기", amount(o.pending)], ["재시도", amount(o.retries)], ["수집 공백", amount(o.gaps.length)]]));
  const usage = panel("모델 사용량");
  const table = el("table", "", el("thead", "", el("tr", "",
    ...["단계","모델","호출","토큰","미계측률","비용"].map(s => el("th", "", s)))));
  const body = el("tbody");
  for (const u of o.usage) {
    const rate = u.calls && u.missing != null ? (100*u.missing/u.calls).toFixed(1)+"%" : "미상";
    const values = [u.stage, [u.provider,u.model].filter(Boolean).join(" / "), amount(u.calls),
      amount(u.tokens), rate, u.cost == null ? "미상" : u.cost + " " + (u.currency || "")];
    body.append(el("tr", "", ...values.map(v => el("td", "", v))));
  }
  table.append(body);
  usage.append(o.usage.length ? el("div", "scroll", table) : empty("계측 기록이 없습니다."));
  const trend = new Map();
  for (const g of o.gaps) {
    const day = g.time?.slice(0, 10) || "시각 미상";
    trend.set(day, (trend.get(day) || 0) + 1);
  }
  const daily = [...trend].sort(([a],[b]) => b.localeCompare(a)).slice(0, 7);
  view.append(usage, el("div", "split", panel("예산 소진 이력", list(o.budgets)),
    panel("수집 공백 추이 · 기록일 기준", list(daily.map(([day,n]) => day + " · " + n + "건")))),
    panel("수집 공백과 원인", gapList(o.gaps)));
}
async function load(index, initial) {
  page = index;
  const stamp = ++generation;
  $("h1").textContent = pages[index];
  document.title = pages[index] + " · ACS";
  $("nav").querySelectorAll("button").forEach((b,i) => b.setAttribute("aria-current", i===index ? "page" : "false"));
  view.replaceChildren();
  notice.textContent = "기록을 불러오는 중입니다.";
  $("#scope").textContent = index > 1 ? "저장소 전체" : project.value;
  try {
    const action = ["overview","memory","reviews","operations"][index];
    const params = index < 2 ? {project:project.value, query:index === 1 ? input.value.trim() : ""} : {};
    const data = await get(action, params);
    if (stamp !== generation) return;
    notice.textContent = "";
    if (!index) {
      project.replaceChildren(...data.projects.map(p => new Option(p,p)));
      if (!data.projects.length) project.add(new Option("등록된 프로젝트 없음",""));
      project.value = data.project;
      project.disabled = data.projects.length < 2;
      $("#scope").textContent = data.project || "작업 명세가 등록되지 않았습니다.";
      home(data);
    } else if (index === 1) explore(data, initial);
    else if (index === 2) inbox(data.items);
    else operations(data);
  } catch (e) {
    if (stamp === generation) notice.textContent = e.message + " 서버 상태를 확인하고 새로고침하세요.";
  }
}
function navigate(index) {
  selected = "";
  input.value = "";
  load(index);
  $("h1").focus();
}
pages.forEach((name, i) => $("nav").append(button(el("span", "", icon(i), name), () => navigate(i))));
project.onchange = () => navigate(0);
$("#reload").onclick = () => load(page);
$("form").onsubmit = e => { e.preventDefault(); selected = ""; load(1); $("h1").focus(); };
document.addEventListener("keydown", e => {
  if (e.key === "/" && !$("dialog").open && document.activeElement !== input) {
    e.preventDefault(); input.focus();
  }
});
load(0);
