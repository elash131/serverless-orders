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
  NotAuthorizedException: "Wrong email or password.",
  UserNotFoundException: "Wrong email or password.",
  UsernameExistsException: "A user with this email already exists.",
  InvalidPasswordException: "The password does not meet the requirements.",
  CodeMismatchException: "Wrong verification code.",
  ExpiredCodeException: "The code has expired. Send a new one.",
  LimitExceededException: "Too many attempts. Try again in a few minutes.",
};
const API_ERRORS = {
  400: "The details are not valid. For a file, check the column names too.",
  401: "Your session has expired. Log in again.",
  403: "You do not have access to this order.",
  404: "Order not found.",
};

let messageTimer;

function showMessage(text, bad = false) {
  clearTimeout(messageTimer);
  $("message").textContent = text;
  $("message").classList.toggle("bad", bad);
  $("message").hidden = !text;
  // Errors stay until the next action
  if (text && !bad) messageTimer = setTimeout(() => { $("message").hidden = true; }, 8000);
}

async function busy(button, task, errorBox) {
  if (errorBox) errorBox.textContent = "";
  else showMessage("");
  button.disabled = true;
  try {
    await task();
  } catch (err) {
    const text = err instanceof TypeError ? "Cannot reach the server. Try again." : err.message;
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
    const err = new Error(COGNITO_ERRORS[code] || data.message || "The action failed.");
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

function endSession(nextScreen = "login-form") {
  session = null;
  sessionStorage.removeItem(SESSION_KEY);
  document.querySelectorAll("dialog[open]").forEach((d) => d.close());
  render(nextScreen);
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
  if (!res.ok) throw new Error(API_ERRORS[res.status] || "The server could not complete the action. Try again.");
  return data;
}

const orderPath = (id) => `/orders/${encodeURIComponent(id)}`;

/* ---------- screens ---------- */

function showAuthForm(id) {
  ["intro", "login-form", "signup-form", "confirm-form"].forEach((f) => { $(f).hidden = f !== id; });
  $("landing").hidden = id !== "intro";
  window.scrollTo(0, 0);
  if (id !== "intro") $(id).querySelector("input").focus();
}

// Without a login the page shows the landing page, or the form named in signedOutScreen
function render(signedOutScreen = "intro") {
  $("auth").hidden = Boolean(session);
  $("app").hidden = !session;
  $("user-bar").hidden = !session;
  $("guest-nav").hidden = Boolean(session);
  $("report-link").hidden = true;
  $("import-status").textContent = "";
  $("count").textContent = "";
  $("orders").tBodies[0].replaceChildren();
  if (!session) return showAuthForm(signedOutScreen);
  $("user-email").textContent = session.email;
  busy($("sort"), loadOrders);
  busy($("notify-refresh"), loadNotifications);
}

const formatDate = (iso) => new Date(iso).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" });
// Orders from before the currency was added are in shekels
const formatPrice = ({ price, currency = "ILS" }) => Number(price).toLocaleString("en-US", { style: "currency", currency });

function cell(text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  td.dir = "auto";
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
  const { orders, currencies } = await api("GET", `/orders?sort=${$("sort").value}`);
  // The choice appears only when the server saves it
  $("currency-field").hidden = $("currency-help").hidden = !currencies;
  $("order-form").elements.currency.disabled = !currencies;
  const rows = orders.map((order) => {
    const tr = document.createElement("tr");
    const actions = cell("", "actions");
    actions.append(
      actionButton("Details", "link", (b) => busy(b, () => openView(order.order_id))),
      actionButton("Edit", "link", () => openOrderForm(order)),
      actionButton("Delete", "link danger", () => openDelete(order)),
    );
    tr.append(cell(order.customer_name, "text"), cell(order.product_description, "text"),
      cell(formatPrice(order), "number"), cell(formatDate(order.creation_date), "date"), actions);
    return tr;
  });
  $("orders").tBodies[0].replaceChildren(...rows);
  $("count").textContent = rows.length === 1 ? "1 order" : `${rows.length} orders`;
  $("orders").hidden = rows.length === 0;
  $("empty").hidden = rows.length > 0;
  return orders.map((order) => order.order_id);
}

function openOrderForm(order) {
  const form = $("order-form");
  editingId = order ? order.order_id : null;
  $("order-title").textContent = order ? "Edit order" : "New order";
  form.reset();
  form.querySelector(".error").textContent = "";
  clearFieldErrors(form);
  if (order) {
    for (const name of ["customer_name", "product_description", "price"]) form.elements[name].value = order[name];
    form.elements.currency.value = order.currency || "ILS";
  }
  $("order-dialog").showModal();
}

async function openView(id) {
  const { order } = await api("GET", orderPath(id));
  const fields = [
    ["Order ID", order.order_id], ["Customer", order.customer_name], ["Product", order.product_description],
    ["Price", formatPrice(order)], ["Created", formatDate(order.creation_date)],
    ["Last modified", formatDate(order.last_modified_date)], ["Business email", order.business_email],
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
    SUBSCRIBED: "Notifications are on. You get an email when an order is deleted.",
    PENDING_CONFIRMATION: "We sent a confirmation email. Select “Confirm subscription” in it, then “Refresh status” here.",
    NOT_SUBSCRIBED: "Notifications are off.",
  }[status];
  $("notify-status").classList.toggle("on", status === "SUBSCRIBED");
  $("subscribe").hidden = status === "SUBSCRIBED";
  $("subscribe").textContent = status === "PENDING_CONFIRMATION" ? "Resend confirmation email" : "Subscribe";
  $("unsubscribe").hidden = status !== "SUBSCRIBED";
}

async function loadNotifications() {
  showNotificationStatus((await api("GET", "/notifications/status")).status);
}

/* ---------- events ---------- */

function clearFieldErrors(form) {
  form.querySelectorAll(".field-error").forEach((e) => e.remove());
}

// The browser shows its own messages in the browser's language, so the page shows them itself
function checkFields(form) {
  clearFieldErrors(form);
  const wrong = [...form.elements].filter((field) => !field.validity.valid);
  for (const field of wrong) {
    const { valueMissing, typeMismatch, tooShort } = field.validity;
    const note = document.createElement("span");
    note.className = "field-error";
    if (valueMissing) note.textContent = field.type === "file" ? "Choose a file first." : "Fill in this field.";
    else if (typeMismatch) note.textContent = "Enter a valid email address.";
    else if (tooShort) note.textContent = `Use at least ${field.minLength} characters.`;
    else note.textContent = "Enter a price of 0 or more, with up to 2 decimal places.";
    field.parentElement.append(note);
  }
  if (wrong.length) wrong[0].focus();
  return wrong.length === 0;
}

function onSubmit(formId, handler, errorBox) {
  $(formId).noValidate = true;
  $(formId).addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.target;
    if (!checkFields(form)) return;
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
  showMessage("A new code was sent.");
});

onClick("logout", async () => {
  const token = session.refreshToken;
  endSession("intro");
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
  showMessage(editingId ? "Order updated." : "Order created.");
}, $("order-form").querySelector(".error"));

onClick("delete-confirm", async () => {
  await api("DELETE", orderPath(deletingId));
  $("delete-dialog").close();
  await loadOrders();
  showMessage("Order deleted.");
}, $("delete-dialog").querySelector(".error"));

async function readCsv(file) {
  const bytes = await file.arrayBuffer();
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return new TextDecoder("windows-1255").decode(bytes); // Hebrew CSV saved by older Excel
  }
}

function showFileName() {
  const [file] = $("import-file").files;
  $("file-name").textContent = file ? file.name : "No file chosen";
}

$("import-file").addEventListener("change", showFileName);

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

onSubmit("import-form", async ({ file }, form) => {
  const status = $("import-status");
  status.textContent = "Sending...";
  let result;
  try {
    result = await api("POST", "/orders/import", { csv: await readCsv(file) });
  } catch (err) {
    status.textContent = "";
    throw err;
  }
  form.reset();
  showFileName();
  const { order_ids: ids, rejected_lines: rejected, not_queued: notQueued } = result;
  let note = rejected.length ? ` Lines skipped because of missing details or a wrong price or currency: ${rejected.join(", ")}.` : "";
  if (notQueued) note += ` ${notQueued} orders were not sent. Try them again.`;
  // The queue is processed in the background, so follow the list until every order is in it
  let saved = 0;
  for (let i = 0; i < 40 && saved < ids.length && session; i += 1) {
    if (i) await pause(1500);
    const listed = new Set(await loadOrders());
    saved = ids.filter((id) => listed.has(id)).length;
    status.textContent = `Imported ${saved} of ${ids.length} orders.${note}`;
  }
  if (!ids.length) status.textContent = `No orders were imported.${note}`;
  else if (saved < ids.length) status.textContent += " The rest are still in the queue. Reload the page in a few minutes.";
});

$("import-sample").href = URL.createObjectURL(new Blob(
  ["\ufeffcustomer_name,product_description,price,currency\r\nDana Levi,Chocolate cake,120,ILS\r\nYossi Cohen,\"Fruit platter, large\",85.5,ILS\r\n"],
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
  showMessage(`${data.message} The download link is valid for 15 minutes.`);
});

document.querySelectorAll("[data-show]").forEach((b) => b.addEventListener("click", () => {
  showMessage("");
  clearFieldErrors($(b.dataset.show));
  showAuthForm(b.dataset.show);
}));
document.querySelectorAll("#guest-nav a").forEach((a) => a.addEventListener("click", () => showAuthForm("intro")));
document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));

if (config) render();
else showMessage("The backup account is not set up yet.", true);
