"use strict";
// ProjektHub – Weboberfläche. DOM wird ausschließlich über textContent/Attribute aufgebaut (kein innerHTML mit Daten).
const S = { csrf: sessionStorage.getItem("ph_csrf") || "", me: null, meta: null, route: "", project: null, tab: "prozess", open: {} };

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false || ((k === "disabled" || k === "checked") && !v)) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
const $app = () => document.getElementById("app");
const fmt = (v, d = 1) => v === null || v === undefined ? "–" : Number(v).toLocaleString("de-DE", { maximumFractionDigits: d });
const eur = v => Number(v || 0).toLocaleString("de-DE", { style: "currency", currency: "EUR" });
const dt = ts => ts ? new Date(ts * 1000).toLocaleString("de-DE", { dateStyle: "short", timeStyle: "short" }) : "";
const can = p => S.me && S.me.permissions.includes(p);

function toast(msg, err) {
  const t = document.getElementById("toast");
  t.textContent = msg; t.className = "toast" + (err ? " err" : "");
  clearTimeout(t._t); t._t = setTimeout(() => t.className = "toast hidden", err ? 7000 : 3500);
}

async function api(method, url, body) {
  const opt = { method, headers: { "Accept": "application/json" }, credentials: "same-origin" };
  if (method !== "GET") opt.headers["X-CSRF-Token"] = S.csrf;
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(url, opt);
  let data = null;
  try { data = await r.json(); } catch (e) { data = null; }
  if (r.status === 401 && !url.endsWith("/login")) { S.me = null; render(); throw new Error("Bitte anmelden"); }
  if (!r.ok) {
    const d = data && data.detail;
    const err = new Error(typeof d === "string" ? d : (d && d.message) || `Fehler ${r.status}`);
    err.detail = d; err.status = r.status; throw err;
  }
  return data;
}
const guard = fn => async (...a) => { try { await fn(...a); } catch (e) { toast(e.message, true); } };

// ------------------------------------------------------------------ Navigation
function go(route) { location.hash = route; }
window.addEventListener("hashchange", () => render());

async function boot() {
  try {
    const me = await api("GET", "/api/auth/me");
    S.me = me;
    if (!me.must_change_pw && !me.must_setup_2fa) S.meta = await api("GET", "/api/meta");
  } catch (e) { S.me = null; }
  render();
}

function navBar() {
  const nav = document.getElementById("nav"), who = document.getElementById("who");
  nav.replaceChildren(); who.replaceChildren();
  if (!S.me || S.me.must_change_pw || S.me.must_setup_2fa) return;
  const r = (location.hash || "#/").slice(1);
  const link = (route, label) => h("a", { class: r === route || (route !== "/" && r.startsWith(route)) ? "active" : "", onclick: () => go(route) }, label);
  nav.append(link("/", "Übersicht"));
  if (can("project.create")) nav.append(link("/neu", "Neues Projekt"));
  nav.append(link("/postausgang", "Postausgang"), link("/auslastung", "Auslastung PL"));
  if (can("admin.users") || can("admin.audit")) nav.append(link("/admin", "Administration"));
  nav.append(link("/konto", "Mein Konto"));
  who.append(h("span", {}, S.me.user.display_name), h("button", { class: "linkbtn", onclick: guard(logout) }, "Abmelden"));
}

async function logout() { await api("POST", "/api/auth/logout"); S.me = null; sessionStorage.removeItem("ph_csrf"); render(); }

async function render() {
  navBar();
  const app = $app();
  if (!S.me) return app.replaceChildren(loginView());
  if (S.me.must_change_pw) return app.replaceChildren(h("div", { class: "login" }, passwordCard(true)));
  if (S.me.must_setup_2fa) return app.replaceChildren(h("div", { class: "login" }, totpCard(true)));
  if (!S.meta) S.meta = await api("GET", "/api/meta");
  const r = (location.hash || "#/").slice(1);
  try {
    if (r === "/" || r === "") return await dashboardView();
    if (r === "/neu") return newProjectView();
    if (r.startsWith("/projekt/")) return await projectView(+r.split("/")[2]);
    if (r === "/postausgang") return await outboxView();
    if (r === "/auslastung") return await workloadView();
    if (r.startsWith("/admin")) return await adminView(r.split("/")[2] || "benutzer");
    if (r === "/konto") return app.replaceChildren(h("h1", {}, "Mein Konto"), h("div", { class: "grid g2" }, passwordCard(false), totpCard(false)));
    app.replaceChildren(h("p", {}, "Seite nicht gefunden."));
  } catch (e) { app.replaceChildren(h("div", { class: "notice err" }, e.message)); }
}

// ------------------------------------------------------------------ Anmeldung
function loginView() {
  const u = h("input", { autocomplete: "username" }), p = h("input", { type: "password", autocomplete: "current-password" });
  const t = h("input", { inputmode: "numeric", autocomplete: "one-time-code", maxlength: 8 });
  const tWrap = h("div", { class: "hidden" }, h("label", {}, "Code aus der Authenticator-App"), t);
  const msg = h("div");
  const submit = guard(async ev => {
    ev.preventDefault(); msg.replaceChildren();
    try {
      const r = await api("POST", "/api/auth/login", { username: u.value, password: p.value, totp: t.value });
      if (r.totp_required) { tWrap.className = ""; t.focus(); return; }
      S.csrf = r.csrf; sessionStorage.setItem("ph_csrf", r.csrf);
      await boot();
    } catch (e) { msg.replaceChildren(h("div", { class: "notice err" }, e.message)); }
  });
  return h("div", { class: "login card" }, h("h1", {}, "Anmeldung"),
    h("form", { onsubmit: submit }, h("label", {}, "Benutzername"), u, h("label", {}, "Passwort"), p, tWrap, msg,
      h("p", {}, h("button", { type: "submit" }, "Anmelden"))),
    h("p", { class: "small muted" }, "Zugriff nur für berechtigte Mitarbeitende. Alle Aktionen werden protokolliert."));
}

function passwordCard(forced) {
  const o = h("input", { type: "password", autocomplete: "current-password" }), n = h("input", { type: "password", autocomplete: "new-password" });
  const n2 = h("input", { type: "password", autocomplete: "new-password" });
  return h("div", { class: "card" }, h("h2", {}, forced ? "Bitte neues Passwort festlegen" : "Passwort ändern"),
    h("p", { class: "small muted" }, "Mindestens 12 Zeichen, drei Zeichenarten, ohne Benutzernamen."),
    h("label", {}, "Aktuelles Passwort"), o, h("label", {}, "Neues Passwort"), n, h("label", {}, "Wiederholen"), n2,
    h("p", {}, h("button", { onclick: guard(async () => {
      if (n.value !== n2.value) throw new Error("Passwörter stimmen nicht überein");
      await api("POST", "/api/auth/password", { old: o.value, new: n.value });
      toast("Passwort geändert"); await boot();
    }) }, "Speichern")));
}

function totpCard(forced) {
  const box = h("div");
  const code = h("input", { inputmode: "numeric", maxlength: 8 });
  const start = guard(async () => {
    const r = await api("POST", "/api/auth/totp/setup");
    box.replaceChildren(h("p", {}, "In der Authenticator-App (z. B. Microsoft Authenticator) manuell hinzufügen:"),
      h("p", { class: "mono" }, r.secret), h("p", { class: "mono small muted" }, r.uri),
      h("label", {}, "Angezeigten Code eingeben"), code,
      h("p", {}, h("button", { onclick: guard(async () => {
        await api("POST", "/api/auth/totp/confirm", { code: code.value }); toast("2FA aktiviert"); await boot();
      }) }, "Bestätigen")));
  });
  return h("div", { class: "card" }, h("h2", {}, "Zwei-Faktor-Authentisierung"),
    forced ? h("div", { class: "notice" }, "Für Ihre Rolle ist 2FA verpflichtend.") :
      h("p", {}, S.me.user.totp ? "2FA ist aktiv." : "2FA ist nicht aktiv (empfohlen)."),
    box, h("p", {}, h("button", { class: "sec", onclick: start }, S.me.user.totp ? "Neu einrichten" : "Einrichten")));
}

// ------------------------------------------------------------------ Übersicht
const ampel = a => h("span", { title: "Leistung · Zeit · Kosten" },
  ["leistung", "zeit", "kosten"].map(k => h("span", { class: "dot " + (a[k] || "grau"), title: k })));

function bar(pct, limit) {
  const inner = h("div", { class: pct >= limit ? "over" : "" });
  inner.style.width = Math.min(pct, 100) + "%";
  return h("div", { class: "bar", title: fmt(pct) + " %" }, inner);
}

async function dashboardView() {
  const d = await api("GET", "/api/dashboard");
  const notes = d.benachrichtigungen.map(n => h("div", { class: "notice" + (n.level === "kritisch" ? " err" : "") },
    h("div", { class: "row" }, h("span", {}, n.text), h("button", { class: "small sec right", onclick: guard(async () => {
      await api("POST", `/api/notifications/${n.id}/read`); render(); }) }, "Gelesen"))));
  const rows = d.projekte.map(p => h("tr", { class: "click", onclick: () => go("/projekt/" + p.id) },
    h("td", {}, h("b", {}, p.number)), h("td", {}, p.title, h("div", { class: "small muted" }, p.customer)),
    h("td", {}, S.meta.phases[p.phase] || p.phase), h("td", {}, h("span", { class: "chip " + p.status }, p.status)),
    h("td", {}, p.pl || "–"), h("td", {}, bar(p.verbrauch_pct, 80), h("span", { class: "small" }, fmt(p.verbrauch_pct) + " %")),
    h("td", {}, fmt(p.fortschritt_pct) + " %"), h("td", {}, ampel(p.ampel)),
    h("td", { class: "small" }, p.warnungen.join("; "))));
  $app().replaceChildren(h("h1", {}, "Projektübersicht"),
    h("div", { class: "grid g3" },
      h("div", { class: "card" }, h("div", { class: "kpi" }, d.projekte.filter(p => p.status === "aktiv").length, h("small", {}, "aktive Projekte"))),
      h("div", { class: "card" }, h("div", { class: "kpi" }, d.postausgang, h("small", {}, "Entwürfe im Postausgang"))),
      h("div", { class: "card" }, h("div", { class: "kpi" }, d.projekte.filter(p => p.warnungen.length).length, h("small", {}, "Projekte mit Warnungen")))),
    notes.length ? h("div", { class: "card" }, h("h2", {}, "Benachrichtigungen"), notes) : null,
    h("div", { class: "card" }, h("table", {}, h("tr", {}, ["Nr.", "Projekt", "Phase", "Status", "Projektleiter", "Stunden", "Fortschritt", "Dreieck", "Warnungen"].map(x => h("th", {}, x))), rows),
      d.projekte.length ? null : h("p", { class: "muted" }, "Noch keine Projekte.")));
}

function newProjectView() {
  const f = { number: h("input"), title: h("input"), customer: h("input"), customer_email: h("input", { type: "email" }),
    hourly_rate: h("input", { type: "number", value: 95 }) };
  const flags = Object.entries(S.meta.flags).filter(([k]) => k !== "mehrbedarf").map(([k, l]) => [k, h("input", { type: "checkbox" }), l]);
  $app().replaceChildren(h("h1", {}, "Neues Projekt (Angebotsphase)"), h("div", { class: "card" },
    h("div", { class: "grid g2" }, h("div", {}, h("label", {}, "Projekt-/Angebotsnummer"), f.number), h("div", {}, h("label", {}, "Titel"), f.title),
      h("div", {}, h("label", {}, "Kunde"), f.customer), h("div", {}, h("label", {}, "E-Mail Kunde"), f.customer_email),
      h("div", {}, h("label", {}, "Stundensatz (€)"), f.hourly_rate)),
    h("h3", {}, "Projektmerkmale"), flags.map(([k, cb, l]) => h("label", { class: "cb" }, cb, l)),
    h("p", {}, h("button", { onclick: guard(async () => {
      const r = await api("POST", "/api/projects", { number: f.number.value, title: f.title.value, customer: f.customer.value,
        customer_email: f.customer_email.value, hourly_rate: +f.hourly_rate.value || 0,
        flags: Object.fromEntries(flags.map(([k, cb]) => [k, cb.checked])) });
      toast("Projekt angelegt"); go("/projekt/" + r.project.id);
    }) }, "Projekt anlegen"))));
}

// ------------------------------------------------------------------ Projekt
async function projectView(pid) {
  const d = await api("GET", `/api/projects/${pid}`);
  S.project = d;
  const p = d.project;
  const tabs = { prozess: "Prozess", controlling: "Controlling", listen: "Positionen", dokumente: "Dokumente",
    kontakte: "Kontakte & Infos", claims: "Claims", post: "Postausgang", zeiten: "Stunden", stamm: "Stammdaten" };
  const body = { prozess: processTab, controlling: controllingTab, listen: listsTab, dokumente: docsTab, kontakte: contactsTab,
    claims: claimsTab, post: projectOutboxTab, zeiten: timesTab, stamm: masterTab }[S.tab](d);
  const flagChips = Object.entries(p.flags).filter(([, v]) => v).map(([k]) => h("span", { class: "chip" }, S.meta.flags[k].split(" (")[0]));
  $app().replaceChildren(
    h("div", { class: "row" }, h("h1", {}, p.number, " – ", p.title), h("span", { class: "chip " + p.status }, p.status),
      h("span", { class: "chip offen" }, S.meta.phases[p.phase] || p.phase), ...flagChips,
      h("a", { class: "right small", href: `/api/projects/${pid}/export` }, "Export (JSON)")),
    h("p", { class: "muted" }, p.customer, " · Projektleitung: ", d.pl ? d.pl.display_name : "noch nicht zugewiesen",
      " · Budget ", fmt(d.controlling.budget_stunden), " h · Auftragswert ", eur(p.order_amount)),
    h("div", { class: "tabs" }, Object.entries(tabs).map(([k, l]) => h("a", { class: S.tab === k ? "active" : "", onclick: () => { S.tab = k; render(); } }, l))),
    body);
}

function processTab(d) {
  const p = d.project;
  const phases = {};
  for (const s of d.steps) (phases[s.phase] = phases[s.phase] || []).push(s);
  return h("div", {}, Object.entries(phases).map(([ph, steps]) => h("div", { class: "phase" },
    h("h3", {}, S.meta.phases[ph]), steps.map(s => stepView(p, s)))));
}

function stepView(p, s) {
  const isOpen = !!S.open[s.key];
  const blocked = s.blockiert_durch.length > 0 && !s.continuous && s.status !== "erledigt";
  const cls = `step l${Math.min(s.level, 3)}` + (blocked ? " blocked" : "");
  const head = h("div", { class: "head", onclick: () => { S.open[s.key] = !isOpen; render(); } },
    h("span", { class: "key" }, s.key), h("span", { class: "t" }, s.title,
      s.optional ? h("span", { class: "small muted" }, " (optional)") : null,
      s.continuous ? h("span", { class: "small muted" }, " (laufend)") : null),
    s.done_by ? h("span", { class: "small muted" }, s.done_by, " · ", dt(s.done_at)) : null,
    h("span", { class: "chip " + s.status }, { offen: "offen", in_arbeit: "in Arbeit", erledigt: "erledigt", entfaellt: "entfällt" }[s.status]));
  const el = h("div", { class: cls }, head);
  if (isOpen && s.status !== "entfaellt") el.append(stepBody(p, s, blocked));
  return el;
}

function compareTable(res) {
  if (!res) return null;
  const [ls, li] = res.labels || ["Soll", "Ist"];
  return h("div", {}, h("div", { class: "notice " + (res.ok ? "ok" : "") },
      res.ok ? "Abgleich ohne Abweichungen" : `${res.abweichungen.length} Abweichung(en)`,
      ` · Summe ${ls}: ${eur(res.summe_soll)} · ${li}: ${eur(res.summe_ist)} · Differenz ${eur(res.differenz)}`),
    res.abweichungen.length ? h("table", {}, h("tr", {}, ["Art", "Position", ls, li, "Hinweis"].map(x => h("th", {}, x))),
      res.abweichungen.map(a => h("tr", {}, h("td", {}, a.art), h("td", {}, a.position, h("div", { class: "small muted" }, a.text)),
        h("td", {}, fmt(a[ls], 2)), h("td", {}, fmt(a[li], 2)), h("td", {}, a.hinweis)))) : null);
}

function stepBody(p, s, blocked) {
  const out = h("div", { class: "body" });
  if (s.hint) out.append(h("p", { class: "muted" }, s.hint));
  if (blocked) out.append(h("div", { class: "notice" }, "Wartet auf: " + s.blockiert_durch.join(", ")));
  if (s.data && s.data.abgleich) out.append(compareTable(s.data.abgleich));
  if (s.data && s.data.mehrbedarf && s.data.mehrbedarf.length) out.append(h("div", { class: "notice" }, "Mehrbedarf: ",
    s.data.mehrbedarf.map(i => `${fmt(i.menge)} × ${i.artikel || i.text}`).join(", ")));
  if (s.data && s.data.terminplan) out.append(h("table", {}, h("tr", {}, h("th", {}, "Aufgabe"), h("th", {}, "Fällig")),
    s.data.terminplan.map(t => h("tr", {}, h("td", {}, t.title), h("td", {}, t.due)))));
  if (s.key === "4.1") out.append(controllingTab(S.project, true));
  if (s.note) out.append(h("p", { class: "small" }, "Notiz: ", s.note));
  const area = h("div");
  if (p.status === "aktiv") {
    out.append(h("div", { class: "row" }, s.actions.map(a => h("button", { class: "sec", disabled: blocked && !s.continuous,
      onclick: guard(() => openAction(p, s, a, area)) }, S.meta.actions[a].label))));
    out.append(area);
    if (!s.group) {
      const note = h("input", { placeholder: "Notiz (optional)" });
      const reason = h("input", { placeholder: "Begründung zum Übersteuern von Befunden" });
      const fb = h("div");
      if (s.status !== "erledigt") {
        out.append(h("h3", {}, "Schritt abschließen"), h("div", { class: "grid g2" }, note, reason), fb,
          h("p", {}, h("button", { disabled: blocked, onclick: guard(async () => {
            fb.replaceChildren();
            try {
              await api("POST", `/api/projects/${p.id}/steps/${s.key}/complete`, { note: note.value, override_reason: reason.value });
              toast(`${s.key} erledigt`); S.open[s.key] = false; render();
            } catch (e) {
              if (e.detail && e.detail.befunde) fb.replaceChildren(h("div", { class: "notice err" }, e.detail.message,
                h("ul", {}, e.detail.befunde.map(b => h("li", {}, b.text, b.hard ? " (muss erfüllt sein)" : "")))));
              else throw e;
            }
          }) }, "Als erledigt markieren")));
      } else {
        const why = h("input", { placeholder: "Grund für Wiedereröffnung" });
        out.append(h("div", { class: "row" }, why, h("button", { class: "sec", onclick: guard(async () => {
          await api("POST", `/api/projects/${p.id}/steps/${s.key}/reopen`, { reason: why.value }); render(); }) }, "Wieder öffnen")));
      }
    } else out.append(h("p", { class: "small muted" }, "Wird automatisch erledigt, sobald alle Unterschritte erledigt sind."));
  }
  return out;
}

const ITEM_COLS = [["artikel", "Artikel", "text"], ["text", "Bezeichnung", "text"], ["menge", "Menge", "number"],
  ["einheit", "Einheit", "text"], ["preis", "Preis €", "number"], ["typ", "Typ", "select"], ["rolle", "Rolle", "text"]];
const TYPES = ["material", "dienstleistung", "stunden", "extern", "sonstiges"];

function itemsEditor(spec) {
  const rows = [];
  const tbody = h("tbody");
  const add = item => {
    const cells = {};
    const tr = h("tr", {}, ITEM_COLS.map(([k, , t]) => {
      const inp = t === "select" ? h("select", {}, TYPES.map(x => h("option", { value: x }, x))) : h("input", { type: t === "number" ? "number" : "text", step: "any" });
      inp.value = item[k] !== undefined ? item[k] : (k === "typ" ? (spec.default_typ || "material") : (k === "einheit" ? "Stk" : ""));
      cells[k] = inp; return h("td", {}, inp);
    }), h("td", {}, h("button", { class: "small sec", onclick: () => { tr.remove(); rows.splice(rows.indexOf(cells), 1); } }, "×")));
    rows.push(cells); tbody.append(tr);
  };
  (spec.default || []).forEach(add);
  const el = h("div", {}, h("table", { class: "items" }, h("thead", {}, h("tr", {}, ITEM_COLS.map(c => h("th", {}, c[1])), h("th", {}))), tbody),
    h("button", { class: "small sec", onclick: () => add({}) }, "+ Position"));
  el.getValue = () => rows.map(c => Object.fromEntries(Object.entries(c).map(([k, i]) => [k, i.type === "number" ? (i.value === "" ? 0 : +i.value) : i.value])))
    .filter(r => r.artikel || r.text);
  return el;
}

async function openAction(p, s, name, area) {
  const sp = await api("GET", `/api/projects/${p.id}/steps/${s.key}/actions/${name}`);
  const fields = {};
  const form = h("div", { class: "card" }, h("h3", {}, sp.label));
  if (!sp.erlaubt) form.append(h("div", { class: "notice err" }, "Ihre Rolle darf diese Aktion nicht ausführen."));
  for (const i of sp.inputs) {
    let inp;
    if (i.type === "items") inp = itemsEditor(i);
    else if (i.type === "textarea") inp = h("textarea", { value: i.default || "" });
    else if (i.type === "select") inp = h("select", {}, (i.required && !i.options_from ? [] : [h("option", { value: "" }, "–")]).concat(
      (i.options || []).map(o => typeof o === "object" ? h("option", { value: o.value }, o.label) : h("option", { value: o }, o))));
    else if (i.type === "checkbox") inp = h("input", { type: "checkbox", checked: !!i.default });
    else inp = h("input", { type: i.type === "number" ? "number" : i.type, step: "any", value: i.default !== undefined ? i.default : "" });
    if (i.type === "select" && i.options_from && i.options && i.options.length && i.options[0].value === "" ) inp.firstChild.remove();
    fields[i.name] = [i, inp];
    form.append(i.type === "checkbox" ? h("label", { class: "cb" }, inp, i.label) : h("div", {}, h("label", {}, i.label + (i.required ? " *" : "")), inp));
  }
  const res = h("div");
  form.append(res, h("p", { class: "row" }, h("button", { disabled: !sp.erlaubt, onclick: guard(async () => {
    const inputs = {};
    for (const [k, [i, inp]] of Object.entries(fields)) inputs[k] = i.type === "items" ? inp.getValue() : i.type === "checkbox" ? inp.checked : inp.value;
    const r = await api("POST", `/api/projects/${p.id}/steps/${s.key}/actions/${name}`, { inputs });
    toast(r.message || "Erledigt"); S.open[s.key] = true; await render();
  }) }, "Ausführen"), h("button", { class: "sec", onclick: () => area.replaceChildren() }, "Abbrechen")));
  area.replaceChildren(form);
}

function triangle(tri) {
  const NS = "http://www.w3.org/2000/svg";
  const sv = (t, a, txt) => { const e = document.createElementNS(NS, t); for (const [k, v] of Object.entries(a)) e.setAttribute(k, v); if (txt !== undefined) e.textContent = txt; return e; };
  const col = { gruen: "#2f9e44", gelb: "#f0b429", rot: "#d64545", grau: "#9aa5b1" };
  const svg = sv("svg", { viewBox: "0 0 320 270", width: "320", height: "270", role: "img", "aria-label": "Magisches Dreieck" });
  const P = { leistung: [160, 40], zeit: [40, 230], kosten: [280, 230] };
  svg.append(sv("polygon", { points: "160,40 40,230 280,230", fill: "#e7f0fa", stroke: "#0b5cad", "stroke-width": "2" }));
  for (const [k, [x, y]] of Object.entries(P)) {
    svg.append(sv("circle", { cx: x, cy: y, r: 22, fill: col[tri[k].ampel], stroke: "#fff", "stroke-width": "3" }));
    svg.append(sv("text", { x, y: y + 5, "text-anchor": "middle", fill: "#fff", "font-size": "13", "font-weight": "700" }, tri[k].wert === null ? "–" : fmt(tri[k].wert, 2)));
    svg.append(sv("text", { x, y: k === "leistung" ? y - 28 : y + 36, "text-anchor": "middle", "font-size": "13", fill: "#1f2933" },
      { leistung: "Leistung", zeit: "Zeit (SPI)", kosten: "Kosten (CPI)" }[k]));
  }
  return svg;
}

function controllingTab(d, compact) {
  const k = d.controlling;
  const tbl = [["Budget inkl. Nachträge", fmt(k.budget_stunden) + " h"], ["Ist-Stunden", fmt(k.ist_stunden) + " h"],
    ["Verbrauch / Claiming-Schwelle", fmt(k.verbrauch_pct) + " % / " + fmt(k.claim_schwelle_pct) + " %"],
    ["Fortschritt (Ist / Plan)", fmt(k.fortschritt_pct) + " % / " + (k.plan_fortschritt_pct === null ? "–" : fmt(k.plan_fortschritt_pct) + " %")],
    ["Earned Value", fmt(k.ev_stunden) + " h"], ["Hochrechnung (EAC)", k.eac_stunden ? fmt(k.eac_stunden) + " h" : "–"],
    ["Ist-Kosten (Stunden + Fremdleistung)", eur(k.ist_kosten)], ["Bestellwert Einkauf", eur(k.bestellwert_einkauf)],
    ["Plan-Erlös", eur(k.erloes_plan)], ["Deckungsbeitrag (Plan-Erlös − Ist)", eur(k.deckungsbeitrag)],
    ["Offene Claims / Kundeninfos", `${k.offene_claims} / ${k.offene_kundeninfos}`], ["Schritte", `${k.schritte_erledigt} / ${k.schritte_gesamt}`]];
  return h("div", { class: "grid g2" },
    h("div", { class: "card" }, h("h3", {}, "Magisches Dreieck"), triangle(k.dreieck),
      ["leistung", "zeit", "kosten"].map(x => h("p", { class: "small" }, h("span", { class: "dot " + k.dreieck[x].ampel }), k.dreieck[x].text))),
    h("div", { class: "card" }, h("h3", {}, "Kennzahlen"), bar(k.verbrauch_pct, k.claim_schwelle_pct),
      h("table", {}, tbl.map(([a, b]) => h("tr", {}, h("td", {}, a), h("td", { class: "n" }, b)))),
      k.warnungen.length ? h("div", { class: "notice err" }, h("ul", {}, k.warnungen.map(w => h("li", {}, w)))) : h("div", { class: "notice ok" }, "Keine Warnungen")));
}

function listsTab(d) {
  return h("div", {}, d.lists.slice().reverse().map(l => h("div", { class: "card" },
    h("div", { class: "row" }, h("b", {}, l.title), h("span", { class: "chip" }, l.kind), h("span", { class: "chip" }, l.status),
      h("span", { class: "small muted" }, `V${l.version} · ${l.created_by} · ${dt(l.created_at)}`), h("b", { class: "right" }, eur(l.total))),
    h("table", { class: "small" }, h("tr", {}, ["Pos", "Artikel", "Bezeichnung", "Menge", "Preis", "Typ"].map(x => h("th", {}, x))),
      l.items.map(i => h("tr", {}, h("td", {}, i.pos), h("td", {}, i.artikel), h("td", {}, i.text), h("td", { class: "n" }, fmt(i.menge, 2) + " " + i.einheit),
        h("td", { class: "n" }, eur(i.preis)), h("td", {}, i.typ))))))) ;
}

function docsTab(d) {
  return h("div", { class: "card" }, h("table", {}, h("tr", {}, ["Dokument", "Art", "Erstellt", "Ablage"].map(x => h("th", {}, x))),
    d.documents.map(x => h("tr", {}, h("td", {}, h("a", { href: `/api/projects/${d.project.id}/documents/${x.id}`, target: "_blank", rel: "noopener" }, x.title),
      x.ai_generated ? h("span", { class: "chip ki" }, "KI") : null), h("td", {}, x.kind), h("td", { class: "small" }, x.created_by, " · ", dt(x.created_at)),
      h("td", { class: "small mono" }, x.ext_ref)))), d.documents.length ? null : h("p", { class: "muted" }, "Noch keine Dokumente."));
}

function contactsTab(d) {
  return h("div", { class: "grid g2" },
    h("div", { class: "card" }, h("h3", {}, "Kommunikationsübersicht"), h("table", {}, h("tr", {}, ["Name", "Rolle", "Kontakt", "Kanal", "Esk.", "Status", ""].map(x => h("th", {}, x))),
      d.contacts.map(c => h("tr", {}, h("td", {}, c.name, h("div", { class: "small muted" }, c.company)), h("td", {}, c.role), h("td", { class: "small" }, c.email, h("br"), c.phone),
        h("td", {}, c.channel), h("td", {}, c.escalation), h("td", {}, c.receives_status ? "✓" : ""),
        h("td", {}, h("button", { class: "small sec", onclick: guard(async () => { await api("DELETE", `/api/projects/${d.project.id}/contacts/${c.id}`); render(); }) }, "×"))))),
      h("p", { class: "small muted" }, "Neue Kontakte im Prozessschritt 3.2.2 erfassen.")),
    h("div", { class: "card" }, h("h3", {}, "Angeforderte Kundeninformationen"), h("table", {}, h("tr", {}, ["Information", "Frist", "Status"].map(x => h("th", {}, x))),
      d.infos.map(i => h("tr", {}, h("td", {}, i.item), h("td", {}, i.due), h("td", {}, h("span", { class: "chip " + (i.status === "erhalten" ? "erledigt" : "in_arbeit") }, i.status)))))));
}

function claimsTab(d) {
  return h("div", { class: "card" }, h("p", { class: "muted" }, "Claiming automatisch ab ", fmt(d.controlling.claim_schwelle_pct), " % der kalkulierten Stunden (einstellbar in 4.3) oder manuell bei Änderung/Ergänzung (4.2)."),
    h("table", {}, h("tr", {}, ["#", "Anlass", "Beschreibung", "Stunden", "Betrag", "Status", "Erstellt"].map(x => h("th", {}, x))),
      d.claims.map(c => h("tr", {}, h("td", {}, c.id), h("td", {}, c.trigger), h("td", {}, c.description), h("td", { class: "n" }, fmt(c.hours)),
        h("td", { class: "n" }, eur(c.amount)), h("td", {}, h("span", { class: "chip" }, c.status)), h("td", { class: "small" }, c.created_by, " · ", dt(c.created_at))))));
}

function timesTab(d) {
  return h("div", { class: "card" }, h("p", { class: "muted" }, "Buchungen über Schritt 4.1 (manuell / PSI Stundenbogen) und 3.9.1 (Service)."),
    h("table", {}, h("tr", {}, ["Datum", "Person", "Stunden", "Tätigkeit", "Quelle"].map(x => h("th", {}, x))),
      d.zeiten.map(t => h("tr", {}, h("td", {}, t.day), h("td", {}, t.person), h("td", { class: "n" }, fmt(t.hours, 2)), h("td", {}, t.activity), h("td", {}, t.source)))));
}

function masterTab(d) {
  const p = d.project;
  const f = { title: h("input", { value: p.title }), customer: h("input", { value: p.customer }), customer_email: h("input", { value: p.customer_email }),
    hourly_rate: h("input", { type: "number", value: p.hourly_rate }) };
  const flags = Object.entries(S.meta.flags).filter(([k]) => k !== "mehrbedarf").map(([k, l]) => [k, h("input", { type: "checkbox", checked: !!p.flags[k] }), l]);
  return h("div", { class: "card" }, h("div", { class: "grid g2" }, Object.entries(f).map(([k, i]) => h("div", {}, h("label", {}, { title: "Titel", customer: "Kunde", customer_email: "E-Mail Kunde", hourly_rate: "Stundensatz" }[k]), i))),
    h("h3", {}, "Projektmerkmale (steuern bedingte Schritte)"), flags.map(([k, cb, l]) => h("label", { class: "cb" }, cb, l)),
    h("p", { class: "small muted" }, "Mehrbedarf wird automatisch in 3.3 ermittelt: ", p.flags.mehrbedarf ? "ja" : "nein"),
    h("p", { class: "row" }, h("button", { onclick: guard(async () => {
      await api("PATCH", `/api/projects/${p.id}`, { title: f.title.value, customer: f.customer.value, customer_email: f.customer_email.value,
        hourly_rate: +f.hourly_rate.value, flags: Object.fromEntries(flags.map(([k, cb]) => [k, cb.checked])) });
      toast("Gespeichert"); render(); }) }, "Speichern"),
      p.status === "aktiv" ? h("button", { class: "warn right", onclick: guard(async () => {
        if (!confirm("Projekt wirklich stornieren?")) return;
        await api("PATCH", `/api/projects/${p.id}`, { status: "storniert" }); render(); }) }, "Projekt stornieren") : null));
}

// ------------------------------------------------------------------ Postausgang
function outboxCard(o, after) {
  const to = h("input", { value: o.to_addrs.join(", ") }), subj = h("input", { value: o.subject }), body = h("textarea", { value: o.body, rows: 10 });
  const ki = h("input", { type: "checkbox" });
  return h("div", { class: "card" }, h("div", { class: "row" }, h("b", {}, o.number || ""), h("span", { class: "chip" }, o.kind),
      o.ai_generated ? h("span", { class: "chip ki" }, "KI-generiert – bitte prüfen") : null, h("span", { class: "small muted right" }, o.created_by, " · ", dt(o.created_at))),
    h("label", {}, "An (kommagetrennt)"), to, h("label", {}, "Betreff"), subj, h("label", {}, "Text"), body,
    o.ai_generated ? h("label", { class: "cb" }, ki, "Ich habe den KI-Entwurf inhaltlich geprüft") : null,
    h("p", { class: "row" },
      h("button", { class: "sec", onclick: guard(async () => { await api("PATCH", `/api/outbox/${o.id}`, { to: to.value.split(","), subject: subj.value, body: body.value }); toast("Gespeichert"); }) }, "Speichern"),
      h("button", { onclick: guard(async () => {
        await api("PATCH", `/api/outbox/${o.id}`, { to: to.value.split(","), subject: subj.value, body: body.value });
        const r = await api("POST", `/api/outbox/${o.id}/send`, { ki_geprueft: ki.checked }); toast(r.hinweis); after(); }) }, "Freigeben & senden"),
      h("button", { class: "warn", onclick: guard(async () => { await api("POST", `/api/outbox/${o.id}/discard`); after(); }) }, "Verwerfen")));
}

function projectOutboxTab(d) {
  const drafts = d.outbox.filter(o => o.status === "entwurf");
  return h("div", {}, drafts.map(o => outboxCard(o, render)),
    h("div", { class: "card" }, h("h3", {}, "Verlauf"), h("table", {}, d.outbox.filter(o => o.status !== "entwurf").map(o =>
      h("tr", {}, h("td", {}, o.subject), h("td", {}, o.to_addrs.join(", ")), h("td", {}, o.status), h("td", { class: "small" }, o.decided_by, " · ", dt(o.decided_at)))))));
}

async function outboxView() {
  const items = await api("GET", "/api/outbox?status=entwurf");
  $app().replaceChildren(h("h1", {}, "Postausgang (Freigabe erforderlich)"),
    h("p", { class: "muted" }, "Alle E-Mails – auch automatisch erzeugte Statusberichte und KI-Entwürfe – werden erst nach menschlicher Freigabe versendet."),
    items.length ? items.map(o => outboxCard(o, render)) : h("p", { class: "muted" }, "Keine offenen Entwürfe."));
}

async function workloadView() {
  const rows = await api("GET", "/api/pl/auslastung");
  $app().replaceChildren(h("h1", {}, "Auslastung Projektleiter"), h("div", { class: "card" },
    h("p", { class: "muted" }, "Offene PL-Stunden aktiver Projekte ÷ Kapazität im Planungshorizont. Der Vorschlag bei der PL-Auswahl nimmt die geringste Auslastung."),
    h("table", {}, h("tr", {}, ["Projektleiter", "Aktive Projekte", "Offene PL-Stunden", "Kapazität (h)", "Auslastung"].map(x => h("th", {}, x))),
      rows.map(r => h("tr", {}, h("td", {}, r.name), h("td", { class: "n" }, r.aktive_projekte), h("td", { class: "n" }, fmt(r.offene_pl_stunden)),
        h("td", { class: "n" }, fmt(r.kapazitaet_stunden)), h("td", {}, bar(r.auslastung_pct, 85), fmt(r.auslastung_pct) + " %"))))));
}

// ------------------------------------------------------------------ Administration
async function adminView(sub) {
  const tabs = {};
  if (can("admin.users")) tabs.benutzer = "Benutzer & Rollen";
  if (can("admin.integrations")) tabs.schnittstellen = "Schnittstellen";
  if (can("admin.settings")) tabs.einstellungen = "Einstellungen";
  if (can("admin.audit")) tabs.audit = "Audit-Log";
  if (!tabs[sub]) sub = Object.keys(tabs)[0];
  const content = await ({ benutzer: usersAdmin, schnittstellen: integrationsAdmin, einstellungen: settingsAdmin, audit: auditAdmin }[sub])();
  $app().replaceChildren(h("h1", {}, "Administration"), h("div", { class: "tabs" }, Object.entries(tabs).map(([k, l]) =>
    h("a", { class: k === sub ? "active" : "", onclick: () => go("/admin/" + k) }, l))), content);
}

async function usersAdmin() {
  const users = await api("GET", "/api/users");
  const roles = S.meta.roles;
  const nf = { username: h("input"), display_name: h("input"), email: h("input", { type: "email" }), password: h("input", { type: "password", autocomplete: "new-password" }),
    capacity: h("input", { type: "number", value: 40 }) };
  const rcb = Object.keys(roles).map(r => [r, h("input", { type: "checkbox" })]);
  return h("div", {}, h("div", { class: "card" }, h("table", {}, h("tr", {}, ["Benutzer", "Rollen", "Kapazität h/W", "2FA", "Aktiv", "Letzte Anmeldung", ""].map(x => h("th", {}, x))),
    users.map(u => {
      const cbs = Object.keys(roles).map(r => [r, h("input", { type: "checkbox", checked: u.roles.includes(r) })]);
      const cap = h("input", { type: "number", value: u.capacity_hours_week });
      return h("tr", {}, h("td", {}, h("b", {}, u.username), h("div", { class: "small muted" }, u.display_name, " ", u.email)),
        h("td", { class: "small" }, cbs.map(([r, cb]) => h("label", { class: "cb", title: roles[r] }, cb, r))), h("td", {}, cap),
        h("td", {}, u.totp ? "✓" : "–"), h("td", {}, u.active ? "✓" : "gesperrt"), h("td", { class: "small" }, dt(u.last_login)),
        h("td", {}, h("div", { class: "row" },
          h("button", { class: "small", onclick: guard(async () => { await api("PATCH", `/api/users/${u.id}`, { roles: cbs.filter(c => c[1].checked).map(c => c[0]), capacity_hours_week: +cap.value }); toast("Gespeichert"); }) }, "Speichern"),
          h("button", { class: "small sec", onclick: guard(async () => { const pw = prompt("Neues Startpasswort (min. 12 Zeichen):"); if (pw) { await api("PATCH", `/api/users/${u.id}`, { reset_password: pw }); toast("Passwort zurückgesetzt"); } }) }, "Passwort"),
          h("button", { class: "small sec", onclick: guard(async () => { await api("PATCH", `/api/users/${u.id}`, { reset_totp: true }); toast("2FA zurückgesetzt"); render(); }) }, "2FA reset"),
          h("button", { class: "small warn", onclick: guard(async () => { await api("PATCH", `/api/users/${u.id}`, { active: !u.active }); render(); }) }, u.active ? "Sperren" : "Entsperren"))));
    }))),
    h("div", { class: "card" }, h("h3", {}, "Benutzer anlegen"), h("div", { class: "grid g3" },
      Object.entries(nf).map(([k, i]) => h("div", {}, h("label", {}, { username: "Benutzername", display_name: "Name", email: "E-Mail", password: "Startpasswort", capacity: "Kapazität h/Woche" }[k]), i))),
      h("label", {}, "Rollen"), h("div", { class: "row" }, rcb.map(([r, cb]) => h("label", { class: "cb", title: roles[r] }, cb, r))),
      h("p", {}, h("button", { onclick: guard(async () => {
        await api("POST", "/api/users", { username: nf.username.value, display_name: nf.display_name.value, email: nf.email.value, password: nf.password.value,
          capacity_hours_week: +nf.capacity.value, roles: rcb.filter(c => c[1].checked).map(c => c[0]) });
        toast("Benutzer angelegt"); render(); }) }, "Anlegen"))));
}

async function integrationsAdmin() {
  const d = await api("GET", "/api/admin/integrations");
  return h("div", {}, h("div", { class: "notice" }, "Ausgehende Verbindungen nur zu: ", d.allowlist.length ? d.allowlist.join(", ") : "– (keine; PROJEKTHUB_OUTBOUND_ALLOWLIST setzen)",
      ". Ohne aktive Schnittstelle werden die Schritte manuell erledigt und im ProjektHub dokumentiert."),
    h("div", { class: "grid g2" }, d.integrationen.map(i => {
      const en = h("input", { type: "checkbox", checked: i.enabled });
      const mode = h("select", {}, ["simulation", "live"].map(m => h("option", { value: m }, m))); mode.value = i.mode;
      const cfg = h("textarea", { value: JSON.stringify(i.config, null, 2), class: "mono", rows: 5 });
      const sec = h("input", { type: "password", placeholder: i.secret_gesetzt ? "•••••• (gesetzt – leer lassen = unverändert)" : "Secret / Token", autocomplete: "off" });
      return h("div", { class: "card" }, h("div", { class: "row" }, h("b", {}, i.label), h("span", { class: "chip" }, i.kategorie),
          h("span", { class: "chip " + (i.enabled ? "erledigt" : "") }, i.enabled ? i.mode : "aus")),
        h("p", { class: "small muted" }, "Operationen: ", i.operationen.join(", ")),
        h("p", { class: "small muted" }, "Konfiguration: ", i.konfiguration.join(" · ")),
        h("label", { class: "cb" }, en, "aktiv"), h("label", {}, "Modus"), mode, h("label", {}, "Konfiguration (JSON)"), cfg, h("label", {}, "Secret"), sec,
        h("p", {}, h("button", { onclick: guard(async () => {
          let c; try { c = JSON.parse(cfg.value || "{}"); } catch (e) { throw new Error("Konfiguration ist kein gültiges JSON"); }
          await api("PUT", `/api/admin/integrations/${i.name}`, { enabled: en.checked, mode: mode.value, config: c, secret: sec.value || null });
          toast("Gespeichert"); render(); }) }, "Speichern")));
    })));
}

async function settingsAdmin() {
  const s = await api("GET", "/api/admin/settings");
  const ta = h("textarea", { class: "mono", rows: 24, value: JSON.stringify(s, null, 2) });
  return h("div", { class: "card" }, h("p", { class: "muted" }, "claim_threshold_default (0,8 = 80 %), status_interval_default_days, invoice_tolerance_pct, pl_planning_horizon_weeks, ",
      "mail_kanal (manuell | mailhub | m365), E-Mail-Adressen für Orderhandling/Service/PxCC, planner_template (Projektvorlage für MS Planner)."),
    ta, h("p", {}, h("button", { onclick: guard(async () => {
      let v; try { v = JSON.parse(ta.value); } catch (e) { throw new Error("Kein gültiges JSON"); }
      await api("PUT", "/api/admin/settings", v); toast("Gespeichert"); }) }, "Speichern"),
      " ", h("button", { class: "sec", onclick: guard(async () => { const r = await api("POST", "/api/jobs/run"); toast(`Jobs: ${r.claims} Claims, ${r.statusberichte} Statusberichte, ${r.erinnerungen} Erinnerungen`); }) }, "Hintergrundjobs jetzt ausführen")));
}

async function auditAdmin() {
  const [rows, ver] = await Promise.all([api("GET", "/api/admin/audit?limit=300"), api("GET", "/api/admin/audit/verify")]);
  return h("div", { class: "card" }, h("div", { class: "notice " + (ver.ok ? "ok" : "err") }, ver.ok ? `Integrität geprüft: ${ver.entries} Einträge, Hash-Kette intakt.` : `Hash-Kette unterbrochen bei Eintrag ${ver.broken_at}!`),
    h("table", { class: "small" }, h("tr", {}, ["Zeit", "Benutzer", "Aktion", "Projekt", "Details"].map(x => h("th", {}, x))),
      rows.map(r => h("tr", {}, h("td", {}, dt(r.ts)), h("td", {}, r.actor), h("td", {}, r.action), h("td", {}, r.project_id || ""), h("td", { class: "mono" }, JSON.stringify(r.detail))))));
}

boot();
