"use strict";

const envName = new URLSearchParams(location.search).get("env") === "backup" ? "backup" : "main";
const config = window.APP_CONFIG[envName];
const SESSION_KEY = `orders-session-${envName}`;
const $ = (id) => document.getElementById(id);

let session = JSON.parse(sessionStorage.getItem(SESSION_KEY) || "null");
let pendingSignup = null; // email and password, kept in memory until the email is confirmed
let editingId = null;
let deletingId = null;

/* ---------- messages ---------- */

const COGNITO_ERRORS = {
  NotAuthorizedException: "הדוא״ל או הסיסמה שגויים.",
  UserNotFoundException: "הדוא״ל או הסיסמה שגויים.",
  UsernameExistsException: "כבר קיים משתמש עם הדוא״ל הזה.",
  InvalidPasswordException: "הסיסמה לא עומדת בדרישות.",
  CodeMismatchException: "קוד האימות שגוי.",
  ExpiredCodeException: "קוד האימות פג. אפשר לשלוח קוד חדש.",
  LimitExceededException: "יותר מדי ניסיונות. נסו שוב בעוד כמה דקות.",
};
const API_ERRORS = {
  400: "הפרטים שנשלחו לא תקינים. בקובץ, בדקו גם את שמות העמודות.",
  401: "ההתחברות פגה. התחברו שוב.",
  403: "אין לך גישה להזמנה הזו.",
  404: "ההזמנה לא נמצאה.",
};

function showMessage(text, bad = false) {
  $("message").textContent = text;
  $("message").classList.toggle("bad", bad);
  $("message").hidden = !text;
}

async function busy(button, task, errorBox) {
  if (errorBox) errorBox.textContent = "";
  else showMessage("");
  button.disabled = true;
  try {
    await task();
  } catch (err) {
    const text = err instanceof TypeError ? "אין חיבור לשרת. נסו שוב." : err.message;
    if (errorBox && errorBox.closest("dialog").open) errorBox.textContent = text;
    else showMessage(text, true);
  } finally {
    button.disabled = false;
  }
}

/* ---------- Cognito ---------- */

async function cognito(action, body) {
  const res = await fetch(`https://cognito-idp.${config.region}.amazonaws.com/`, {
    method: "POST",
    headers: {
      "Content-Type": "application/x-amz-json-1.1",
      "X-Amz-Target": `AWSCognitoIdentityProviderService.${action}`,
    },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const code = (data.__type || "").split("#").pop();
    const err = new Error(COGNITO_ERRORS[code] || data.message || "הפעולה נכשלה.");
    err.code = code;
    throw err;
  }
  return data;
}

function claimsOf(token) {
  const part = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
  return JSON.parse(atob(part));
}

function saveSession(result, refreshToken) {
  const claims = claimsOf(result.IdToken);
  session = {
    idToken: result.IdToken,
    refreshToken: result.RefreshToken || refreshToken,
    email: claims.email,
    expires: claims.exp * 1000,
  };
  sessionStorage.setItem(SESSION_KEY, JSON.stringify(session));
}

async function login(email, password) {
  const data = await cognito("InitiateAuth", {
    ClientId: config.clientId,
    AuthFlow: "USER_PASSWORD_AUTH",
    AuthParameters: { USERNAME: email, PASSWORD: password },
  });
  saveSession(data.AuthenticationResult);
  pendingSignup = null;
  render();
}

function endSession() {
  session = null;
  sessionStorage.removeItem(SESSION_KEY);
  document.querySelectorAll("dialog[open]").forEach((d) => d.close());
  render();
}

async function idToken() {
  if (session.expires - Date.now() > 60000) return session.idToken;
  try {
    const data = await cognito("InitiateAuth", {
      ClientId: config.clientId,
      AuthFlow: "REFRESH_TOKEN_AUTH",
      AuthParameters: { REFRESH_TOKEN: session.refreshToken },
    });
    saveSession(data.AuthenticationResult, session.refreshToken);
    return session.idToken;
  } catch (err) {
    if (err.code !== "NotAuthorizedException") throw err;
    endSession();
    throw new Error(API_ERRORS[401]);
  }
}

/* ---------- API ---------- */

async function api(method, path, body) {
  const res = await fetch(config.apiUrl + path, {
    method,
    headers: { Authorization: await idToken(), "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) endSession();
  if (!res.ok) throw new Error(API_ERRORS[res.status] || "השרת לא הצליח לבצע את הפעולה. נסו שוב.");
  return data;
}

const orderPath = (id) => `/orders/${encodeURIComponent(id)}`;

/* ---------- screens ---------- */

function showAuthForm(id) {
  ["login-form", "signup-form", "confirm-form"].forEach((f) => { $(f).hidden = f !== id; });
}

function render() {
  $("auth").hidden = Boolean(session);
  $("app").hidden = !session;
  $("user-bar").hidden = !session;
  $("report-link").hidden = true;
  $("import-status").textContent = "";
  $("orders").tBodies[0].replaceChildren();
  if (!session) return showAuthForm("login-form");
  $("user-email").textContent = session.email;
  busy($("sort"), loadOrders);
  busy($("notify-refresh"), loadNotifications);
}

const formatDate = (iso) => new Date(iso).toLocaleString("he-IL", { dateStyle: "short", timeStyle: "short" });
const formatPrice = (n) => Number(n).toLocaleString("he-IL", { maximumFractionDigits: 2 });

function cell(text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  return td;
}

function actionButton(label, className, onClick) {
  const button = document.createElement("button");
  button.textContent = label;
  button.className = className;
  button.addEventListener("click", () => onClick(button));
  return button;
}

async function loadOrders() {
  const { orders } = await api("GET", `/orders?sort=${$("sort").value}`);
  const rows = orders.map((order) => {
    const tr = document.createElement("tr");
    const actions = cell("", "actions");
    actions.append(
      actionButton("פרטים", "quiet", (b) => busy(b, () => openView(order.order_id))),
      actionButton("עריכה", "quiet", () => openOrderForm(order)),
      actionButton("מחיקה", "danger", () => openDelete(order)),
    );
    tr.append(cell(order.customer_name, "text"), cell(order.product_description, "text"),
      cell(formatPrice(order.price)), cell(formatDate(order.creation_date)), actions);
    return tr;
  });
  $("orders").tBodies[0].replaceChildren(...rows);
  $("orders").hidden = rows.length === 0;
  $("empty").hidden = rows.length > 0;
  return orders.map((order) => order.order_id);
}

function openOrderForm(order) {
  const form = $("order-form");
  editingId = order ? order.order_id : null;
  $("order-title").textContent = order ? "עריכת הזמנה" : "הזמנה חדשה";
  form.reset();
  form.querySelector(".error").textContent = "";
  if (order) {
    for (const name of ["customer_name", "product_description", "price"]) form.elements[name].value = order[name];
  }
  $("order-dialog").showModal();
}

async function openView(id) {
  const { order } = await api("GET", orderPath(id));
  const fields = [
    ["מזהה הזמנה", order.order_id], ["לקוח", order.customer_name], ["מוצר", order.product_description],
    ["מחיר", formatPrice(order.price)], ["נוצרה", formatDate(order.creation_date)],
    ["עודכנה", formatDate(order.last_modified_date)], ["דוא״ל העסק", order.business_email],
  ];
  $("view-fields").replaceChildren(...fields.flatMap(([label, value]) => {
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = label;
    dd.textContent = value;
    dd.dir = "auto";
    return [dt, dd];
  }));
  $("view-dialog").showModal();
}

function openDelete(order) {
  deletingId = order.order_id;
  $("delete-text").textContent = `${order.customer_name}: ${order.product_description}`;
  $("delete-dialog").querySelector(".error").textContent = "";
  $("delete-dialog").showModal();
}

function showNotificationStatus(status) {
  $("notify-status").textContent = {
    SUBSCRIBED: "ההתראות פעילות. כשתימחק הזמנה יישלח מייל.",
    PENDING_CONFIRMATION: "נשלח מייל אישור. לחצו בו על Confirm subscription ואז על ״רענון המצב״.",
    NOT_SUBSCRIBED: "ההתראות כבויות.",
  }[status];
  $("subscribe").hidden = status === "SUBSCRIBED";
  $("subscribe").textContent = status === "PENDING_CONFIRMATION" ? "שליחת מייל האישור שוב" : "הרשמה להתראות";
  $("unsubscribe").hidden = status !== "SUBSCRIBED";
}

async function loadNotifications() {
  showNotificationStatus((await api("GET", "/notifications/status")).status);
}

/* ---------- events ---------- */

function onSubmit(formId, handler, errorBox) {
  $(formId).addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.target;
    busy(event.submitter || form.querySelector("button"),
      () => handler(Object.fromEntries(new FormData(form)), form), errorBox);
  });
}

function onClick(id, handler, errorBox) {
  $(id).addEventListener("click", (event) => busy(event.currentTarget, handler, errorBox));
}

function askForCode(email, password) {
  pendingSignup = { email, password };
  $("confirm-email").textContent = email;
  showAuthForm("confirm-form");
}

onSubmit("login-form", async ({ email, password }, form) => {
  try {
    await login(email.trim(), password);
    form.reset();
  } catch (err) {
    if (err.code !== "UserNotConfirmedException") throw err;
    askForCode(email.trim(), password);
  }
});

onSubmit("signup-form", async ({ email, password }, form) => {
  await cognito("SignUp", {
    ClientId: config.clientId,
    Username: email.trim(),
    Password: password,
    UserAttributes: [{ Name: "email", Value: email.trim() }],
  });
  askForCode(email.trim(), password);
  form.reset();
});

onSubmit("confirm-form", async ({ code }, form) => {
  await cognito("ConfirmSignUp", {
    ClientId: config.clientId, Username: pendingSignup.email, ConfirmationCode: code.trim(),
  });
  form.reset();
  await login(pendingSignup.email, pendingSignup.password);
});

onClick("resend", async () => {
  await cognito("ResendConfirmationCode", { ClientId: config.clientId, Username: pendingSignup.email });
  showMessage("נשלח קוד חדש.");
});

onClick("logout", async () => {
  const token = session.refreshToken;
  endSession();
  // Also cancels the refresh token on the server; the local sign-out does not depend on it
  await cognito("RevokeToken", { ClientId: config.clientId, Token: token }).catch(() => {});
});

$("new-order").addEventListener("click", () => openOrderForm(null));
$("sort").addEventListener("change", () => busy($("sort"), loadOrders));

onSubmit("find-form", ({ order_id: id }) => openView(id.trim()));

onSubmit("order-form", async (fields) => {
  const body = { ...fields, price: Number(fields.price) };
  if (editingId) await api("PUT", orderPath(editingId), body);
  else await api("POST", "/orders", body);
  $("order-dialog").close();
  await loadOrders();
  showMessage(editingId ? "ההזמנה עודכנה." : "ההזמנה נוצרה.");
}, $("order-form").querySelector(".error"));

onClick("delete-confirm", async () => {
  await api("DELETE", orderPath(deletingId));
  $("delete-dialog").close();
  await loadOrders();
  showMessage("ההזמנה נמחקה.");
}, $("delete-dialog").querySelector(".error"));

async function readCsv(file) {
  const bytes = await file.arrayBuffer();
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return new TextDecoder("windows-1255").decode(bytes); // Hebrew CSV saved by older Excel
  }
}

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

onSubmit("import-form", async ({ file }, form) => {
  const status = $("import-status");
  status.textContent = "שולח...";
  let result;
  try {
    result = await api("POST", "/orders/import", { csv: await readCsv(file) });
  } catch (err) {
    status.textContent = "";
    throw err;
  }
  form.reset();
  const { order_ids: ids, rejected_lines: rejected, not_queued: notQueued } = result;
  let note = rejected.length ? ` שורות שלא נקלטו בגלל פרטים חסרים או מחיר לא תקין: ${rejected.join(", ")}.` : "";
  if (notQueued) note += ` ${notQueued} הזמנות לא נשלחו. נסו אותן שוב.`;
  // The queue is processed in the background, so follow the list until every order is in it
  let saved = 0;
  for (let i = 0; i < 40 && saved < ids.length && session; i += 1) {
    if (i) await pause(1500);
    const listed = new Set(await loadOrders());
    saved = ids.filter((id) => listed.has(id)).length;
    status.textContent = `נקלטו ${saved} מתוך ${ids.length} הזמנות.${note}`;
  }
  if (!ids.length) status.textContent = `לא נקלטו הזמנות.${note}`;
  else if (saved < ids.length) status.textContent += " השאר עדיין בתור. אפשר לרענן את הדף בעוד כמה דקות.";
});

$("import-sample").href = URL.createObjectURL(new Blob(
  ["\ufeffשם הלקוח,תיאור המוצר,מחיר\r\nדנה לוי,עוגת שוקולד,120\r\nיוסי כהן,\"מגש פירות, גדול\",85.5\r\n"],
  { type: "text/csv" },
));

onClick("subscribe", async () => showNotificationStatus((await api("POST", "/notifications/subscribe")).status));
onClick("unsubscribe", async () => showNotificationStatus((await api("POST", "/notifications/unsubscribe")).status));
onClick("notify-refresh", loadNotifications);

onClick("report", async () => {
  $("report-link").hidden = true;
  const data = await api("POST", "/reports/deleted-orders");
  $("report-link").href = data.download_url;
  $("report-link").hidden = false;
  showMessage(`${data.message} הקישור להורדה תקף ל-15 דקות.`);
});

document.querySelectorAll("[data-show]").forEach((b) => b.addEventListener("click", () => {
  showMessage("");
  showAuthForm(b.dataset.show);
}));
document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));

if (config) render();
else showMessage("חשבון הגיבוי עוד לא הוגדר.", true);
