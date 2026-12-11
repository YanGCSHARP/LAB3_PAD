// EventPass single-page frontend. Talks only to the API gateway (same origin, /api/...).
const $ = (sel) => document.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const money = (n) => `${Number(n).toLocaleString("ru-RU")} MDL`;
const dateFmt = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "long", weekday: "short", hour: "2-digit", minute: "2-digit" });
const when = (iso) => dateFmt.format(new Date(iso));
const STATUS_RU = { confirmed: "подтверждена", failed: "отклонена", cancelled: "отменена", pending: "ожидает",
  succeeded: "оплачен", declined: "отклонён", refunded: "возвращён" };

const state = { token: localStorage.getItem("ep_token"), user: JSON.parse(localStorage.getItem("ep_user") || "null") };

// ------------------------------------------------------------------ API
async function api(method, path, body) {
  const headers = { "Content-Type": "application/json" };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  const res = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  const pod = res.headers.get("X-Upstream-Pod");
  if (pod) $("#last-pod").textContent = `ответил под: ${pod}`;
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  if (res.status === 401 && state.token) { logout(); toast("Сессия истекла, войдите снова", "bad"); }
  if (!res.ok) {
    const d = data?.detail;
    const msg = Array.isArray(d) ? d.map((e) => e.msg).join("; ") : d || `Ошибка ${res.status}`;
    throw Object.assign(new Error(msg), { status: res.status });
  }
  return { data, pod };
}

function toast(text, kind = "") {
  const t = $("#toast");
  t.textContent = text; t.className = `toast ${kind}`; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.hidden = true), 4500);
}

// ------------------------------------------------------------------ auth
function renderAccount() {
  const logged = !!state.token;
  $("#login-btn").hidden = logged; $("#logout-btn").hidden = !logged;
  $("#who").textContent = logged ? `${state.user.full_name}${state.user.role === "admin" ? " · admin" : ""}` : "";
  document.querySelectorAll("[data-auth]").forEach((el) => (el.hidden = !logged));
  document.querySelectorAll("[data-admin]").forEach((el) => (el.hidden = state.user?.role !== "admin"));
}
function logout() {
  state.token = null; state.user = null;
  localStorage.removeItem("ep_token"); localStorage.removeItem("ep_user");
  renderAccount(); if (location.hash !== "#events") location.hash = "#events";
}

let registerMode = false;
function setAuthMode(reg) {
  registerMode = reg;
  $("#auth-title").textContent = reg ? "Регистрация" : "Вход";
  $("#auth-switch").textContent = reg ? "Уже есть аккаунт? Вход" : "Нет аккаунта? Регистрация";
  document.querySelector("[data-register]").hidden = !reg;
  $("#auth-form").full_name.required = reg;
  $("#auth-error").hidden = true;
}
function openAuth(reg = false) { setAuthMode(reg); $("#auth-dialog").showModal(); }

$("#login-btn").onclick = () => openAuth(false);
$("#logout-btn").onclick = logout;
$("#auth-switch").onclick = () => setAuthMode(!registerMode);
$("#auth-close").onclick = () => $("#auth-dialog").close();
$("#auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target; const err = $("#auth-error");
  try {
    const email = f.email.value.trim(); const password = f.password.value;
    if (registerMode) await api("POST", "/api/auth/register", { email, password, full_name: f.full_name.value.trim() });
    const { data } = await api("POST", "/api/auth/login", { email, password });
    state.token = data.access_token; state.user = data.user;
    localStorage.setItem("ep_token", state.token); localStorage.setItem("ep_user", JSON.stringify(state.user));
    $("#auth-dialog").close(); f.reset(); renderAccount();
    toast(registerMode ? "Аккаунт создан — добро пожаловать!" : `Здравствуйте, ${state.user.full_name}!`, "good");
    route();
  } catch (ex) { err.textContent = ex.message; err.hidden = false; }
});

// ------------------------------------------------------------------ events
let citiesLoaded = false;
async function loadEvents() {
  const f = $("#filters"); const params = new URLSearchParams();
  if (f.q.value.trim()) params.set("q", f.q.value.trim());
  if (f.city.value) params.set("city", f.city.value);
  if (f.only_available.checked) params.set("only_available", "true");
  const box = $("#events");
  try {
    const { data } = await api("GET", `/api/events?${params}`);
    if (!citiesLoaded) {
      [...new Set(data.map((e) => e.city))].sort().forEach((c) => f.city.add(new Option(c, c)));
      citiesLoaded = true;
    }
    box.innerHTML = data.length ? data.map(eventCard).join("") : `<div class="card empty">Ничего не найдено</div>`;
  } catch (ex) { box.innerHTML = `<div class="card empty">Афиша недоступна: ${esc(ex.message)}</div>`; }
}
function eventCard(e) {
  const pct = Math.round((e.available / e.capacity) * 100);
  const action = e.available > 0
    ? `<div class="row"><input class="qty" type="number" min="1" max="${Math.min(10, e.available)}" value="1" id="qty-${e.id}">
       <button class="btn" onclick="book(${e.id})">Купить</button></div>`
    : `<span class="soldout">Мест нет</span>`;
  return `<article class="card event">
    <span class="date">${esc(when(e.starts_at))}</span>
    <h3>${esc(e.title)}</h3>
    <span class="place">${esc(e.venue)}, ${esc(e.city)}</span>
    <div class="bar"><span style="width:${pct}%"></span></div>
    <span class="seats">Свободно ${e.available} из ${e.capacity}</span>
    <div class="foot"><span class="price">${money(e.price)}</span>${action}</div>
  </article>`;
}
window.book = async (eventId) => {
  if (!state.token) { toast("Войдите, чтобы купить билет"); openAuth(false); return; }
  const qty = Number($(`#qty-${eventId}`).value || 1);
  try {
    const { data: b } = await api("POST", "/api/bookings", { event_id: eventId, quantity: qty });
    if (b.status === "confirmed") toast(`Бронь №${b.id} подтверждена: ${b.quantity} × «${b.event_title}», ${money(b.total)}`, "good");
    else toast(`Бронь №${b.id} не прошла: ${b.failure_reason || b.status}. Места возвращены.`, "bad");
    loadEvents(); refreshNotifCount();
  } catch (ex) { toast(ex.message, "bad"); }
};
$("#filters").addEventListener("submit", (e) => { e.preventDefault(); loadEvents(); });

// ------------------------------------------------------------------ bookings / payments / notifications
async function loadBookings() {
  const box = $("#bookings");
  try {
    const { data } = await api("GET", "/api/bookings");
    box.innerHTML = data.length ? `<table><tr><th>№</th><th>Событие</th><th>Билеты</th><th>Сумма</th><th>Статус</th><th>Создана</th><th></th></tr>
      ${data.map((b) => `<tr><td>${b.id}</td><td>${esc(b.event_title)}</td><td>${b.quantity} × ${money(b.unit_price)}</td>
        <td>${money(b.total)}</td><td><span class="pill ${b.status}">${STATUS_RU[b.status] || b.status}</span>
        ${b.failure_reason ? `<div class="muted">${esc(b.failure_reason)}</div>` : ""}</td>
        <td>${esc(when(b.created_at))}</td>
        <td>${b.status === "confirmed" ? `<button class="btn small ghost" onclick="cancelBooking(${b.id})">Отменить</button>` : ""}</td></tr>`).join("")}
      </table>` : `<div class="card empty">Броней пока нет — выберите событие в афише.</div>`;
  } catch (ex) { box.innerHTML = `<div class="card empty">${esc(ex.message)}</div>`; }
}
window.cancelBooking = async (id) => {
  if (!confirm(`Отменить бронь №${id}? Деньги вернутся, места освободятся.`)) return;
  try { await api("POST", `/api/bookings/${id}/cancel`); toast(`Бронь №${id} отменена, оплата возвращена`, "good"); loadBookings(); }
  catch (ex) { toast(ex.message, "bad"); }
};
async function loadPayments() {
  const box = $("#payments");
  try {
    const { data } = await api("GET", "/api/payments");
    box.innerHTML = data.length ? `<table><tr><th>№</th><th>Бронь</th><th>Сумма</th><th>Статус</th><th>Причина</th><th>Дата</th></tr>
      ${data.map((p) => `<tr><td>${p.id}</td><td>№${p.booking_id}</td><td>${money(p.amount)}</td>
        <td><span class="pill ${p.status}">${STATUS_RU[p.status] || p.status}</span></td><td>${esc(p.reason || "")}</td>
        <td>${esc(when(p.created_at))}</td></tr>`).join("")}</table>` : `<div class="card empty">Платежей нет.</div>`;
  } catch (ex) { box.innerHTML = `<div class="card empty">${esc(ex.message)}</div>`; }
}
async function loadNotifications() {
  const box = $("#notifications");
  try {
    const { data } = await api("GET", "/api/notifications");
    localStorage.setItem("ep_seen", String(data.length)); refreshNotifCount();
    box.innerHTML = data.length ? `<table><tr><th>Когда</th><th>Тип</th><th>Сообщение</th></tr>
      ${data.map((n) => `<tr><td>${esc(when(n.created_at))}</td><td><code>${esc(n.kind)}</code></td><td>${esc(n.message)}</td></tr>`).join("")}
      </table>` : `<div class="card empty">Уведомлений нет.</div>`;
  } catch (ex) { box.innerHTML = `<div class="card empty">${esc(ex.message)}</div>`; }
}
async function refreshNotifCount() {
  if (!state.token) return;
  setTimeout(async () => {
    try {
      const { data } = await api("GET", "/api/notifications");
      const fresh = data.length - Number(localStorage.getItem("ep_seen") || 0);
      $("#notif-count").textContent = fresh; $("#notif-count").hidden = fresh <= 0;
    } catch { /* ignore */ }
  }, 1200);
}

// ------------------------------------------------------------------ admin
$("#event-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    const { data } = await api("POST", "/api/events", {
      title: f.title.value, venue: f.venue.value, city: f.city.value,
      starts_at: new Date(f.starts_at.value).toISOString(), price: Number(f.price.value), capacity: Number(f.capacity.value),
    });
    toast(`Событие «${data.title}» создано`, "good"); f.reset(); citiesLoaded = false; location.hash = "#events";
  } catch (ex) { toast(ex.message, "bad"); }
});

// ------------------------------------------------------------------ cluster status
async function loadStatus() {
  const box = $("#status");
  try {
    const { data } = await api("GET", "/api/status");
    box.innerHTML = `<p>Gateway: <code>${esc(data.gateway_pod)}</code> ·
      ${data.all_ready ? `<span class="pill ready">все сервисы готовы</span>` : `<span class="pill down">есть неготовые сервисы</span>`}</p>
      <div class="status-grid">${Object.entries(data.services).map(([name, s]) => `<div class="card">
        <h4>${esc(name)} <span class="pill ${s.ready ? "ready" : "down"}">${s.ready ? "ready" : "down"}</span></h4>
        <div class="pod">${esc(s.pod || s.error || "—")}</div>
        ${s.checks ? `<div class="muted">${Object.entries(s.checks).map(([k, v]) => `${esc(k)}: ${esc(v)}`).join(" · ")}</div>` : ""}
      </div>`).join("")}</div>`;
  } catch (ex) { box.innerHTML = `<div class="card empty">${esc(ex.message)}</div>`; }
}
$("#balance-btn").onclick = async () => {
  const counts = {};
  for (let i = 0; i < 20; i++) {
    const res = await fetch("/api/events");
    const pod = res.headers.get("X-Upstream-Pod") || "?";
    counts[pod] = (counts[pod] || 0) + 1;
  }
  $("#balance").innerHTML = `<div class="bars">${Object.entries(counts).sort().map(([pod, n]) =>
    `<div><i style="width:${n * 14}px"></i>${n} — ${esc(pod)}</div>`).join("")}</div>`;
};

// ------------------------------------------------------------------ router
let statusTimer;
function route() {
  const name = (location.hash || "#events").slice(1);
  const needsAuth = ["bookings", "payments", "notifications", "admin"].includes(name);
  const view = needsAuth && !state.token ? "events" : name;
  document.querySelectorAll(".view").forEach((v) => (v.hidden = v.id !== `view-${view}`));
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("active", a.getAttribute("href") === `#${view}`));
  clearInterval(statusTimer);
  ({ events: loadEvents, bookings: loadBookings, payments: loadPayments, notifications: loadNotifications,
     status: () => { loadStatus(); statusTimer = setInterval(loadStatus, 3000); } }[view] || (() => {}))();
  if (needsAuth && !state.token) openAuth(false);
}
window.addEventListener("hashchange", route);
renderAccount(); route(); refreshNotifCount();
