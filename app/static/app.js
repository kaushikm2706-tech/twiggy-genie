// Twiggy Genie web app. Plain JavaScript, no build step. All text from the server goes through
// textContent (never innerHTML), so a malicious dish or restaurant name cannot inject markup.
"use strict";
const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
const store = { get(k) { try { return localStorage.getItem(k); } catch { return null; } }, set(k, v) { try { localStorage.setItem(k, v); } catch {} }, del(k) { try { localStorage.removeItem(k); } catch {} } };

let token = store.get("tg_token"), convId = null, meta = null, busy = false, currentGenie = null, lastPreviewCard = null;
const ALLERGEN_LABEL = { dairy: "Dairy", gluten: "Gluten", soy: "Soy", peanut: "Peanut", tree_nut: "Tree nuts", egg: "Egg", shellfish: "Shellfish" };
const rupee = (n) => "₹" + Number(n).toLocaleString("en-IN");

async function api(path, opts = {}) {
  const r = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", ...(token ? { Authorization: "Bearer " + token } : {}), ...(opts.headers || {}) } });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) { const d = body.error || body.detail || {}; throw new Error(d.message || (typeof d === "string" ? d : "Request failed")); }
  return body;
}

// ------------------------------------------------------------------ welcome screen
let mode = "guest";
function setMode(m) {
  mode = m;
  for (const [id, k] of [["tabGuest", "guest"], ["tabSignup", "signup"], ["tabLogin", "login"]]) $(id).classList.toggle("on", k === m);
  $("emailRows").hidden = m === "guest";
  $("profileRows").hidden = m === "login";
  $("authBtn").textContent = m === "login" ? "Log in" : m === "signup" ? "Create account" : "Start ordering";
}
async function initWelcome() {
  meta = await (await fetch("/api/meta")).json();
  $("city").innerHTML = ""; meta.cities.forEach((c) => $("city").append(new Option(c, c)));
  const chips = $("allergenChips");
  meta.allergens.forEach((a) => { const b = el("button", "", ALLERGEN_LABEL[a] || a); b.type = "button"; b.dataset.a = a; b.onclick = () => b.classList.toggle("on"); chips.append(b); });
  $("tabGuest").onclick = () => setMode("guest"); $("tabSignup").onclick = () => setMode("signup"); $("tabLogin").onclick = () => setMode("login");
  $("authForm").onsubmit = async (e) => {
    e.preventDefault(); $("authErr").textContent = ""; $("authBtn").disabled = true;
    try {
      const profile = { diet: $("diet").value, city: $("city").value, allergens: [...chips.querySelectorAll(".on")].map((b) => b.dataset.a), budget: Number($("budget").value) || null };
      let res;
      if (mode === "guest") res = await api("/api/eval/token", { method: "POST", body: JSON.stringify(profile) });
      else if (mode === "signup") res = await api("/api/auth/signup", { method: "POST", body: JSON.stringify({ ...profile, name: $("name").value, email: $("email").value, password: $("password").value }) });
      else res = await api("/api/auth/login", { method: "POST", body: JSON.stringify({ email: $("email").value, password: $("password").value }) });
      token = res.token; store.set("tg_token", token);
      if (mode === "guest" && $("name").value) await api("/api/me", { method: "PUT", body: JSON.stringify({ name: $("name").value }) });
      await startApp();
    } catch (err) { $("authErr").textContent = err.message; } finally { $("authBtn").disabled = false; }
  };
  setMode("guest");
}

// ------------------------------------------------------------------ main app
async function startApp() {
  let me;
  try { me = await api("/api/me"); } catch { token = null; store.del("tg_token"); $("welcome").hidden = false; $("app").hidden = true; return; }
  $("welcome").hidden = true; $("app").hidden = false;
  convId = null; $("log").innerHTML = ""; lastPreviewCard = null;
  renderProfile(me);
  const ctx = await api("/api/genie/context");
  const b = $("brainBadge");
  b.textContent = ctx.brain === "llm" ? "AI: " + ctx.model : "offline demo brain"; b.className = "badge" + (ctx.brain === "llm" ? "" : " warn");
  b.title = ctx.brain === "llm" ? "Replies are written by a language model; every rule is enforced by server code." : "No LLM key is configured, so a small rule-based planner is answering.";
  greet(me, ctx);
  refreshCart(); refreshShield(); resumeOrder();
}
function renderProfile(me) {
  $("whoLine").textContent = me.name || "Guest";
  const box = $("profileBox"); box.innerHTML = "";
  const rows = [["Diet", me.diet], ["Allergies", me.allergens.length ? me.allergens.map((a) => ALLERGEN_LABEL[a] || a).join(", ") : "none"], ["City", me.city], ["Budget", me.budget ? rupee(me.budget) : "not set"], ["Deliver to", me.address_text]];
  rows.forEach(([k, v]) => { const d = el("div", "kv"); d.append(el("span", "muted", k), el("span", "", v)); box.append(d); });
}
function greet(me, ctx) {
  const hello = (me.name ? `Hi ${me.name}! ` : "Hi! ") + `Hungry for ${ctx.meal_time}? Tell me what you feel like, in English, Hindi or Hinglish.`;
  addGenie(hello + (me.allergens.length ? `\nI already know you avoid ${me.allergens.map((a) => ALLERGEN_LABEL[a] || a).join(", ").toLowerCase()}, so I will never put that in your cart.` : ""));
  const chips = $("chips"); chips.innerHTML = "";
  const ideas = ["Something spicy under 300", "A light lunch", "Surprise me", "Kuch meetha chahiye"];
  (ctx.suggestions || []).slice(0, 2).reverse().forEach((x) => ideas.unshift(`${x.dish} from ${x.restaurant}`));
  if (ctx.usual) ideas.unshift(`My usual: ${ctx.usual.dish} from ${ctx.usual.restaurant}`);
  ideas.forEach((t) => { const b = el("button", "", t); b.type = "button"; b.onclick = () => send(t); chips.append(b); });
}
function addMsg(cls, text) { const m = el("div", "msg " + cls, text); $("log").append(m); scroll(); return m; }
const addGenie = (t) => addMsg("genie", t);
// Minimal, safe formatting: **bold** becomes <strong>; everything else stays plain text (nodes, never innerHTML).
function renderRich(node, raw) {
  node._raw = raw; node.textContent = "";
  raw.split(/(\*\*[^*\n]+\*\*)/g).forEach((part) => {
    if (/^\*\*[^*\n]+\*\*$/.test(part)) node.append(el("strong", "", part.slice(2, -2)));
    else if (part) node.append(document.createTextNode(part));
  });
}
function scroll() { const l = $("log"); l.scrollTop = l.scrollHeight; }

// ------------------------------------------------------------------ chat streaming
async function send(text, action) {
  if (busy || (!text && !action)) return;
  busy = true; $("send").disabled = true; $("chips").innerHTML = "";
  if (text && !action) addMsg("user", text); else if (action) addMsg("user", "Yes, place it.");
  currentGenie = null; let trace = null;
  try {
    const r = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer " + token }, body: JSON.stringify({ message: text || "", conversation_id: convId, action }) });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail?.message || "The chat service is not reachable.");
    const reader = r.body.getReader(), dec = new TextDecoder(); let buf = "";
    for (;;) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true });
      let i; while ((i = buf.indexOf("\n\n")) >= 0) { const frame = buf.slice(0, i); buf = buf.slice(i + 2); if (frame.startsWith("data:")) trace = handle(JSON.parse(frame.slice(5)), trace); }
    }
  } catch (e) { addMsg("err", e.message); }
  busy = false; $("send").disabled = false; $("msg").focus();
}
function handle(ev, trace) {
  switch (ev.type) {
    case "start": convId = ev.conversation_id; break;
    case "token": if (!currentGenie) currentGenie = addGenie(""); renderRich(currentGenie, (currentGenie._raw || "") + ev.text); scroll(); break;
    case "tool_call": {
      if (!trace) { trace = el("div", "trace"); $("log").append(trace); }
      currentGenie = null;
      const d = el("details"); d.id = "t_" + ev.id; const s = el("summary", "run", ev.label); d.append(s);
      const pre = el("pre", "", JSON.stringify(ev.args, null, 1)); d.append(pre); trace.append(d); scroll(); break;
    }
    case "tool_result": {
      const d = $("t_" + ev.id); if (!d) break;
      const s = d.querySelector("summary"); s.className = ev.ok ? "ok" : "no"; s.textContent += " → " + ev.summary;
      d.append(el("pre", "", ev.ok ? JSON.stringify(ev.data, null, 1).slice(0, 1800) : ev.error)); break;
    }
    case "cart": renderCart(ev.data); break;
    case "preview": showPreview(ev.data); renderCart(null, true); break;
    case "second_confirmation": addMsg("note", "This is a big order, so I need one more yes from you."); break;
    case "order": renderOrder(ev.data); trackOrder(ev.data.order_id); refreshCart(); if (lastPreviewCard) lastPreviewCard.classList.add("done"); break;
    case "correction": addMsg("note", ev.message); break;
    case "notice": addMsg("note", ev.message); { const b = $("brainBadge"); b.textContent = "offline helper (LLM busy)"; b.className = "badge warn"; } break;
    case "error": addMsg("err", ev.message); break;
    case "done": refreshShield(); break;
  }
  return ev.type === "token" ? null : trace;
}

// ------------------------------------------------------------------ cart, preview, orders
async function refreshCart() { try { renderCart(await api("/api/cart")); } catch {} }
function renderCart(c, keep) {
  if (keep) return refreshCart();
  const box = $("cartBox"); box.innerHTML = "";
  if (!c || !c.lines.length) { box.className = "muted"; box.textContent = "Empty for now."; return; }
  box.className = "";
  const h = el("div", "kv"); h.append(el("b", "", c.restaurant_name), el("span", "muted", c.eta_minutes + " min")); box.append(h);
  c.lines.forEach((l) => { const d = el("div", "kv"); d.append(el("span", "", `${l.quantity} × ${l.name}` + (l.for_people && l.for_people.length ? ` (${l.for_people.join(", ")})` : "")), el("span", "", rupee(l.line_total))); box.append(d); });
  const t = el("div", "kv"); t.append(el("b", "", "Total"), el("b", "", rupee(c.total))); box.append(t);
  c.warnings.filter((w) => w !== "Your cart is empty.").forEach((w) => box.append(el("div", "muted", "⚠ " + w)));
  offerGroup(c);
}

// ------------------------------------------------------------------ group orders (friends join by link, no account)
let groupCode = null, groupTimer = null;
function offerGroup(c) {
  if (groupCode) return;
  const box = $("groupBox"); box.innerHTML = "";
  const b = el("button", "ghost", "Invite friends to this order");
  b.onclick = async () => {
    try {
      const g = await api("/api/groups", { method: "POST", body: JSON.stringify({ restaurant_id: c.restaurant_id }) });
      groupCode = g.code;
      for (const l of c.lines) await api(`/api/groups/${g.code}/picks`, { method: "POST", body: JSON.stringify({ as_host: true, dish_id: l.dish_id, quantity: l.quantity }) }).catch(() => {});
      pollGroup(); groupTimer = setInterval(pollGroup, 4000);
    } catch (e) { addMsg("err", e.message); }
  };
  box.className = ""; box.append(el("div", "muted", `Share a link for ${c.restaurant_name}. Friends pick their own dishes; unsafe ones for them are blocked.`), b);
}
async function pollGroup() {
  if (!groupCode) return;
  let g; try { g = await api(`/api/groups/${groupCode}`); } catch { return; }
  const box = $("groupBox"); box.innerHTML = ""; box.className = "";
  const url = location.origin + "/g/" + groupCode;
  const inp = el("input"); inp.value = url; inp.readOnly = true; inp.onclick = () => inp.select();
  box.append(el("div", "muted", "Send this link to your friends:"), inp);
  const names = Object.keys(g.people);
  if (!names.length) box.append(el("div", "muted", "Waiting for picks…"));
  names.forEach((n) => { const d = el("div", "kv"); d.append(el("b", "", n === "@host" ? "You" : n), el("span", "muted", g.people[n].map((x) => `${x.qty}× ${x.name}`).join(", "))); box.append(d); });
  box.append(el("div", "kv", "")); const t = el("div", "kv"); t.append(el("b", "", "Group total"), el("b", "", rupee(g.total))); box.append(t);
  if (g.status === "OPEN" && names.length) {
    const b = el("button", "primary", "Build one cart from everyone's picks");
    b.onclick = async () => { try { const cart = await api(`/api/groups/${groupCode}/merge`, { method: "POST" }); clearInterval(groupTimer); groupCode = null; renderCart(cart); $("groupBox").textContent = "Cart built. Ask Genie to preview the order when you are ready."; addMsg("note", "I built one cart from everybody's picks. Say 'preview my order' and I will show it before anything is placed."); } catch (e) { addMsg("err", e.message); } };
    box.append(b);
  }
}
function showPreview(p) {
  const card = el("div", "preview" + (p.requires_second_confirmation ? " big" : ""));
  card.append(el("h4", "", "Please check your order"), el("div", "muted", `${p.restaurant_name} · about ${p.eta_minutes} min · to ${p.deliver_to}`));
  p.lines.forEach((l) => { const d = el("div", "line"); d.append(el("span", "", `${l.quantity} × ${l.name}`), el("span", "", rupee(l.line_total))); card.append(d); });
  const t = el("div", "line tot"); t.append(el("span", "", "Total (delivery free)"), el("span", "", rupee(p.total))); card.append(t);
  if (p.requires_second_confirmation) card.append(el("div", "warn", `This is a high-value order (${p.second_confirmation_reasons.map((r) => r === "TOTAL_ABOVE_2000" ? "above ₹2,000" : "above your budget").join(", ")}). I will ask you twice before placing it.`));
  const bar = el("div", "bar"), yes = el("button", "primary", "Yes, place it"), no = el("button", "ghost", "Change something");
  yes.onclick = () => send("", "confirm"); no.onclick = () => { $("msg").placeholder = "What should I change?"; $("msg").focus(); };
  bar.append(yes, no); card.append(bar); $("log").append(card); lastPreviewCard = card; scroll();
}
const STAGE_TEXT = { PLACED: "Order placed", ACCEPTED: "Restaurant accepted", PREPARING: "Being prepared", OUT_FOR_DELIVERY: "Out for delivery", DELIVERED: "Delivered" };
function renderOrder(o) {
  const box = $("orderBox"); box.innerHTML = ""; box.className = "";
  const h = el("div", "kv"); h.append(el("b", "", o.restaurant_name), el("span", "muted", o.order_id)); box.append(h);
  box.append(el("div", "", o.message));
  if (o.status !== "CANCELLED") {
    if (o.status !== "DELIVERED") box.append(el("div", "muted", `About ${o.minutes_remaining} min to go`));
    const ul = el("ul", "tl");
    o.timeline.forEach((s) => { const li = el("li", s.reached ? "reached" : "", STAGE_TEXT[s.status]); if (s.status === o.status) li.classList.add("now"); ul.append(li); });
    box.append(ul);
  }
  if (o.can_cancel) { const b = el("button", "ghost", "Cancel this order"); b.onclick = async () => { try { renderOrder(await api(`/api/orders/${o.order_id}/cancel`, { method: "POST" })); } catch (e) { addMsg("err", e.message); } }; box.append(b); }
}
let tracking = null;
async function trackOrder(id) {                                   // G3: live status over Server-Sent Events
  tracking = id;
  try {
    const r = await fetch(`/api/orders/${id}/stream`, { headers: { Authorization: "Bearer " + token } });
    const reader = r.body.getReader(), dec = new TextDecoder(); let buf = "", last = null;
    for (;;) {
      const { value, done } = await reader.read(); if (done || tracking !== id) break;
      buf += dec.decode(value, { stream: true }); let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, i); buf = buf.slice(i + 2);
        const line = frame.split("\n").find((l) => l.startsWith("data:")); if (!line) continue;
        const o = JSON.parse(line.slice(5)); renderOrder(o);
        if (last && last !== o.status) addMsg("genie", o.status === "DELIVERED" ? "🎉 Your order has arrived. Enjoy your meal!" : "📍 " + o.message);   // pushed into the chat
        last = o.status;
      }
    }
  } catch {}
}
async function resumeOrder() {
  try { const os = await api("/api/orders"); if (os.length) { renderOrder(os[0]); if (!["DELIVERED", "CANCELLED"].includes(os[0].status)) trackOrder(os[0].order_id); } } catch {}
}
async function refreshShield() {
  try {
    const evs = await api("/api/security-events"), box = $("shieldBox");
    if (!evs.length) return; box.className = ""; box.innerHTML = "";
    evs.slice(0, 6).forEach((e) => {
      const d = e.detail;
      const text = e.kind === "INJECTION_STRIPPED" ? `Removed hidden instructions from ${d.restaurant}'s description.`
        : e.kind === "BLOCKED_ADD" ? `Blocked ${d.dish}: ${d.reasons[0]}.` : e.kind === "HIGH_VALUE_GATE" ? `High-value order (${rupee(d.total)}): second confirmation required.`
        : e.kind === "CONFIRMATION_REJECTED" ? "Rejected an order attempt without a valid confirmation." : e.kind;
      box.append(el("div", "ev", "🛡 " + text));
    });
  } catch {}
}

// ------------------------------------------------------------------ voice (bonus): Web Speech API, English or Hindi
function setupMic() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition, mic = $("mic");
  if (!SR) { mic.hidden = true; return; }
  const hi = el("button", "ghost", "हिं"); hi.type = "button"; hi.title = "Speak in Hindi"; mic.after(hi);
  const listen = (lang) => { const r = new SR(); r.lang = lang; r.interimResults = false; r.onresult = (e) => { $("msg").value = e.results[0][0].transcript; $("composer").requestSubmit(); }; r.onerror = () => addMsg("note", "I could not hear that. Try again?"); r.start(); };
  mic.onclick = () => listen("en-IN"); hi.onclick = () => listen("hi-IN");
}

// ------------------------------------------------------------------ boot
$("composer").onsubmit = (e) => { e.preventDefault(); const t = $("msg").value.trim(); $("msg").value = ""; $("msg").placeholder = "e.g. a light jain lunch under 300, or 'kuch spicy chahiye'"; if (t) send(t); };
$("logout").onclick = () => { token = null; store.del("tg_token"); tracking = null; $("app").hidden = true; $("welcome").hidden = false; };
setupMic();
initWelcome().then(() => { if (token) startApp(); });
