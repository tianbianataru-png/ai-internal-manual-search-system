// 画面の動作。ユーザー由来の文字列は必ず textContent で入れる(XSS対策)。
const $ = (id) => document.getElementById(id);

function showMessage(text, isError = false) {
  const m = $("message");
  m.textContent = text;
  m.className = "message" + (isError ? " error" : "");
  m.hidden = false;
}
function clearMessage() { $("message").hidden = true; }

let currentUser = null;
const isAdmin = () => currentUser && currentUser.role === "admin";

async function api(path, options) {
  const res = await fetch(path, options);
  if (res.status === 401 && path !== "/api/auth/login") {
    showLogin("ログインの有効期限が切れました。もう一度ログインしてください。");
    throw new Error("ログインが必要です。");
  }
  if (!res.ok) {
    let detail = `エラーが発生しました(${res.status})`;
    try {
      const body = await res.json();
      if (typeof body.detail === "string") detail = body.detail;
    } catch (_) { /* JSONでなければ既定の文言 */ }
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}

function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text !== undefined) e.textContent = text;
  return e;
}

// 出典の文章。回答の根拠になっている部分(highlights)を強調する。
function renderSourceText(s) {
  const box = el("div", "src-text");
  const spans = (s.highlights || []).filter((h) => Array.isArray(h) && h[0] < h[1] && h[1] <= s.text.length);
  if (!spans.length) { box.textContent = s.text; return box; }
  let pos = 0;
  for (const [a, b] of spans) {
    if (a < pos) continue;
    if (a > pos) box.append(document.createTextNode(s.text.slice(pos, a)));
    box.append(el("mark", "", s.text.slice(a, b)));
    pos = b;
  }
  if (pos < s.text.length) box.append(document.createTextNode(s.text.slice(pos)));
  return box;
}

// 見直し期限を過ぎたマニュアルを根拠にした回答に、「古い可能性」の注意を出す。
function renderStale(stale) {
  const box = $("stale-box");
  box.hidden = !stale.length;
  if (stale.length) {
    box.textContent = `注意: 見直し期限を過ぎたマニュアルを根拠にしているため、内容が古い可能性があります(${stale.map((w) => `${w.manual_name}・期限 ${w.review_due}`).join("、")})。最新の内容は担当者に確認してください。`;
  }
}

function renderSources(ul, sources) {
  ul.replaceChildren();
  if (!sources.length) { ul.append(el("li", "", "出典はありません。")); return; }
  for (const s of sources) {
    const li = el("li");
    const unit = /\.pptx$/i.test(s.manual_name || "") ? "スライド" : /\.xlsx$/i.test(s.manual_name || "") ? "シート" : "p.";
    const label = s.page != null ? `${s.manual_name}(${unit}${s.page})` : s.manual_name;
    li.append(el("div", "src-name", s.ref != null ? `[${s.ref}] ${label}` : label));
    if (s.manual_id != null) {
      const links = el("div", "src-links");
      if (/\.pdf$/i.test(s.manual_name || "")) {  // PDFは、ダウンロードせずその場で該当ページを開ける
        const open = el("a", "src-dl", s.page != null ? `原文を開く(p.${s.page})` : "原文を開く");
        open.href = `/api/manuals/${s.manual_id}/file?inline=true${s.page != null ? `#page=${s.page}` : ""}`;
        open.target = "_blank";
        open.rel = "noopener";
        links.append(open);
      }
      const a = el("a", "src-dl", "元のファイルをダウンロード");
      a.href = `/api/manuals/${s.manual_id}/file`;
      links.append(a);
      li.append(links);
    }
    li.append(renderSourceText(s));
    ul.append(li);
  }
}

// 回答への評価ボタン。同じボタンをもう一度押すと評価を取り消す。
function renderRating(box, historyId, current, onChange) {
  box.replaceChildren(el("span", "", "この回答は役に立ちましたか?"));
  for (const [value, label] of [["good", "役に立った"], ["bad", "役に立たなかった"]]) {
    const b = el("button", `${value}${current === value ? " on" : ""}`, label);
    b.type = "button";
    b.addEventListener("click", async () => {
      const next = current === value ? null : value;
      try {
        await api(`/api/history/${historyId}/rating`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ rating: next }),
        });
        renderRating(box, historyId, next, onChange);
        if (onChange) onChange(next);
      } catch (err) { showMessage(err.message, true); }
    });
    box.append(b);
  }
}

function formatSize(n) {
  return n < 1024 * 1024 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`;
}

// ---- タブ ----
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".panel").forEach((p) => { p.hidden = p.id !== `tab-${btn.dataset.tab}`; });
    clearMessage();
    loadAnswerBadge();
    $("dept-panel").hidden = true;
    if (btn.dataset.tab === "ask") loadScope();
    if (btn.dataset.tab === "manuals") loadManuals();
    if (btn.dataset.tab === "history") loadHistory();
    if (btn.dataset.tab === "users") loadUsers();
    if (btn.dataset.tab === "departments") loadDepartments();
    if (btn.dataset.tab === "imports") loadImports();
    if (btn.dataset.tab === "faqs") loadFaqs();
    if (btn.dataset.tab === "feedback") loadFeedback();
    if (btn.dataset.tab === "dashboard") { loadDashboard(); loadWeeklyReport(); }
    if (btn.dataset.tab === "evals") loadEvals();
    if (btn.dataset.tab === "audit") loadAudit(true);
    if (btn.dataset.tab === "escalations") loadEscalations();
    if (btn.dataset.tab === "approvals") loadApprovals();
    if (btn.dataset.tab === "conflicts") loadConflicts();
    if (btn.dataset.tab === "masking") loadMasking();
    if (btn.dataset.tab === "backup") loadAutoBackups();
  });
});

// ---- 検索対象(分類・マニュアル選択) ----
let allManuals = [];

// 選んだ分類に合わせて、検索対象のマニュアルの選択肢を絞る。
function fillScopeManuals(list) {
  const sel = $("scope");
  const cat = $("scope-category").value;
  sel.replaceChildren(new Option("すべてのマニュアル", ""));
  for (const m of list.filter((x) => x.status === "ready" && (!cat || x.category === cat))) {
    sel.append(new Option(m.filename, String(m.id)));
  }
}
$("scope-category").addEventListener("change", () => { fillScopeManuals(allManuals); });

async function loadScope() {
  const sel = $("scope");
  const keep = sel.value;
  try {
    const list = await api("/api/manuals");
    const catSel = $("scope-category");
    const keepCat = catSel.value;
    const cats = [...new Set(list.filter((x) => x.status === "ready" && x.category).map((x) => x.category))].sort();
    catSel.replaceChildren(new Option("すべて", ""), ...cats.map((c) => new Option(c, c)));
    catSel.value = cats.includes(keepCat) ? keepCat : "";
    fillScopeManuals(list);
    sel.value = [...sel.options].some((o) => o.value === keep) ? keep : "";
    allManuals = list;
  } catch (_) { /* 取得できなくても質問自体は可能 */ }
}

// ---- ログイン ----
function showLogin(msg) {
  currentUser = null;
  $("app").hidden = true;
  $("login-view").hidden = false;
  const m = $("login-message");
  m.hidden = !msg;
  m.textContent = msg || "";
  $("login-pass").value = "";
}

function showApp(user) {
  currentUser = user;
  $("login-view").hidden = true;
  $("app").hidden = false;
  $("who").textContent = `${user.username}(${user.role === "admin" ? "管理者" : "一般"})`;
  document.querySelectorAll(".admin-only").forEach((e) => { e.hidden = !isAdmin(); });
  document.querySelector('.tab[data-tab="ask"]').click(); // 最初の画面に戻す
  $("ask-result").hidden = true;
  $("question").value = "";
  resetConversation();
  loadReviewAlerts();
  loadApprovalBadge();
  loadConflictBadge();
  loadAnswerBadge();
}

// 見直し期限が切れている・近いマニュアルを、管理者にだけ知らせる。
async function loadReviewAlerts() {
  const box = $("review-banner");
  box.hidden = true;
  if (!isAdmin()) return;
  try {
    const r = await api("/api/manuals/review-alerts");
    if (!r.overdue.length && !r.soon.length) return;
    const parts = [];
    if (r.overdue.length) parts.push(`期限切れ ${r.overdue.length}件(${r.overdue.slice(0, 3).map((x) => x.filename).join("、")}${r.overdue.length > 3 ? " ほか" : ""})`);
    if (r.soon.length) parts.push(`${r.alert_days}日以内に期限 ${r.soon.length}件(${r.soon.slice(0, 3).map((x) => x.filename).join("、")}${r.soon.length > 3 ? " ほか" : ""})`);
    const link = el("a", "", "マニュアル一覧を開く");
    link.addEventListener("click", () => document.querySelector('.tab[data-tab="manuals"]').click());
    box.replaceChildren(`見直しが必要なマニュアルがあります: ${parts.join(" / ")} `, link);
    box.hidden = false;
  } catch (err) { /* 通知が出せなくても画面は使えるようにする */ }
}

// 見直し期限の通知(Slack / Teams)の設定状況を、管理者にだけ表示する。
async function loadReviewNotify() {
  const box = $("rn-box");
  if (!isAdmin()) { box.hidden = true; return; }
  try {
    const s = await api("/api/manuals/review-notify");
    box.hidden = false;
    $("rn-send").hidden = !s.enabled;
    $("rn-status").textContent = s.enabled
      ? `見直し期限の通知: ${s.channels.join("・")}に${s.interval_days}日おきに送信(最後に送った日時: ${s.last_sent || "まだ送っていません"})`
      : "見直し期限の通知: 未設定です(.env に Slack / Teams のWebhook URLを設定すると、期限切れ・もうすぐ期限のマニュアルをチャンネルに知らせます)。";
  } catch (err) { box.hidden = true; }
}

$("rn-send").addEventListener("click", async () => {
  const btn = $("rn-send");
  btn.disabled = true;
  clearMessage();
  try {
    const r = await api("/api/manuals/review-notify/send", { method: "POST" });
    const failed = Object.entries(r.failed).map(([c, why]) => `${c}: ${why}`);
    if (r.skipped) showMessage(r.skipped);
    else if (failed.length) showMessage(`送信できなかった通知先があります(${failed.join(" / ")})。${r.sent.length ? `送れたのは ${r.sent.join("・")} です。` : ""}`, true);
    else showMessage(`${r.sent.join("・")} に送信しました。`);
    loadReviewNotify();
  } catch (err) { showMessage(err.message, true); }
  finally { btn.disabled = false; }
});

// 見直しが終わったことにして、次の見直し期限を「今日から○か月後」にする。
async function markReviewed(m) {
  const input = prompt(`「${m.filename}」を見直し済みにします。次の見直し期限を、今日から何か月後にしますか?(1〜60)`, "12");
  if (input === null) return;
  const months = Number(input.trim());
  if (!Number.isInteger(months) || months < 1 || months > 60) { showMessage("1〜60の整数で入力してください。", true); return; }
  clearMessage();
  try {
    const r = await api(`/api/manuals/${m.id}/review-done`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ months }),
    });
    showMessage(`見直し済みにしました。次の見直し期限は ${r.review_due} です。`);
    loadManuals();
    loadReviewAlerts();
  } catch (err) { showMessage(err.message, true); }
}

// 見直し期限を設定する(空欄で解除)。
async function changeReviewDue(m) {
  const input = prompt(`「${m.filename}」の見直し期限を YYYY-MM-DD の形式で入力してください(空欄で解除)`, m.review_due || "");
  if (input === null) return;
  clearMessage();
  try {
    await api(`/api/manuals/${m.id}/review-due`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ review_due: input.trim() || null }),
    });
    showMessage("見直し期限を変更しました。");
    loadManuals();
    loadReviewAlerts();
  } catch (err) { showMessage(err.message, true); }
}

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("login-btn");
  btn.disabled = true;
  try {
    const user = await api("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("login-user").value, password: $("login-pass").value }),
    });
    showApp(user);
  } catch (err) {
    showLogin(err.message);
  } finally {
    btn.disabled = false;
  }
});

$("logout-btn").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch (_) { /* 失敗してもログイン画面へ */ }
  showLogin();
});

// Server-Sent Events を読み、(イベント名, データ)ごとに onEvent を呼ぶ。
async function readSSE(res, onEvent) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  const handle = (block) => {
    let event = "message", data = "";
    for (const line of block.split("\n")) {
      if (line.startsWith("event: ")) event = line.slice(7);
      else if (line.startsWith("data: ")) data += line.slice(6);
    }
    if (data) onEvent(event, JSON.parse(data));
  };
  for (;;) {
    const { done, value } = await reader.read();
    buf += decoder.decode(value || new Uint8Array(), { stream: !done }).replace(/\r\n/g, "\n");
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      handle(buf.slice(0, i));
      buf = buf.slice(i + 2);
    }
    if (done) break;
  }
  if (buf.trim()) handle(buf);
}

// ---- 質問 ----
// 会話の続き: 直前までの履歴ID(最大3件)をサーバーに送り、指示語(「それは?」など)を補ってもらう
// ---- 担当者への転送 ----
let escalateEnabled = null;
let escalateHistoryId = null;
async function showEscalate(historyId) {
  escalateHistoryId = historyId;
  if (escalateEnabled === null) {
    try { escalateEnabled = (await api("/api/escalations/status")).enabled; } catch (_) { escalateEnabled = false; }
  }
  $("ask-escalate").hidden = !escalateEnabled;
  $("esc-open").hidden = false;
  $("esc-form").hidden = true;
  $("esc-done").hidden = true;
  $("esc-note").value = "";
}
$("esc-open").addEventListener("click", () => { $("esc-open").hidden = true; $("esc-form").hidden = false; $("esc-note").focus(); });
$("esc-cancel").addEventListener("click", () => { $("esc-open").hidden = false; $("esc-form").hidden = true; });
$("esc-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("esc-send");
  btn.disabled = true;
  try {
    const r = await api("/api/escalations", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ history_id: escalateHistoryId, note: $("esc-note").value }),
    });
    $("esc-form").hidden = true;
    $("esc-done").hidden = false;
    $("esc-done").textContent = r.sent ? "担当者へ送りました。回答が届くと「質問履歴」に表示されます。"
      : "記録しましたが、通知が担当者に届いていない可能性があります。お急ぎのときは、直接連絡してください。";
  } catch (err) { showMessage(err.message, true); } finally { btn.disabled = false; }
});

// 自分に届いた、まだ開いていない担当者の回答の件数を「質問履歴」タブに出す。
async function loadAnswerBadge() {
  try {
    const n = (await api("/api/escalations/unread")).count;
    const b = $("answer-badge");
    b.textContent = String(n);
    b.hidden = !n;
  } catch (_) { /* 件数が出せなくても画面は使える */ }
}

// 転送1件の回答欄(管理者)。回答済みなら書き直せる。
function escalationAnswerCell(r) {
  const td = el("td", "esc-answer");
  if (r.answer) {
    td.append(el("div", "esc-text", r.answer),
      el("div", "meta", `${r.answered_by || ""} ${r.answered_at || ""}・${r.seen_at ? "質問者が確認済み" : "質問者は未確認"}`),
      faqButton(r.question, r.answer));
  }
  if (!r.deliverable) {
    td.append(el("div", "meta", "質問者が履歴を削除したため、画面では回答を届けられません。"));
    return td;
  }
  const open = el("button", r.answer ? "plain-btn" : "", r.answer ? "回答を直す" : "回答する");
  open.type = "button";
  const form = el("form");
  form.hidden = true;
  const text = el("textarea");
  text.rows = 4;
  text.maxLength = 2000;
  text.required = true;
  text.value = r.answer;
  text.setAttribute("aria-label", "質問者への回答");
  const send = el("button", "", "質問者に返す");
  send.type = "submit";
  const cancel = el("button", "plain-btn", "やめる");
  cancel.type = "button";
  open.addEventListener("click", () => { open.hidden = true; form.hidden = false; text.focus(); });
  cancel.addEventListener("click", () => { open.hidden = false; form.hidden = true; text.value = r.answer; });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    send.disabled = true;
    try {
      await api(`/api/escalations/${r.id}/answer`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ answer: text.value }),
      });
      await loadEscalations();
      showMessage("回答を返しました。「状態」を「対応済み」にすると、内容を確認できます。");
    } catch (err) { showMessage(err.message, true); send.disabled = false; }
  });
  form.append(text, send, cancel);
  td.append(open, form);
  return td;
}

async function loadEscalations() {
  try {
    const q = $("esc-status").value;
    const rows = await api(`/api/escalations${q ? `?status=${q}` : ""}`);
    const tbody = $("esc-list");
    tbody.replaceChildren();
    $("esc-empty").hidden = rows.length > 0;
    for (const r of rows) {
      const tr = el("tr");
      const sendText = r.sent.length ? r.sent.join("・") : "送信失敗";
      tr.append(el("td", "", r.created_at), el("td", "", r.username), el("td", "", r.question), el("td", "", r.note || "—"),
        el("td", r.sent.length ? "" : "status-error", sendText),
        el("td", "", r.status === "open" ? "対応待ち" : `対応済み(${r.resolved_by || ""} ${r.resolved_at || ""})`));
      tr.append(escalationAnswerCell(r));
      const td = el("td");
      if (r.status === "open") {
        const b = el("button", "plain-btn", "回答せずに対応済み");
        b.type = "button";
        b.addEventListener("click", async () => {
          try { await api(`/api/escalations/${r.id}/resolve`, { method: "POST" }); loadEscalations(); }
          catch (err) { showMessage(err.message, true); }
        });
        td.append(b);
      }
      tr.append(td);
      tbody.append(tr);
    }
  } catch (err) { showMessage(err.message, true); }
}
$("esc-status").addEventListener("change", loadEscalations);

// 回答の承認(管理者): 「要承認」のマニュアルを出典にした回答を確認して、承認・却下する。
async function loadApprovalBadge() {
  if (!isAdmin()) return;
  try {
    const n = (await api("/api/approvals/count")).pending;
    const b = $("approval-badge");
    b.textContent = String(n);
    b.hidden = !n;
  } catch (_) { /* 件数が出せなくても画面は使える */ }
}
async function loadApprovals() {
  try {
    const rows = await api(`/api/approvals?status=${$("apr-status").value}`);
    const ul = $("apr-list");
    ul.replaceChildren();
    $("apr-empty").hidden = rows.length > 0;
    for (const r of rows) {
      const li = el("li", "apr-item");
      li.append(el("div", "meta", `${r.created_at}・${r.username}・${r.channel}`), el("b", "", r.question), el("div", "apr-answer", r.answer));
      if (r.sources.length) li.append(el("div", "meta", `出典: ${r.sources.map((s) => s.manual_name + (s.page ? ` p.${s.page}` : "")).join("、")}`));
      if (r.status === "pending") {
        const note = el("textarea");
        note.rows = 2;
        note.maxLength = 500;
        note.placeholder = "コメント(却下のときは必須。質問した人に表示されます)";
        const ok = el("button", "", "承認する"), ng = el("button", "danger", "却下する");
        ok.type = ng.type = "button";
        const decide = async (kind) => {
          try {
            await api(`/api/approvals/${r.id}/${kind}`, {
              method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ comment: note.value }),
            });
            showMessage(kind === "approve" ? "承認しました。" : "却下しました。");
            loadApprovals();
          } catch (err) { showMessage(err.message, true); }
        };
        ok.addEventListener("click", () => decide("approve"));
        ng.addEventListener("click", () => decide("reject"));
        li.append(note, ok, " ", ng);
      } else {
        li.append(el("div", "meta", `${r.status === "approved" ? "承認" : "却下"}: ${r.reviewed_by} ${r.reviewed_at}${r.comment ? `・コメント: ${r.comment}` : ""}`));
      }
      ul.append(li);
    }
    loadApprovalBadge();
  } catch (err) { showMessage(err.message, true); }
}
$("apr-status").addEventListener("change", loadApprovals);

// マニュアル間の矛盾・重複(管理者): 検査して、未対応の項目を確認する。
async function loadConflictBadge() {
  if (!isAdmin()) return;
  try {
    const c = await api("/api/conflicts/count");
    const b = $("conflict-badge");
    b.textContent = String(c.open);
    b.hidden = !c.open;
    $("cf-last").textContent = c.last_scan ? `最後の検査: ${c.last_scan}` : "まだ検査していません。";
  } catch (_) { /* 件数が出せなくても画面は使える */ }
}
function cfPair(s, nameA, nameB) {
  const wrap = el("div", "cf-pair");
  const side = (name, text, page) => {
    const d = el("div");
    d.append(el("div", "meta", `${name}${page ? ` p.${page}` : ""}`), el("div", "cf-text", text));
    return d;
  };
  wrap.append(side(nameA, s.a, s.page_a), side(nameB, s.b, s.page_b));
  return wrap;
}
async function loadConflicts() {
  try {
    const rows = await api(`/api/conflicts?status=${$("cf-status").value}&kind=${$("cf-kind").value}`);
    const ul = $("cf-list");
    ul.replaceChildren();
    $("cf-empty").hidden = rows.length > 0;
    for (const r of rows) {
      const li = el("li", "cf-item");
      const isConflict = r.kind === "conflict";
      const head = el("div");
      head.append(el("span", `badge ${r.kind}`, isConflict ? "矛盾" : "重複"), " ", el("b", "", `${r.manual_a.name} ⇔ ${r.manual_b.name}`));
      li.append(head);
      if (isConflict) {
        li.append(el("div", "cf-reason", `AIの指摘: ${r.reason}`));
      } else {
        li.append(el("div", "meta", `重なっている文章 ${r.matches} か所(小さいほうのマニュアルの約 ${Math.round(r.overlap * 100)}%)`));
      }
      for (const s of r.samples) li.append(cfPair(s, r.manual_a.name, r.manual_b.name));
      if (r.status === "open") {
        const note = el("textarea");
        note.rows = 1;
        note.maxLength = 500;
        note.placeholder = "メモ(任意。問題なしにする理由など)";
        const ok = el("button", "danger plain", "問題なしにする");
        ok.type = "button";
        ok.addEventListener("click", async () => {
          try {
            await api(`/api/conflicts/${r.id}/dismiss`, {
              method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ comment: note.value }),
            });
            loadConflicts();
          } catch (err) { showMessage(err.message, true); }
        });
        li.append(note, ok);
      } else {
        const label = r.status === "dismissed" ? `問題なし: ${r.decided_by} ${r.decided_at}${r.comment ? `・メモ: ${r.comment}` : ""}` : `解消: ${r.decided_at}(次の検査で見つからなくなりました)`;
        li.append(el("div", "meta", label));
        if (r.status === "dismissed") {
          const re = el("button", "plain", "未対応に戻す");
          re.type = "button";
          re.addEventListener("click", async () => {
            try { await api(`/api/conflicts/${r.id}/reopen`, { method: "POST" }); loadConflicts(); }
            catch (err) { showMessage(err.message, true); }
          });
          li.append(re);
        }
      }
      ul.append(li);
    }
    loadConflictBadge();
  } catch (err) { showMessage(err.message, true); }
}
$("cf-status").addEventListener("change", loadConflicts);
$("cf-kind").addEventListener("change", loadConflicts);
$("cf-scan").addEventListener("click", async () => {
  const btn = $("cf-scan");
  btn.disabled = true;
  btn.textContent = "検査中…(数十秒かかることがあります)";
  try {
    const r = await api("/api/conflicts/scan", { method: "POST" });
    const box = $("cf-result");
    box.hidden = false;
    box.textContent = `${r.manuals}件のマニュアル(${r.chunks}か所の文章)を検査しました。重複 ${r.duplicates}件・矛盾の新規 ${r.new_conflicts}件(AIで判定した組: ${r.judged}、未判定: ${r.unjudged}、解消: ${r.resolved})。${r.note || ""}`;
    loadConflicts();
  } catch (err) { showMessage(err.message, true); }
  finally { btn.disabled = false; btn.textContent = "今すぐ検査する"; }
});

const MAX_TURNS = 3;
let conversation = [];
function renderConversation() {
  $("conv-note").hidden = conversation.length === 0;
  $("conv-text").textContent = `会話の続きとして質問します(直前の${conversation.length}件のやり取りを踏まえます)。`;
}
function resetConversation() {
  conversation = [];
  renderConversation();
}
$("conv-reset").addEventListener("click", () => {
  resetConversation();
  $("ask-result").hidden = true;
  $("question").value = "";
  $("question").focus();
});
$("ask-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearMessage();
  const btn = $("ask-btn");
  btn.disabled = true;
  btn.textContent = "回答を作成中...";
  try {
    const res = await fetch("/api/ask/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        question: $("question").value,
        manual_id: $("scope").value ? Number($("scope").value) : null,
        category: $("scope-category").value || null,
        previous_ids: conversation,
      }),
    });
    if (res.status === 401) {
      showLogin("ログインの有効期限が切れました。もう一度ログインしてください。");
      return;
    }
    if (!res.ok) {
      let detail = `エラーが発生しました(${res.status})`;
      try { const b = await res.json(); if (typeof b.detail === "string") detail = b.detail; } catch (_) { /* 既定の文言 */ }
      throw new Error(detail);
    }
    $("answer").textContent = "";
    $("sources").replaceChildren();
    $("related-box").hidden = true;
    $("ask-rating").replaceChildren();
    $("ask-escalate").hidden = true;
    $("faq-note").hidden = true;
    $("stale-box").hidden = true;
    $("ask-result").hidden = false;
    let finished = false;
    await readSSE(res, (event, data) => {
      if (event === "delta") {
        $("answer").textContent += data;
      } else if (event === "done") {
        finished = true;
        $("answer").textContent = data.answer; // 最終的な回答で置き換える
        renderSources($("sources"), data.sources);
        $("hl-hint").hidden = !data.sources.some((x) => (x.highlights || []).length);
        $("faq-note").hidden = !data.from_faq;
        renderStale(data.stale || []);
        const related = data.related || [];
        $("related-box").hidden = !related.length;
        renderSources($("related"), related);
        if (data.pending) { $("ask-escalate").hidden = true; }
        else { renderRating($("ask-rating"), data.id, null); showEscalate(data.id); }
        conversation = [...conversation, data.id].slice(-MAX_TURNS);
        renderConversation();
        $("question").value = ""; // 続けて質問しやすいように空にする
      } else if (event === "error") {
        throw new Error(data.detail || "回答の生成に失敗しました。");
      }
    });
    if (!finished) throw new Error("回答が途中で途切れました。もう一度お試しください。");
  } catch (err) {
    $("ask-result").hidden = true;
    showMessage(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "質問する";
  }
});

// ---- マニュアル ----
$("manual-q").addEventListener("input", () => loadManuals());
async function loadManuals() {
  try {
    const all = await api("/api/manuals");
    loadReviewNotify();
    const tbody = $("manual-list");
    tbody.replaceChildren();
    if (isAdmin()) fillUploadDepartments();
    const opts = [...new Set(all.map((x) => x.category).filter(Boolean))].sort();
    $("category-options").replaceChildren(...opts.map((c) => new Option(c)));
    // 絞り込み(ファイル名・分類の部分一致。大文字小文字は区別しない。未分類は「未分類」で探せる)
    const kw = $("manual-q").value.trim().toLowerCase();
    const list = kw ? all.filter((m) => `${m.filename} ${m.category || "未分類"}`.toLowerCase().includes(kw)) : all;
    $("manual-empty").hidden = list.length > 0;
    $("manual-empty").textContent = all.length && !list.length ? "条件に合うマニュアルはありません。" : "登録されたマニュアルはありません。";
    for (const m of list) {
      const tr = el("tr");
      tr.append(el("td", "", m.requires_approval ? `${m.filename}【要承認】` : m.filename), el("td", "", m.category || "未分類"),
        el("td", m.departments.length ? "" : "hint", m.departments.length ? m.departments.map((d) => d.name).join("、") : "全員"),
        el("td", "", m.file_type), el("td", "", formatSize(m.file_size)));
      const st = el("td", m.status === "error" ? "status-error" : "",
        m.status === "ready" ? `登録済み(${m.chunk_count}件に分割)` : `失敗: ${m.error_message || ""}`);
      tr.append(st, el("td", "", m.updated_at ? `${m.created_at}(更新: ${m.updated_at})` : m.created_at));
      const today = new Date(); today.setMinutes(today.getMinutes() - today.getTimezoneOffset());
      const t = today.toISOString().slice(0, 10);
      const dueCls = !m.review_due ? "" : m.review_due < t ? "due-over" : (new Date(m.review_due) - new Date(t)) / 864e5 <= 30 ? "due-soon" : "";
      tr.append(el("td", dueCls, m.review_due ? `${m.review_due}${dueCls === "due-over" ? "(期限切れ)" : ""}` : "—"));
      const td = el("td");
      const dl = el("a", "dl", "ダウンロード");
      dl.href = `/api/manuals/${m.id}/file`;
      td.append(dl, " ");
      if (isAdmin()) {
        const upd = el("button", "danger plain", "更新");
        upd.addEventListener("click", () => pickUpdateFile(m));
        td.append(upd, " ");
        const ver = el("button", "danger plain", `版(${m.version || 1})`);
        ver.addEventListener("click", () => showVersions(m));
        td.append(ver, " ");
        const due = el("button", "danger plain", "期限");
        due.addEventListener("click", () => changeReviewDue(m));
        td.append(due, " ");
        const done = el("button", "danger plain", "見直し完了");
        done.addEventListener("click", () => markReviewed(m));
        td.append(done, " ");
        const dep = el("button", "danger plain", "部署");
        dep.addEventListener("click", () => pickDepartments(
          `「${m.filename}」を見られる部署`, m.departments.map((d) => d.id),
          "何も選ばないと全員が見られます。選ぶと、その部署のメンバーと管理者だけが見られます。",
          async (ids) => {
            await api(`/api/manuals/${m.id}/departments`, {
              method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ department_ids: ids }),
            });
            showMessage("閲覧できる部署を変更しました。");
            loadManuals();
          }));
        td.append(dep, " ");
        const apr = el("button", "danger plain", m.requires_approval ? "承認不要にする" : "要承認にする");
        apr.addEventListener("click", async () => {
          const next = !m.requires_approval;
          if (!confirm(next
            ? `「${m.filename}」を「要承認」にします。このマニュアルを出典にした回答は、管理者が承認するまで質問した人に表示されなくなります。よろしいですか?`
            : `「${m.filename}」を承認不要に戻しますか?`)) return;
          try {
            await api(`/api/manuals/${m.id}/requires-approval`, {
              method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ requires_approval: next }),
            });
            loadManuals();
          } catch (err) { showMessage(err.message, true); }
        });
        td.append(apr, " ");
        const cat = el("button", "danger plain", "分類");
        cat.addEventListener("click", () => changeCategory(m));
        td.append(cat, " ");
        const del = el("button", "danger", "削除");
        del.addEventListener("click", async () => {
          if (!confirm(`「${m.filename}」を削除しますか?`)) return;
          try { await api(`/api/manuals/${m.id}`, { method: "DELETE" }); loadManuals(); }
          catch (err) { showMessage(err.message, true); }
        });
        td.append(del);
      }
      tr.append(td);
      tbody.append(tr);
    }
  } catch (err) { showMessage(err.message, true); }
}

// 版の履歴を表示する(古い版のダウンロード・その版に戻す)。
$("version-close").addEventListener("click", () => { $("version-panel").hidden = true; });
async function showVersions(m) {
  try {
    const list = await api(`/api/manuals/${m.id}/versions`);
    $("version-title").textContent = `「${m.filename}」の版の履歴`;
    const tbody = $("version-list");
    tbody.replaceChildren();
    for (const v of list) {
      const tr = el("tr");
      tr.append(el("td", "", v.current ? `版${v.version}(現在)` : `版${v.version}`), el("td", "", v.filename),
        el("td", "", formatSize(v.file_size)), el("td", "", v.uploaded_at), el("td", "", v.username));
      const td = el("td");
      if (v.current) {
        const dl = el("a", "dl", "ダウンロード");
        dl.href = `/api/manuals/${m.id}/file`;
        td.append(dl);
      } else {
        const dl = el("a", "dl", "ダウンロード");
        dl.href = `/api/manuals/${m.id}/versions/${v.version}/file`;
        td.append(dl, " ");
        const back = el("button", "danger plain", "この版に戻す");
        back.addEventListener("click", async () => {
          if (!confirm(`「${m.filename}」を版${v.version}(${v.filename})の内容に戻しますか?`)) return;
          clearMessage();
          showMessage("戻しています...");
          try {
            await api(`/api/manuals/${m.id}/versions/${v.version}/restore`, { method: "POST" });
            showMessage(`版${v.version}の内容に戻しました。`);
            $("version-panel").hidden = true;
            loadManuals();
          } catch (err) { showMessage(err.message, true); }
        });
        td.append(back);
      }
      // 1つ前の版との差分を見る(いちばん古い版には前の版がない)
      const idx = list.indexOf(v);
      const prev = list[idx + 1];
      if (prev) {
        const diffBtn = el("button", "plain", "前の版との差分");
        diffBtn.addEventListener("click", () => showDiff(m, prev.version, v.version));
        td.append(" ", diffBtn);
      }
      tr.append(td);
      tbody.append(tr);
    }
    $("diff-view").hidden = true;
    $("version-panel").hidden = false;
    $("version-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) { showMessage(err.message, true); }
}

// 2つの版の差分を表示する(追加は緑・削除は赤。行の中の変わった部分は濃く表示)。
async function showDiff(m, fromV, toV) {
  try {
    clearMessage();
    const d = await api(`/api/manuals/${m.id}/diff?from_version=${fromV}&to_version=${toV}`);
    $("diff-title").textContent = `版${fromV} → 版${toV} の差分`;
    $("diff-summary").textContent = d.changed ? `追加 ${d.added} 件・削除 ${d.removed} 件` : "内容に違いはありません(ファイルだけが差し替えられています)。";
    const box = $("diff-rows");
    box.replaceChildren();
    for (const r of d.rows) {
      if (r.kind === "skip") { box.append(el("div", "d-skip", `… 変更なし ${r.count} 件 …`)); continue; }
      const row = el("div", `d-row d-${r.kind}`);
      for (const seg of r.segments) {
        if (seg.changed && (r.kind === "add" || r.kind === "del")) row.append(el("mark", "", seg.text));
        else row.append(document.createTextNode(seg.text));
      }
      if (r.page) row.append(el("span", "d-page", `p.${r.page}`));
      box.append(row);
    }
    $("diff-view").hidden = false;
    $("diff-view").scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) { showMessage(err.message, true); }
}

// 分類を変更する(空にすると未分類)。
async function changeCategory(m) {
  const input = prompt(`「${m.filename}」の分類を入力してください(30文字以内・空欄で未分類)`, m.category || "");
  if (input === null) return;
  clearMessage();
  try {
    await api(`/api/manuals/${m.id}/category`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category: input }),
    });
    showMessage("分類を変更しました。");
    loadManuals();
  } catch (err) { showMessage(err.message, true); }
}

// 登録済みマニュアルを新しいファイルで差し替える(ファイルを選ぶと、確認してから送信)。
function pickUpdateFile(m) {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = ".pdf,.docx,.txt";
  input.addEventListener("change", async () => {
    const f = input.files[0];
    if (!f) return;
    if (!confirm(`「${m.filename}」を「${f.name}」の内容に差し替えますか?`)) return;
    clearMessage();
    showMessage("更新中です...");
    try {
      const fd = new FormData();
      fd.append("file", f);
      await api(`/api/manuals/${m.id}`, { method: "PUT", body: fd });
      showMessage(`「${f.name}」の内容に更新しました。`);
      loadManuals();
    } catch (err) { showMessage(err.message, true); }
  });
  input.click();
}

$("upload-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearMessage();
  const btn = $("upload-btn");
  btn.disabled = true;
  btn.textContent = "登録中...";
  try {
    const fd = new FormData();
    fd.append("file", $("file").files[0]);
    fd.append("category", $("upload-category").value);
    fd.append("department_ids", [...$("upload-depts").selectedOptions].map((o) => o.value).join(","));
    const m = await api("/api/manuals", { method: "POST", body: fd });
    if (m.status === "error") showMessage(`解析に失敗しました: ${m.error_message}`, true);
    else showMessage(`「${m.filename}」を登録しました。`);
    $("upload-form").reset();
    loadManuals();
  } catch (err) {
    showMessage(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "登録する";
  }
});

// ---- 履歴 ----
$("history-csv").addEventListener("click", () => {
  const params = new URLSearchParams();
  if ($("history-q").value.trim()) params.set("q", $("history-q").value.trim());
  if ($("history-rating").value) params.set("rating", $("history-rating").value);
  window.location.href = "/api/history/export.csv" + (params.toString() ? `?${params}` : ""); // 現在の絞り込み条件で出力
});
$("history-filter").addEventListener("submit", (e) => { e.preventDefault(); clearMessage(); loadHistory(); });
async function loadHistory() {
  $("history-detail").hidden = true;
  try {
    const params = new URLSearchParams();
    if ($("history-q").value.trim()) params.set("q", $("history-q").value.trim());
    if ($("history-rating").value) params.set("rating", $("history-rating").value);
    const list = await api("/api/history" + (params.toString() ? `?${params}` : ""));
    const ul = $("history-list");
    ul.replaceChildren();
    $("history-empty").hidden = list.length > 0;
    $("history-empty").textContent = params.toString() ? "条件に合う履歴はありません。" : "質問履歴はありません。";
    for (const h of list) {
      const li = el("li");
      const main = el("div", "h-main");
      const q = el("button", "link h-q", h.question);
      q.addEventListener("click", () => showHistory(h.id));
      const meta = el("div", "meta", `${h.created_at}・出典${h.source_count}件`);
      if (h.approval_status === "pending") meta.append(el("span", "badge pending", "担当者が確認中"));
      if (h.approval_status === "rejected") meta.append(el("span", "badge rejected", "公開されませんでした"));
      if (h.escalation_unread) {
        const unread = el("span", "badge answered", "担当者から回答(未読)");
        unread.dataset.unread = h.id;
        meta.append(unread);
      } else if (h.escalation_status === "answered") meta.append(el("span", "badge answered", "担当者が回答"));
      else if (h.escalation_status === "open") meta.append(el("span", "badge pending", "担当者に確認中"));
      if (h.rating) meta.append(el("span", `badge ${h.rating}`, h.rating === "good" ? "役に立った" : "役に立たなかった"));
      main.append(q, meta);
      const del = el("button", "danger", "削除");
      del.addEventListener("click", async () => {
        if (!confirm("この履歴を削除しますか?")) return;
        try { await api(`/api/history/${h.id}`, { method: "DELETE" }); loadHistory(); }
        catch (err) { showMessage(err.message, true); }
      });
      li.append(main, del);
      ul.append(li);
    }
  } catch (err) { showMessage(err.message, true); }
}

// 評価を変えたあと、詳細は開いたまま一覧のバッジだけ更新する。
async function loadHistoryKeepDetail() {
  const open = !$("history-detail").hidden;
  await loadHistory();
  $("history-detail").hidden = !open;
}

async function showHistory(id) {
  clearMessage();
  try {
    const d = await api(`/api/history/${id}`);
    $("detail-date").textContent = d.created_at;
    $("detail-question").textContent = d.question;
    $("detail-answer").textContent = d.answer;
    renderSources($("detail-sources"), d.sources);
    if (d.approval_status === "pending" || d.approval_status === "rejected") $("detail-rating").replaceChildren();
    else renderRating($("detail-rating"), d.id, d.rating, loadHistoryKeepDetail);
    renderDetailEscalations(d.escalations || []);
    if ((d.escalations || []).some((x) => x.answer)) markAnswerRead(id);
    $("history-detail").hidden = false;
    $("history-detail").scrollIntoView({ behavior: "smooth" });
  } catch (err) { showMessage(err.message, true); }
}

function renderDetailEscalations(list) {
  const box = $("detail-escalations");
  box.replaceChildren();
  box.hidden = !list.length;
  if (list.length) box.append(el("h3", "", "担当者への転送"));
  for (const x of list) {
    box.append(el("p", "meta", `${x.created_at} に転送${x.note ? `・補足: ${x.note}` : ""}`));
    if (x.answer) box.append(el("div", "answer", x.answer), el("p", "meta", `担当者の回答(${x.answered_at})`));
    else box.append(el("p", "hint", x.status === "open" ? "担当者の回答を待っています。" : "担当者が対応済みにしました(画面での回答はありません)。"));
  }
}

// 回答を開いたら、一覧の「未読」表示と未読の件数を更新する(一覧は読み直さず、詳細を開いたままにする)。
function markAnswerRead(id) {
  const badge = document.querySelector(`[data-unread="${id}"]`);
  if (badge) { badge.textContent = "担当者が回答"; delete badge.dataset.unread; }
  loadAnswerBadge();
}

// ---- 回答の評価の集計(管理者のみ) ----
async function loadUsage() {
  const u = await api("/api/feedback/usage");
  const stats = $("us-stats");
  stats.replaceChildren();
  for (const [label, value] of [
    ["質問の総数", u.total], ["直近7日の質問", u.last7], ["直近30日の質問", u.last30],
    ["直近30日の利用者", u.active_users30], ["直近30日の回答不可", u.unanswered30],
  ]) {
    const box = el("div", "stat");
    box.append(el("b", "", String(value)), el("span", "meta", label));
    stats.append(box);
  }
  const tbody = $("us-daily");
  tbody.replaceChildren();
  for (const d of [...u.daily].reverse()) { // 新しい日が上
    const tr = el("tr");
    tr.append(el("td", "", d.date), el("td", "", String(d.count)));
    tbody.append(tr);
  }
  const top = $("us-top");
  top.replaceChildren();
  for (const t of u.top_users) top.append(el("li", "", `${t.username}: ${t.count}件`));
  if (!u.top_users.length) top.append(el("li", "meta", "まだ質問がありません。"));
}

const yen = (n) => `約${Number(n).toLocaleString("ja-JP")}円`;

async function loadCost() {
  const c = await api("/api/feedback/cost");
  const warn = $("cost-warn");
  warn.hidden = !(c.over_budget || c.may_exceed_budget);
  if (c.over_budget) warn.textContent = `今月の料金の目安が、予算(${c.budget_jpy.toLocaleString("ja-JP")}円)に達しています。`;
  else if (c.may_exceed_budget) warn.textContent = `このペースだと、月末までに予算(${c.budget_jpy.toLocaleString("ja-JP")}円)を超える見込みです。`;
  const stats = $("cost-stats");
  stats.replaceChildren();
  const items = [["今月の料金", yen(c.this_month.cost_jpy)], ["今月の月末までの見込み", yen(c.projected_jpy)],
                 ["累計の料金", yen(c.overall.cost_jpy)]];
  if (c.budget_jpy) items.push(["月の予算", `${c.budget_jpy.toLocaleString("ja-JP")}円`]);
  for (const [label, value] of items) {
    const box = el("div", "stat");
    box.append(el("b", "", value), el("span", "meta", label));
    stats.append(box);
  }
  const kinds = $("cost-kinds");
  kinds.replaceChildren();
  for (const k of c.this_month.by_kind) {
    const tr = el("tr");
    tr.append(el("td", "", k.label), el("td", "", String(k.calls)), el("td", "", k.input_tokens.toLocaleString("ja-JP")),
              el("td", "", k.output_tokens.toLocaleString("ja-JP")), el("td", "", yen(k.cost_jpy)));
    kinds.append(tr);
  }
  const months = $("cost-months");
  months.replaceChildren();
  for (const m of c.monthly) {
    const tr = el("tr");
    tr.append(el("td", "", m.month), el("td", "", String(m.calls)), el("td", "", yen(m.cost_jpy)));
    months.append(tr);
  }
  if (!c.monthly.length) { const tr = el("tr"); tr.append(el("td", "meta", "まだ記録がありません。")); months.append(tr); }
  $("cost-note").textContent = `記録したトークン数に設定の単価(1ドル=${c.usd_jpy}円で換算)を掛けた概算で、実際の請求額とは異なります。確定額はOpenAIの管理画面で確認してください。この機能を入れる前の分は含まれません。`;
}

async function loadManualUsage() {
  const rows = await api("/api/feedback/manual-usage");
  const tbody = $("mu-list");
  tbody.replaceChildren();
  $("mu-empty").hidden = rows.length > 0;
  for (const m of rows) {
    const tr = el("tr");
    tr.append(
      el("td", "", m.manual_name), el("td", "", m.category || "未分類"),
      el("td", m.total === 0 ? "audit-failed" : "", String(m.last30)), el("td", "", String(m.total)),
      el("td", "", m.last_cited_at || "まだ使われていません"),
    );
    tbody.append(tr);
  }
}

// ---- 利用状況ダッシュボード(管理者のみ) ----
function deltaText(cur, prev, unit = "") {
  if (cur === null || prev === null) return "前の期間と比較できません";
  const d = Math.round((cur - prev) * 10) / 10;
  return `前の期間より ${d > 0 ? "+" : ""}${d}${unit}`;
}

function renderBars(box, items, emptyText) {
  box.replaceChildren();
  if (!items.length) { box.append(el("p", "meta", emptyText)); return; }
  const max = Math.max(...items.map((i) => i.count), 1);
  for (const i of items) {
    const row = el("div", "hbar");
    const track = el("div", "track");
    const fill = el("div", "fill");
    fill.style.width = `${Math.max(2, (i.count / max) * 100)}%`;
    track.append(fill);
    const name = el("span", "name", i.label || i.name);
    name.title = i.label || i.name;
    row.append(name, track, el("span", "num", String(i.count)));
    box.append(row);
  }
}

async function loadDashboard() {
  try {
    const d = await api(`/api/dashboard?days=${$("dash-days").value}`);
    const c = d.current, p = d.previous;
    const pct = (v) => (v === null ? "—" : `${v}%`);
    const kpis = $("dash-kpis");
    kpis.replaceChildren();
    for (const [label, value, delta] of [
      ["質問数", String(c.questions), deltaText(c.questions, p.questions, "件")],
      ["利用者数", String(c.users), deltaText(c.users, p.users, "人")],
      ["回答できた割合", pct(c.answer_rate), deltaText(c.answer_rate, p.answer_rate, "ポイント")],
      ["「役に立った」の割合", pct(c.good_rate), c.good + c.bad ? `評価${c.good + c.bad}件中。${deltaText(c.good_rate, p.good_rate, "ポイント")}` : "まだ評価がありません"],
      ["FAQで答えた質問", String(c.faq), deltaText(c.faq, p.faq, "件")],
    ]) {
      const box = el("div", "kpi");
      box.append(el("b", "", value), el("span", "meta", label), el("span", "delta", delta));
      kpis.append(box);
    }
    const chart = $("dash-chart");
    chart.replaceChildren();
    const max = Math.max(...d.daily.map((x) => x.count), 0);
    if (!max) chart.append(el("span", "chart-empty", "この期間の質問はまだありません。"));
    else for (const x of d.daily) {
      const col = el("div", "col");
      col.title = `${x.date}: ${x.count}件(回答できなかった ${x.unanswered}件)`;
      const un = el("div", "seg unanswered"), ok = el("div", "seg answered");
      un.style.height = `${(x.unanswered / max) * 100}%`;
      ok.style.height = `${((x.count - x.unanswered) / max) * 100}%`;
      col.append(un, ok);
      chart.append(col);
    }
    const tbody = $("dash-table");
    tbody.replaceChildren();
    for (const x of [...d.daily].reverse()) {
      const tr = el("tr");
      tr.append(el("td", "", x.date), el("td", "", String(x.count)), el("td", "", String(x.unanswered)));
      tbody.append(tr);
    }
    renderBars($("dash-channels"), d.channels, "まだ質問がありません。");
    renderBars($("dash-depts"), d.departments, "まだ質問がありません。");
    const un = $("dash-unanswered");
    un.replaceChildren();
    for (const g of d.unanswered_top) un.append(el("li", "", `${g.question}(${g.count}回・${g.users}人)`));
    if (!d.unanswered_top.length) un.append(el("li", "meta", "対応が必要な「回答できなかった質問」はありません。"));
    const m = d.manuals, ml = $("dash-manuals");
    ml.replaceChildren();
    ml.append(el("li", "", `登録中のマニュアル: ${m.total}件`));
    ml.append(el("li", m.overdue ? "audit-failed" : "", `見直し期限切れ: ${m.overdue}件 / 30日以内に期限: ${m.soon}件`));
    ml.append(el("li", "", `直近30日、一度も回答の出典にされていないマニュアル: ${m.unused30}件${m.unused_list.length ? `(例: ${m.unused_list.join("、")})` : ""}`));
    const k = d.cost;
    const cost = $("dash-cost");
    cost.textContent = `${yen(k.this_month_jpy)}(月末までの見込み ${yen(k.projected_jpy)}${k.budget_jpy ? `・予算 ${k.budget_jpy.toLocaleString("ja-JP")}円` : ""})`;
    cost.className = k.over_budget || k.may_exceed_budget ? "hint audit-failed" : "hint";
  } catch (err) { showMessage(err.message, true); }
}
$("dash-days").addEventListener("change", loadDashboard);

// 週次レポート(Slack / Teams)の設定状況と、今すぐ送るボタン。
async function loadWeeklyReport() {
  try {
    const s = await api("/api/dashboard/weekly-report");
    const can = s.channels.length > 0;
    $("wr-send").hidden = !can;
    $("wr-status").textContent = !can
      ? "週次レポート: 通知先が未設定です(.env に Slack / Teams のWebhook URLを設定してください)。"
      : s.enabled
        ? `週次レポート: ${s.channels.join("・")}に${s.schedule}に送信(最後に送った日時: ${s.last_sent || "まだ送っていません"})`
        : `週次レポート: 自動送信は無効です(.env の WEEKLY_REPORT_ENABLED=true で有効)。最後に送った日時: ${s.last_sent || "まだ送っていません"}`;
  } catch (err) { $("wr-status").textContent = ""; }
}
$("wr-send").addEventListener("click", async () => {
  const btn = $("wr-send");
  btn.disabled = true;
  clearMessage();
  try {
    const r = await api("/api/dashboard/weekly-report/send", { method: "POST" });
    const failed = Object.entries(r.failed).map(([c, why]) => `${c}: ${why}`);
    if (failed.length) showMessage(`送信できなかった通知先があります(${failed.join(" / ")})。${r.sent.length ? `送れたのは ${r.sent.join("・")} です。` : ""}`, true);
    else showMessage(`${r.sent.join("・")} に送信しました。`);
    loadWeeklyReport();
  } catch (err) { showMessage(err.message, true); }
  finally { btn.disabled = false; }
});

async function loadFeedback() {
  try {
    await loadCost();
    await loadUsage();
    await loadManualUsage();
    const s = await api("/api/feedback/summary");
    const stats = $("fb-stats");
    stats.replaceChildren();
    const rated = s.good + s.bad;
    const items = [
      ["回答の総数", s.total], ["役に立った", s.good], ["役に立たなかった", s.bad], ["未評価", s.unrated],
      ["満足率", rated ? `${Math.round((s.good / rated) * 100)}%` : "-"],
    ];
    for (const [label, value] of items) {
      const box = el("div", "stat");
      box.append(el("b", "", String(value)), el("span", "meta", label));
      stats.append(box);
    }
    const tbody = $("fb-manuals");
    tbody.replaceChildren();
    $("fb-manuals-empty").hidden = s.by_manual.length > 0;
    for (const m of s.by_manual) {
      const tr = el("tr");
      tr.append(el("td", "", m.manual_name), el("td", "", String(m.good)), el("td", "", String(m.bad)));
      tbody.append(tr);
    }
    const ul = $("fb-bad");
    ul.replaceChildren();
    $("fb-empty").hidden = s.recent_bad.length > 0;
    $("fb-bad-title").textContent = s.bad > s.recent_bad.length
      ? `「役に立たなかった」と評価された回答(新しい順・全${s.bad}件中 ${s.recent_bad.length}件)`
      : `「役に立たなかった」と評価された回答(新しい順・全${s.bad}件)`;
    for (const b of s.recent_bad) {
      const li = el("li");
      const main = el("div", "h-main");
      main.append(el("div", "h-q", b.question), el("div", "meta", `${b.username}・${b.created_at}`),
        el("div", "meta clamp", b.answer),
        el("div", "meta", b.sources.length ? `出典: ${b.sources.join("、")}` : "出典なし"));
      li.append(main, faqButton(b.question));
      ul.append(li);
    }
    const groups = await api("/api/feedback/unanswered/grouped");
    const gBody = $("ung-list");
    gBody.replaceChildren();
    $("ung-empty").hidden = groups.length > 0;
    for (const g of groups) {
      const tr = el("tr");
      const qTd = el("td", "", g.question);
      const result = el("div", "meta");
      qTd.append(result);
      tr.append(qTd, el("td", "", String(g.count)), el("td", "", String(g.users)), el("td", "", g.last_at));
      const act = el("td");
      const re = el("button", "danger plain", "再チェック");
      re.type = "button";
      re.addEventListener("click", () => recheckUnanswered(g.question, re, result));
      const done = el("button", "danger plain", "対応済み");
      done.type = "button";
      done.addEventListener("click", () => unansweredAction("resolve", g.question, "対応済みにしました。"));
      const dr = el("button", "danger plain", "下書きを作る");
      dr.type = "button";
      dr.addEventListener("click", () => makeDraft(g.question, dr));
      act.append(re, " ", dr, " ", done, " ", faqButton(g.question));
      tr.append(act);
      gBody.append(tr);
    }
    const resolved = await api("/api/feedback/unanswered/resolved");
    $("ung-resolved-box").hidden = !resolved.length;
    $("ung-resolved").replaceChildren(...resolved.map((r) => {
      const li = el("li");
      const main = el("div", "h-main");
      main.append(el("div", "h-q", r.question), el("div", "meta", `対応済み: ${r.resolved_at}`));
      const back = el("button", "danger plain", "一覧に戻す");
      back.type = "button";
      back.addEventListener("click", () => unansweredAction("restore", r.question, "一覧に戻しました。"));
      li.append(main, back);
      return li;
    }));
    const un = await api("/api/feedback/unanswered");
    $("fb-un-title").textContent = `回答できなかった質問(資料が見つからなかったもの・新しい順・全${un.total}件)`;
    const unUl = $("fb-un");
    unUl.replaceChildren();
    $("fb-un-empty").hidden = un.items.length > 0;
    for (const u of un.items) {
      const li = el("li");
      const main = el("div", "h-main");
      main.append(el("div", "h-q", u.question), el("div", "meta", `${u.username}・${u.created_at}`));
      const result = el("div", "meta");
      main.append(result);
      const re = el("button", "danger plain", "再チェック");
      re.type = "button";
      re.addEventListener("click", () => recheckUnanswered(u.question, re, result));
      const done = el("button", "danger plain", "対応済み");
      done.type = "button";
      done.addEventListener("click", () => unansweredAction("resolve", u.question, "対応済みにしました。"));
      const dr = el("button", "danger plain", "下書きを作る");
      dr.type = "button";
      dr.addEventListener("click", () => makeDraft(u.question, dr));
      li.append(main, re, " ", dr, " ", done, " ", faqButton(u.question));
      unUl.append(li);
    }
  } catch (err) { showMessage(err.message, true); }
}

// 回答できなかった質問を「対応済み」にする / 一覧に戻す。
async function unansweredAction(action, question, doneMessage) {
  clearMessage();
  try {
    await api(`/api/feedback/unanswered/${action}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question }),
    });
    showMessage(doneMessage);
    loadFeedback();
  } catch (err) { showMessage(err.message, true); }
}

// 今のマニュアルに、この質問の答えになりそうな資料があるかを調べる(検索のみ)。
async function recheckUnanswered(question, btn, out) {
  btn.disabled = true;
  out.textContent = "調べています…";
  try {
    const r = await api("/api/feedback/unanswered/recheck", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question }),
    });
    const names = [...new Set(r.sources.map((s) => (s.page != null ? `${s.manual_name} p.${s.page}` : s.manual_name)))];
    out.textContent = r.found
      ? `✔ 答えになりそうな資料が見つかりました: ${names.join("、")}`
      : `✖ まだ見つかりません${names.length ? `(近い資料: ${names.join("、")})` : ""}`;
  } catch (err) {
    out.textContent = "";
    showMessage(err.message, true);
  } finally { btn.disabled = false; }
}

// 回答できなかった質問から、マニュアルの下書きを作る(AIを1回呼ぶ)。登録は、編集して【要記入】を埋めてから。
const PLACEHOLDER = "【要記入";
const countPlaceholders = (t) => t.split(PLACEHOLDER).length - 1;

function updateDraftLeft() {
  const n = countPlaceholders($("draft-body").value);
  $("draft-left").textContent = n ? `【要記入】があと${n}か所残っています。` : "【要記入】はすべて埋まりました。";
  $("draft-save").disabled = n > 0;
}
$("draft-body").addEventListener("input", updateDraftLeft);

async function makeDraft(question, btn) {
  clearMessage();
  btn.disabled = true;
  const label = btn.textContent;
  btn.textContent = "作成中…";
  try {
    const d = await api("/api/feedback/unanswered/draft", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question }),
    });
    $("draft-question").textContent = `質問: ${d.question}`;
    $("draft-title").value = d.title;
    $("draft-body").value = d.body;
    $("draft-category").value = "";
    const names = [...new Set(d.related.map((s) => s.manual_name))];
    $("draft-related").textContent = names.length ? `参考にした近い資料: ${names.join("、")}` : "近い既存資料はありませんでした。";
    updateDraftLeft();
    $("draft-form").hidden = false;
    $("draft-form").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) { showMessage(err.message, true); }
  finally { btn.disabled = false; btn.textContent = label; }
}

$("draft-cancel").addEventListener("click", () => { $("draft-form").hidden = true; });
$("draft-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearMessage();
  $("draft-save").disabled = true;
  try {
    const m = await api("/api/feedback/unanswered/draft/register", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: $("draft-title").value, body: $("draft-body").value, category: $("draft-category").value }),
    });
    $("draft-form").hidden = true;
    showMessage(m.status === "ready"
      ? `「${m.filename}」を登録しました。質問を「再チェック」して、答えが見つかるか確かめてください。`
      : `登録に失敗しました: ${m.error_message || ""}`, m.status !== "ready");
    loadFeedback();
  } catch (err) { showMessage(err.message, true); }
  finally { updateDraftLeft(); }
});


// ---- 検索精度(評価データの自動蓄積・定期チェック。管理者のみ) ----
const pct = (x) => `${Math.round(x * 100)}%`;
const postJson = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });

function renderEvalResult(r) {
  const box = $("ev-result");
  box.replaceChildren();
  if (!r) return;
  box.append(el("p", "meta", `実行: ${r.ran_at}${r.auto ? "(自動)" : ""} / 評価した質問: 答えがある${r.answerable}件・資料にない${r.unanswerable}件`));
  const tbl = el("table"), head = el("tr");
  for (const h of ["方式", "ヒット率", "1位", "MRR", "誤検出"]) head.append(el("th", "", h));
  tbl.append(head);
  for (const x of r.scores.filter((x) => x.name.startsWith("ハイブリッド") || x.name === "キーワードのみ")) {
    const tr = el("tr");
    tr.append(el("td", "", x.name), el("td", "", pct(x.hit_rate)), el("td", "", pct(x.top1_rate)), el("td", "", x.mrr.toFixed(2)), el("td", "", x.fp_rate == null ? "-" : pct(x.fp_rate)));
    tbl.append(tr);
  }
  box.append(tbl);
  if (r.regress.length) {
    box.append(el("p", "message error", "基準値より悪化しています:"));
    const ul = el("ul");
    for (const x of r.regress) ul.append(el("li", "", x));
    box.append(ul);
    if (r.notified.length) box.append(el("p", "meta", `${r.notified.join("・")}に通知しました。`));
  } else {
    box.append(el("p", "meta", "基準値からの悪化はありません。"));
  }
  for (const n of r.notes) box.append(el("p", "meta", n));
  if (r.misses.length) {
    box.append(el("p", "meta", `正解が見つからなかった質問(${r.misses.length}件):`));
    const ul = el("ul");
    for (const m of r.misses) ul.append(el("li", "meta", m));
    box.append(ul);
  }
}

function evalCaseItem(c) {
  const li = el("li"), main = el("div", "h-main");
  main.append(el("div", "h-q", c.question));
  const meta = c.origin === "manual" ? "追加: 管理者" : `高評価の回答から・出典: ${c.manual_name || "不明"}`;
  main.append(el("div", "meta", `${meta}・${c.created_at}`));
  if (c.context) main.append(el("div", "meta clamp", `根拠の文: ${c.context}`));
  const ta = el("textarea");
  ta.rows = 2; ta.maxLength = 500; ta.value = c.expect.join("\n");
  ta.title = "正解の資料に含まれる文言(1行に1つ。空なら資料にない質問)";
  const act = el("div", "row");
  const btn = (label, fn) => { const b = el("button", "danger plain", label); b.type = "button"; b.addEventListener("click", fn); act.append(b, " "); };
  const expectOf = () => ta.value.split("\n").map((x) => x.trim()).filter(Boolean);
  if (c.status === "candidate") {
    main.append(el("div", "meta", "正解の文言(1行に1つ):"), ta);
    btn("採用", () => evalAction(`/api/eval/cases/${c.id}/approve`, { expect: expectOf() }, "採用しました。"));
    btn("不採用", () => evalAction(`/api/eval/cases/${c.id}/reject`, null, "不採用にしました。"));
  } else {
    main.append(el("div", "meta", c.expect.length ? `正解の文言: ${c.expect.join(" / ")}` : "資料にない質問(何も見つからなければ正解)"));
    btn("候補に戻す", () => evalAction(`/api/eval/cases/${c.id}/reset`, null, "候補に戻しました。"));
  }
  btn("削除", () => { if (confirm("この評価データを削除しますか?")) evalAction(`/api/eval/cases/${c.id}`, null, "削除しました。", "DELETE"); });
  li.append(main, act);
  return li;
}

async function evalAction(path, body, doneMessage, method = "POST") {
  clearMessage();
  try {
    if (method === "DELETE") await api(path, { method });
    else await postJson(path, body);
    showMessage(doneMessage);
    loadEvals(false);
  } catch (err) { showMessage(err.message, true); }
}

async function loadEvals(collect = true) {
  try {
    if (collect) await api("/api/eval/collect", { method: "POST" }); // 機能の追加前に評価された回答も拾う
    const [st, cases] = await Promise.all([api("/api/eval/status"), api("/api/eval/cases")]);
    const stats = $("ev-stats");
    stats.replaceChildren();
    for (const [label, n] of [["確認待ち", st.counts.candidate], ["採用", st.counts.approved], ["不採用", st.counts.rejected]]) {
      const d = el("div", "stat"); d.append(el("b", "", String(n)), document.createTextNode(label)); stats.append(d);
    }
    const ch = st.notify_channels.length ? `悪化の通知先: ${st.notify_channels.join("・")}` : "悪化の通知先は未設定(.env の REVIEW_NOTIFY_*)";
    $("ev-status").textContent = `${st.auto_enabled ? `${st.interval_days}日ごとに自動でチェック(答えがある採用データが${st.min_cases}件以上のとき)` : "自動チェックは無効(.env の EVAL_RUN_ENABLED=true で有効)"} / ${ch} / `
      + (st.baseline ? `基準値: ${st.baseline.saved_at}(答えがある${st.baseline.answerable}件)` : "基準値: 未設定(最初のチェックの結果が基準値になります)");
    renderEvalResult(st.last);
    const by = (s) => cases.filter((c) => c.status === s);
    const fill = (id, list) => $(id).replaceChildren(...list.map(evalCaseItem));
    fill("ev-candidates", by("candidate")); fill("ev-approved", by("approved")); fill("ev-rejected", by("rejected"));
    $("ev-empty").hidden = by("candidate").length > 0;
  } catch (err) { showMessage(err.message, true); }
}

$("ev-run").addEventListener("click", async () => {
  clearMessage();
  const b = $("ev-run");
  b.disabled = true; b.textContent = "チェックしています…";
  try { renderEvalResult(await postJson("/api/eval/run")); loadEvals(false); }
  catch (err) { showMessage(err.message, true); }
  finally { b.disabled = false; b.textContent = "今すぐチェックする"; }
});
$("ev-baseline").addEventListener("click", async () => {
  clearMessage();
  try { await postJson("/api/eval/baseline"); showMessage("今回の結果を基準値にしました。"); loadEvals(false); }
  catch (err) { showMessage(err.message, true); }
});
$("ev-export").addEventListener("click", () => { window.location.href = "/api/eval/export.json"; });
$("ev-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearMessage();
  try {
    await postJson("/api/eval/cases", { question: $("ev-q").value, expect: $("ev-expect").value.split("\n").map((x) => x.trim()).filter(Boolean) });
    $("ev-q").value = ""; $("ev-expect").value = "";
    showMessage("評価データを追加しました。");
    loadEvals(false);
  } catch (err) { showMessage(err.message, true); }
});

// ---- 操作ログ(管理者のみ) ----
const AUDIT_LABELS = {
  login: "ログイン", sso_login: "ログイン(SSO)", login_failed: "ログイン失敗", logout: "ログアウト", password_change: "パスワード変更(本人)",
  user_create: "ユーザー追加", user_email: "メールアドレス設定", password_reset: "パスワードリセット(管理者)", user_delete: "ユーザー削除",
  manual_upload: "マニュアル登録", manual_update: "マニュアル更新", manual_delete: "マニュアル削除", manual_category: "マニュアル分類変更", manual_restore: "マニュアルを前の版に戻す", manual_review_due: "見直し期限の変更", manual_departments: "マニュアルの閲覧部署の変更", user_departments: "ユーザーの所属部署の変更",
  department_create: "部署の追加", department_rename: "部署名の変更", department_delete: "部署の削除", manual_import: "自動取り込み", faq_create: "FAQの追加", faq_update: "FAQの変更", faq_delete: "FAQの削除", faq_enabled: "FAQの有効/無効", faq_suggest_dismiss: "FAQ候補の除外", faq_suggest_restore: "FAQ候補を戻す",
  manual_review_done: "マニュアルの見直し完了", manual_draft: "マニュアルの下書きを作成", unanswered_resolve: "回答できなかった質問を対応済みに", unanswered_restore: "回答できなかった質問を一覧に戻す",
  eval_case_add: "評価データの追加", eval_case_approve: "評価データの採用", eval_case_reject: "評価データの不採用", eval_case_delete: "評価データの削除", eval_run: "検索精度のチェック", eval_baseline: "検索精度の基準値の更新",
  escalate: "担当者へ質問を転送", escalate_resolve: "転送した質問を対応済みに", escalate_answer: "転送した質問に回答", answer_notify: "質問者への通知",
  ask: "質問", manual_view: "マニュアルを開く・ダウンロード", manual_version_download: "古い版のダウンロード", manual_diff: "版の差分を見る", manual_requires_approval: "要承認の設定の変更", answer_approve: "回答を承認", answer_reject: "回答を却下", weekly_report: "週次レポートの送信",
  conflict_scan: "マニュアルの矛盾・重複の検査", conflict_dismiss: "矛盾・重複を問題なしに", conflict_reopen: "矛盾・重複を未対応に戻す",
  account_locked: "アカウントのロック(失敗の連続)", user_unlock: "ロック解除(管理者)", user_disable: "ユーザー停止", user_enable: "ユーザー再開", backup: "バックアップの作成", backup_auto: "自動バックアップ", backup_verify: "バックアップの検査",
};
const AUDIT_PAGE = 100;
let auditOffset = 0;

for (const [value, label] of Object.entries(AUDIT_LABELS)) $("audit-action").append(new Option(label, value));
function auditParams() {
  const q = new URLSearchParams();
  for (const [key, id] of [["action", "audit-action"], ["username", "audit-user"], ["keyword", "audit-keyword"],
                           ["date_from", "audit-from"], ["date_to", "audit-to"]]) {
    const v = $(id).value.trim();
    if (v) q.set(key, v);
  }
  return q;
}
$("audit-action").addEventListener("change", () => loadAudit(true));
$("audit-search").addEventListener("click", () => loadAudit(true));
for (const id of ["audit-user", "audit-keyword"]) $(id).addEventListener("keydown", (e) => { if (e.key === "Enter") loadAudit(true); });
for (const id of ["audit-from", "audit-to"]) $(id).addEventListener("change", () => loadAudit(true));
$("audit-verify").addEventListener("click", async () => {
  const out = $("audit-verify-result");
  try {
    const r = await api("/api/audit/verify");
    out.hidden = false;
    out.className = r.ok ? "hint" : "hint audit-failed";
    out.textContent = r.ok
      ? `異常は見つかりませんでした(確認した記録: ${r.checked}件${r.legacy ? `・検証機能の導入前で確認できない記録: ${r.legacy}件` : ""})。`
      : `記録に書き換えや削除の疑いがあります(ID ${r.broken_id} の付近)。バックアップと照らし合わせてください。`;
  } catch (err) { showMessage(err.message, true); }
});
// ---- 機密情報のマスキング ----
async function loadMasking() {
  try {
    const d = await api(`/api/masking?days=${$("mask-days").value}`);
    $("mask-state").textContent = d.enabled
      ? `マスキングは有効です。この期間に伏せた件数: ${d.stats.total}件`
      : "マスキングは無効です(.env の MASKING_ENABLED=false)。質問・資料の文章はそのままOpenAIへ送られます。";
    $("mask-state").className = d.enabled ? "hint" : "hint audit-failed";
    const counts = Object.fromEntries(d.stats.by_category.map((c) => [c.category, c.count]));
    const cats = $("mask-cats");
    cats.replaceChildren();
    for (const c of d.categories) {
      const tr = el("tr");
      tr.append(el("td", "", c.label), el("td", c.enabled ? "" : "meta", c.enabled ? "伏せる" : "伏せない"), el("td", "", String(counts[c.key] || 0)));
      cats.append(tr);
    }
    const pts = $("mask-points");
    pts.replaceChildren();
    for (const p of d.stats.by_point) {
      const tr = el("tr");
      tr.append(el("td", "", p.label), el("td", "", String(p.count)));
      pts.append(tr);
    }
    $("mask-ocr").hidden = !d.ocr_enabled;
  } catch (err) { showMessage(err.message, true); }
}
$("mask-days").addEventListener("change", loadMasking);
$("mask-test").addEventListener("click", async () => {
  const out = $("mask-output");
  try {
    const r = await api("/api/masking/test", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: $("mask-input").value }),
    });
    out.textContent = r.masked + (r.found.length ? `\n\n検出: ${r.found.map((f) => `${f.label} ${f.count}件`).join("、")}` : "\n\n(伏せる対象は見つかりませんでした)");
    out.hidden = false;
  } catch (err) { showMessage(err.message, true); }
});

// ---- 自動バックアップ ----
function verifyText(r) {
  const parts = [r.ok ? "復元の試しに合格しました" : "復元の試しに合格しませんでした", `(利用者${r.users}人・マニュアル${r.manuals}件・元ファイル${r.files}件・検索データ${r.chunks}件)`];
  return parts.join("") + [...r.problems, ...(r.warnings || []).map((w) => `注意: ${w}`)].map((t) => `\n・${t}`).join("");
}
async function loadAutoBackups() {
  try {
    const d = await api("/api/backup/auto");
    $("bk-state").textContent = (d.enabled
      ? `自動バックアップは有効です(毎日${d.hour}時以降・次回の目安 ${d.next_run || "—"}・最後の成功 ${d.last_success || "まだありません"})。`
      : "自動バックアップは無効です(.env の BACKUP_AUTO_ENABLED=true で有効になります)。")
      + ` 保存先: ${d.dir} / 残す数: 直近${d.keep_daily}個+月初め${d.keep_monthly}か月分`
      + (d.notify_channels.length ? ` / 失敗の通知先: ${d.notify_channels.join("・")}` : " / 失敗の通知先は未設定です(REVIEW_NOTIFY_* を設定すると知らせます)");
    $("bk-error").hidden = !d.last_error;
    $("bk-error").textContent = d.last_error ? `直近の失敗(${d.last_error_at || ""}): ${d.last_error}` : "";
    const tbody = $("bk-list");
    tbody.replaceChildren();
    for (const b of d.backups) {
      const tr = el("tr");
      const ops = el("td");
      const dl = el("a", "", "ダウンロード");
      dl.href = `/api/backup/auto/files/${encodeURIComponent(b.name)}`;
      const vb = el("button", "", "復元の試し");
      vb.type = "button";
      vb.addEventListener("click", async () => {
        vb.disabled = true;
        try {
          const r = await api(`/api/backup/auto/verify/${encodeURIComponent(b.name)}`, { method: "POST" });
          showMessage(`${b.name}: ${verifyText(r)}`, !r.ok);
        } catch (err) { showMessage(err.message, true); }
        vb.disabled = false;
      });
      ops.append(dl, " ", vb);
      tr.append(el("td", "", b.name), el("td", "", b.created_at), el("td", "", `${Math.max(1, Math.round(b.size / 1024))} KB`), ops);
      tbody.append(tr);
    }
    $("bk-empty").hidden = d.backups.length > 0;
  } catch (err) { showMessage(err.message, true); }
}
$("bk-run").addEventListener("click", async () => {
  const btn = $("bk-run"), out = $("bk-result");
  btn.disabled = true;
  out.hidden = false;
  out.className = "hint";
  out.textContent = "作成して検査しています…(資料が多いと時間がかかります)";
  try {
    const r = await api("/api/backup/auto/run", { method: "POST" });
    out.className = r.ok ? "hint" : "hint audit-failed";
    out.textContent = r.ok ? `${r.name} を保存しました。${verifyText(r.verify)}` : `失敗しました: ${r.error}`;
    loadAutoBackups();
  } catch (err) { out.className = "hint audit-failed"; out.textContent = err.message; }
  btn.disabled = false;
});

$("backup-download").addEventListener("click", () => {
  window.location.href = "/api/backup/download";
});
$("un-csv").addEventListener("click", () => { window.location.href = "/api/feedback/unanswered/export.csv"; });
$("un-evalset").addEventListener("click", () => { window.location.href = "/api/feedback/unanswered/eval-set.json"; });
$("audit-csv").addEventListener("click", () => {
  const q = auditParams().toString();
  window.location.href = "/api/audit/export.csv" + (q ? `?${q}` : ""); // 現在の絞り込みで出力
});
$("audit-more").addEventListener("click", () => loadAudit(false));

async function loadAudit(reset) {
  if (reset) { auditOffset = 0; $("audit-list").replaceChildren(); }
  try {
    const q = auditParams();
    q.set("limit", AUDIT_PAGE); q.set("offset", auditOffset);
    const rows = await api(`/api/audit?${q}`);
    const tbody = $("audit-list");
    for (const r of rows) {
      const tr = el("tr");
      tr.append(
        el("td", "", r.created_at),
        el("td", r.action === "login_failed" ? "audit-failed" : "", AUDIT_LABELS[r.action] || r.action),
        el("td", "", r.username),
        el("td", "", r.detail),
        el("td", "", r.ip),
      );
      tbody.append(tr);
    }
    auditOffset += rows.length;
    $("audit-empty").hidden = auditOffset > 0;
    $("audit-more").hidden = rows.length < AUDIT_PAGE;
  } catch (err) { showMessage(err.message, true); }
}

// ---- FAQ(管理者のみ) ----
let editingFaqId = null;

// 質問を入れた状態でFAQの登録画面を開くボタン(「回答の評価」タブの質問から使う)
function faqButton(question, answer = "", label = "FAQにする") {
  const b = el("button", "danger plain", label);
  b.type = "button";
  b.addEventListener("click", () => {
    document.querySelector('.tab[data-tab="faqs"]').click();
    resetFaqForm();
    $("faq-question").value = question;
    $("faq-answer").value = answer;
    $("faq-answer").focus();
  });
  return b;
}

async function loadFaqSuggestions() {
  const ul = $("faq-suggest");
  try {
    const list = await api("/api/faqs/suggestions");
    ul.replaceChildren();
    $("faq-suggest-empty").hidden = list.length > 0;
    for (const g of list) {
      const li = el("li");
      const main = el("div", "h-main");
      main.append(el("div", "h-q", g.question),
        el("div", "meta", `${g.count}回・${g.users}人が質問・最後 ${g.last_at}・役に立った${g.good}/役に立たなかった${g.bad}`),
        el("div", "meta clamp", g.answer),
        el("div", "meta", `出典: ${g.sources.join("、")}`));
      const skip = el("button", "plain-btn", "除外する");
      skip.type = "button";
      skip.addEventListener("click", async () => {
        try {
          await api("/api/faqs/suggestions/dismiss", {
            method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question: g.question }),
          });
          loadFaqSuggestions();
        } catch (err) { showMessage(err.message, true); }
      });
      const act = el("div", "row");
      act.append(faqButton(g.question, g.answer, "この案でFAQにする"), skip);
      li.append(main, act);
      ul.append(li);
    }
    const dis = await api("/api/faqs/suggestions/dismissed");
    const dul = $("faq-dismissed");
    dul.replaceChildren();
    $("faq-dismissed-box").hidden = dis.length === 0;
    $("faq-dismissed-title").textContent = `除外した質問(${dis.length}件)`;
    for (const d of dis) {
      const li = el("li");
      const main = el("div", "h-main");
      main.append(el("div", "h-q", d.question), el("div", "meta", `除外: ${d.dismissed_at}`));
      const back = el("button", "plain-btn", "候補に戻す");
      back.type = "button";
      back.addEventListener("click", async () => {
        try {
          await api("/api/faqs/suggestions/restore", {
            method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question: d.question }),
          });
          loadFaqSuggestions();
        } catch (err) { showMessage(err.message, true); }
      });
      li.append(main, back);
      dul.append(li);
    }
  } catch (err) { showMessage(err.message, true); }
}

function resetFaqForm() {
  editingFaqId = null;
  $("faq-form").reset();
  $("faq-form-title").textContent = "FAQを追加";
  $("faq-save").textContent = "登録する";
  $("faq-cancel").hidden = true;
  for (const o of $("faq-depts").options) o.selected = false;
}
$("faq-cancel").addEventListener("click", resetFaqForm);

async function loadFaqs() {
  loadFaqSuggestions();
  try {
    const [list, depts] = await Promise.all([api("/api/faqs"), api("/api/departments")]);
    const sel = $("faq-depts");
    const keep = new Set([...sel.selectedOptions].map((o) => o.value));
    sel.replaceChildren(...depts.map((d) => { const o = new Option(d.name, String(d.id)); o.selected = keep.has(String(d.id)); return o; }));
    const tbody = $("faq-list");
    tbody.replaceChildren();
    $("faq-empty").hidden = list.length > 0;
    for (const f of list) {
      const tr = el("tr");
      const q = el("td", "", f.question);
      if (f.variants.length) q.append(el("div", "hint", `言い換え: ${f.variants.join(" / ")}`));
      tr.append(q, el("td", "", ""), el("td", "", f.departments.map((d) => d.name).join("、") || "全員"),
        el("td", "", `${f.hit_count}回` + (f.last_hit_at ? `(最後: ${f.last_hit_at})` : "")),
        el("td", f.enabled ? "" : "audit-failed", f.enabled ? "有効" : "無効"));
      tr.children[1].append(el("div", "faq-ans", f.answer));
      const td = el("td");
      const edit = el("button", "danger plain", "編集");
      edit.addEventListener("click", () => {
        editingFaqId = f.id;
        $("faq-question").value = f.question;
        $("faq-variants").value = f.variants.join("\n");
        $("faq-answer").value = f.answer;
        const ids = new Set(f.departments.map((d) => String(d.id)));
        for (const o of $("faq-depts").options) o.selected = ids.has(o.value);
        $("faq-form-title").textContent = "FAQを編集";
        $("faq-save").textContent = "保存する";
        $("faq-cancel").hidden = false;
        $("faq-form").scrollIntoView({ behavior: "smooth", block: "nearest" });
      });
      td.append(edit, " ");
      const tog = el("button", "danger plain", f.enabled ? "無効にする" : "有効にする");
      tog.addEventListener("click", async () => {
        try {
          await api(`/api/faqs/${f.id}/enabled`, {
            method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: !f.enabled }),
          });
          loadFaqs();
        } catch (err) { showMessage(err.message, true); }
      });
      td.append(tog, " ");
      const del = el("button", "danger", "削除");
      del.addEventListener("click", async () => {
        if (!confirm(`FAQ「${f.question}」を削除しますか?`)) return;
        try { await api(`/api/faqs/${f.id}`, { method: "DELETE" }); if (editingFaqId === f.id) resetFaqForm(); loadFaqs(); }
        catch (err) { showMessage(err.message, true); }
      });
      td.append(del);
      tr.append(td);
      tbody.append(tr);
    }
  } catch (err) { showMessage(err.message, true); }
}

$("faq-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearMessage();
  const btn = $("faq-save");
  btn.disabled = true;
  try {
    const body = {
      question: $("faq-question").value,
      answer: $("faq-answer").value,
      variants: $("faq-variants").value.split("\n"),
      department_ids: [...$("faq-depts").selectedOptions].map((o) => Number(o.value)),
    };
    await api(editingFaqId ? `/api/faqs/${editingFaqId}` : "/api/faqs", {
      method: editingFaqId ? "PUT" : "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    showMessage(editingFaqId ? "FAQを保存しました。" : "FAQを登録しました。");
    resetFaqForm();
    loadFaqs();
  } catch (err) { showMessage(err.message, true); }
  finally { btn.disabled = false; }
});

$("faq-test-btn").addEventListener("click", async () => {
  clearMessage();
  const ul = $("faq-test-result");
  try {
    const rows = await api("/api/faqs/test", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question: $("faq-test-q").value }),
    });
    ul.replaceChildren();
    if (!rows.length) ul.append(el("li", "", "FAQがまだありません。"));
    for (const r of rows) {
      const li = el("li");
      const main = el("div", "h-main");
      main.append(el("div", "h-q", r.question),
        el("div", r.matches ? "" : "meta", `距離 ${r.distance} → ${r.matches ? "使われる" : r.enabled ? "使われない(遠い)" : "使われない(無効)"}`));
      li.append(main);
      ul.append(li);
    }
  } catch (err) { showMessage(err.message, true); }
});

// ---- 自動取り込み(管理者のみ) ----
// 取り込み結果の文章(「0件」だけでは理由が分からないので、調べた数・変更なし・見送りも出す)
function importSummary(l) {
  if (!l.found) return "取り込める形式(PDF・Word・Excel・PowerPoint・テキスト)のファイルが、取り込みフォルダに見つかりませんでした。";
  const parts = [`${l.found}個のファイルを調べました`, `新規 ${l.added}件`, `更新 ${l.updated}件`, `変更なし ${l.unchanged}件`, `失敗 ${l.failed}件`];
  if (l.waiting) parts.push(`コピー中の可能性があり見送り ${l.waiting}件(30秒ほど待って、もう一度実行してください)`);
  return parts.join(" / ");
}
const IMP_STATE = { ok: "取り込み済み", error: "失敗", missing: "ファイルなし(マニュアルは残っています)", deleted: "マニュアル削除済み(ファイルが変わるまで取り込みません)" };
async function loadImports() {
  try {
    const st = await api("/api/imports");
    $("imp-status").textContent = !st.enabled
      ? "自動取り込みは無効です。.env の IMPORT_DIR に取り込むフォルダを設定して、サーバーを再起動してください。"
      : `取り込みフォルダ: ${st.directory}${st.directory_exists ? "" : "(フォルダが見つかりません)"} / ${st.interval_minutes}分ごとに自動で調べます`;
    $("imp-actions").hidden = !st.enabled;
    const l = st.last_scan;
    $("imp-last").textContent = l
      ? `前回(${l.at}): ${importSummary(l)}`
      : (st.enabled ? "このサーバーの起動後、まだ取り込みを行っていません。" : "");
    const errs = $("imp-errors");
    errs.replaceChildren(...(l ? l.errors : []).map((t) => el("li", "audit-failed", t)));
    const tbody = $("imp-list");
    tbody.replaceChildren();
    $("imp-empty").hidden = st.sources.length > 0;
    for (const s of st.sources) {
      const tr = el("tr");
      tr.append(el("td", "", s.rel_path), el("td", "", s.manual_name || "—"),
        el("td", s.state === "error" ? "audit-failed" : "", IMP_STATE[s.state] + (s.state === "error" && s.message ? `: ${s.message}` : "")),
        el("td", "", s.imported_at));
      tbody.append(tr);
    }
  } catch (err) { showMessage(err.message, true); }
}
async function runImport(retry) {
  clearMessage();
  showMessage("取り込み中です(ファイルが多いと時間がかかります)...");
  for (const id of ["imp-scan", "imp-retry"]) $(id).disabled = true;
  try {
    const r = await api("/api/imports/scan", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ retry_failed: retry }),
    });
    showMessage(importSummary(r), r.failed > 0 || r.waiting > 0 || !r.found);
    loadImports();
  } catch (err) { showMessage(err.message, true); }
  finally { for (const id of ["imp-scan", "imp-retry"]) $(id).disabled = false; }
}
$("imp-scan").addEventListener("click", () => runImport(false));
$("imp-retry").addEventListener("click", () => runImport(true));

// ---- 部署(管理者のみ) ----
// 部署を選ぶ小さなパネル(ユーザーの所属・マニュアルの閲覧範囲の設定に共通で使う)。
async function pickDepartments(title, selectedIds, hint, onSave) {
  clearMessage();
  try {
    const depts = await api("/api/departments");
    $("dept-panel-title").textContent = title;
    $("dept-panel-hint").textContent = depts.length ? hint : "部署がまだありません。先に「部署」タブで追加してください。";
    const box = $("dept-panel-list");
    box.replaceChildren();
    for (const d of depts) {
      const lab = el("label");
      const cb = document.createElement("input");
      cb.type = "checkbox"; cb.value = String(d.id); cb.checked = selectedIds.includes(d.id);
      lab.append(cb, " " + d.name);
      box.append(lab);
    }
    $("dept-panel-save").onclick = async () => {
      const ids = [...box.querySelectorAll("input:checked")].map((c) => Number(c.value));
      try { await onSave(ids); $("dept-panel").hidden = true; }
      catch (err) { showMessage(err.message, true); }
    };
    $("dept-panel").hidden = false;
    $("dept-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) { showMessage(err.message, true); }
}
$("dept-panel-close").addEventListener("click", () => { $("dept-panel").hidden = true; });

async function fillUploadDepartments() {
  try {
    const depts = await api("/api/departments");
    const sel = $("upload-depts");
    const keep = new Set([...sel.selectedOptions].map((o) => o.value));
    sel.replaceChildren(...depts.map((d) => { const o = new Option(d.name, String(d.id)); o.selected = keep.has(String(d.id)); return o; }));
    sel.hidden = depts.length === 0;
  } catch (_) { /* 取得できなくても登録自体は可能 */ }
}

async function loadDepartments() {
  try {
    const list = await api("/api/departments");
    const tbody = $("dept-list");
    tbody.replaceChildren();
    $("dept-empty").hidden = list.length > 0;
    for (const d of list) {
      const tr = el("tr");
      tr.append(el("td", "", d.name), el("td", "", `${d.member_count}人`), el("td", "", `マニュアル${d.manual_count}件 / FAQ ${d.faq_count}件`));
      const td = el("td");
      const ren = el("button", "danger plain", "名前変更");
      ren.addEventListener("click", async () => {
        const name = prompt("新しい部署名(30文字以内)", d.name);
        if (name === null) return;
        try {
          await api(`/api/departments/${d.id}`, {
            method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }),
          });
          loadDepartments();
        } catch (err) { showMessage(err.message, true); }
      });
      td.append(ren, " ");
      const del = el("button", "danger", "削除");
      del.addEventListener("click", async () => {
        if (!confirm(`部署「${d.name}」を削除しますか?(所属は外れます)`)) return;
        try { await api(`/api/departments/${d.id}`, { method: "DELETE" }); loadDepartments(); }
        catch (err) { showMessage(err.message, true); }
      });
      td.append(del);
      tr.append(td);
      tbody.append(tr);
    }
  } catch (err) { showMessage(err.message, true); }
}

$("dept-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearMessage();
  try {
    await api("/api/departments", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: $("new-dept").value }),
    });
    $("dept-form").reset();
    showMessage("部署を追加しました。");
    loadDepartments();
  } catch (err) { showMessage(err.message, true); }
});

// ---- ユーザー管理(管理者のみ) ----
async function loadUsers() {
  try {
    const list = await api("/api/users");
    const tbody = $("user-list");
    tbody.replaceChildren();
    for (const u of list) {
      const tr = el("tr");
      tr.append(el("td", "", u.sso ? `${u.username}(SSO)` : u.username), el("td", "", u.role === "admin" ? "管理者" : "一般"),
        el("td", "", u.departments.map((d) => d.name).join("、") || "—"), el("td", "", u.email || "—"), el("td", "", u.created_at),
        el("td", u.disabled || u.locked ? "audit-failed" : "", u.disabled ? "停止中" : u.locked ? "ロック中" : "正常"));
      const td = el("td");
      const pw = el("button", "danger plain", "パスワード変更");
      pw.hidden = !!u.sso; // SSOのユーザーはパスワードを使わない
      pw.addEventListener("click", async () => {
        const p = prompt(`「${u.username}」の新しいパスワード(8文字以上)`);
        if (!p) return;
        try {
          await api(`/api/users/${u.id}/password`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ password: p }),
          });
          showMessage("パスワードを変更しました。");
        } catch (err) { showMessage(err.message, true); }
      });
      td.append(pw, " ");
      const dep = el("button", "danger plain", "部署");
      dep.addEventListener("click", () => pickDepartments(
        `「${u.username}」の所属部署`, u.departments.map((d) => d.id),
        u.role === "admin" ? "管理者は部署に関係なく、すべてのマニュアルを見られます。" : "所属する部署が付いたマニュアルを見られるようになります。",
        async (ids) => {
          await api(`/api/users/${u.id}/departments`, {
            method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ department_ids: ids }),
          });
          showMessage("所属部署を変更しました。");
          loadUsers();
        }));
      td.append(dep, " ");
      const em = el("button", "danger plain", "メール");
      em.addEventListener("click", async () => {
        const v = prompt(`「${u.username}」のメールアドレス(Slack・Teamsに登録されているものと同じ。空にすると解除)`, u.email || "");
        if (v === null) return;
        try {
          await api(`/api/users/${u.id}/email`, {
            method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email: v }),
          });
          showMessage("メールアドレスを設定しました。");
          loadUsers();
        } catch (err) { showMessage(err.message, true); }
      });
      td.append(em, " ");
      if (u.locked) {
        const un = el("button", "danger plain", "ロック解除");
        un.addEventListener("click", async () => {
          try { await api(`/api/users/${u.id}/unlock`, { method: "POST" }); loadUsers(); }
          catch (err) { showMessage(err.message, true); }
        });
        td.append(un, " ");
      }
      if (u.id !== currentUser.id) {
        const tog = el("button", "danger plain", u.disabled ? "再開" : "停止");
        tog.addEventListener("click", async () => {
          if (!u.disabled && !confirm(`「${u.username}」を停止しますか?ログイン中の端末もログアウトされます。`)) return;
          try {
            await api(`/api/users/${u.id}/disabled`, {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ disabled: !u.disabled }),
            });
            loadUsers();
          } catch (err) { showMessage(err.message, true); }
        });
        td.append(tog, " ");
        const del = el("button", "danger", "削除");
        del.addEventListener("click", async () => {
          if (!confirm(`「${u.username}」と、その質問履歴を削除しますか?`)) return;
          try { await api(`/api/users/${u.id}`, { method: "DELETE" }); loadUsers(); }
          catch (err) { showMessage(err.message, true); }
        });
        td.append(del);
      }
      tr.append(td);
      tbody.append(tr);
    }
  } catch (err) { showMessage(err.message, true); }
}

$("user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearMessage();
  try {
    await api("/api/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("new-user").value, password: $("new-pass").value, role: $("new-role").value }),
    });
    $("user-form").reset();
    showMessage("ユーザーを追加しました。");
    loadUsers();
  } catch (err) { showMessage(err.message, true); }
});

// ---- 自分のパスワード変更 ----
$("password-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearMessage();
  if ($("new-pass1").value !== $("new-pass2").value) {
    showMessage("新しいパスワードが一致しません。", true);
    return;
  }
  try {
    await api("/api/auth/password", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ current_password: $("cur-pass").value, new_password: $("new-pass1").value }),
    });
    $("password-form").reset();
    showMessage("パスワードを変更しました。他の端末ではログアウトされます。");
  } catch (err) { showMessage(err.message, true); }
});

// ---- シングルサインオン(SSO) ----
const SSO_ERRORS = {
  denied: "ログインが取り消されました。もう一度お試しください。",
  unregistered: "このアカウントはまだ登録されていません。管理者に登録を依頼してください。",
  disabled: "このアカウントは停止されています。管理者に連絡してください。",
  domain: "このメールアドレスのドメインでは利用できません。会社のアカウントでログインしてください。",
  unverified: "メールアドレスが確認できませんでした。管理者に連絡してください。",
  noemail: "アカウントからメールアドレスを取得できませんでした。管理者に連絡してください。",
  failed: "SSOでログインできませんでした。もう一度お試しいただくか、管理者に連絡してください。",
};

// 戻ってきたときのエラー(?sso_error=種別)を取り出し、アドレスから消す。種別は決まった文だけを表示する。
function takeSsoError() {
  const url = new URL(location.href);
  const kind = url.searchParams.get("sso_error");
  if (kind === null) return "";
  url.searchParams.delete("sso_error");
  history.replaceState(null, "", url.pathname + url.search + url.hash);
  return SSO_ERRORS[kind] || SSO_ERRORS.failed;
}

async function setupSsoButton() {
  try {
    const cfg = await (await fetch("/api/auth/config")).json();
    $("sso-box").hidden = !cfg.sso_enabled;
    $("sso-btn").textContent = cfg.sso_label;
    $("sso-or").textContent = cfg.password_login ? "または、パスワードでログイン" : "パスワードでのログインは管理者のみです";
  } catch (_) { /* SSOの案内が出ないだけ。パスワードでのログインは使える */ }
}

// ---- 起動時: ログイン状態を確認 ----
(async () => {
  const ssoMsg = takeSsoError();
  setupSsoButton();
  try {
    const res = await fetch("/api/auth/me");
    if (res.ok) showApp(await res.json());
    else showLogin(ssoMsg);
  } catch (_) { showLogin("サーバーに接続できません。"); }
})();
