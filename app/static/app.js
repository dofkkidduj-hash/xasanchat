"use strict";

const ui = Object.fromEntries([...document.querySelectorAll("[id]")].map(node => [node.id, node]));
const MAX_BYTES = 50 * 1024 * 1024;
const PAGE_SIZE = 50;
const CHAT_POLL_INTERVAL = 2500;
const LOGIN_FAILURE = "Kirish amalga oshmadi. Yana urinib ko‘ring.";
const CONNECTION_FAILURE = "Aloqa uzildi. Qayta ulanishga urinib ko‘ring.";
const MEDIA_FAILURE = "Faylni ochib bo‘lmadi.";
const SIZE_FAILURE = "Fayl hajmi 50 MB dan oshmasligi kerak.";
const USERNAME_PATTERN = /^[a-z0-9_]{3,24}$/;
const timeFormat = new Intl.DateTimeFormat("uz-Latn", {hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
const dateTimeFormat = new Intl.DateTimeFormat("uz-Latn", {dateStyle: "short", timeStyle: "short"});
const records = new Map();
let session = null;
let room = null;
let chats = [];
let adminScope = null;
let adminSection = "media";
let recover = null;
let recovering = false;
let loginAttempt = null;

class RequestFailure extends Error {
  constructor(message, status = 0) {
    super(message);
    this.status = status;
  }
}

function node(tag, className, text) {
  const child = document.createElement(tag);
  if (className) child.className = className;
  if (text !== undefined) child.textContent = text;
  return child;
}

function button(label, className = "plain-button", action) {
  const control = node("button", className, label);
  control.type = "button";
  control.addEventListener("click", action);
  return control;
}

function createScope() {
  return {controller: new AbortController(), urls: new Set(), sources: new Set()};
}

function disposeScope(scope) {
  if (!scope) return;
  scope.controller.abort();
  for (const source of scope.sources) {
    if (source instanceof HTMLMediaElement) source.pause();
    source.removeAttribute("src");
    if (source instanceof HTMLMediaElement) source.load();
  }
  for (const url of scope.urls) URL.revokeObjectURL(url);
  scope.urls.clear();
  scope.sources.clear();
}

function purgeStorage() {
  try { localStorage.clear(); } catch { /* Storage may be disabled in a private window. */ }
  try { sessionStorage.clear(); } catch { /* Storage may be disabled in a private window. */ }
}

async function request(path, {owner = session, scope = owner?.visibility, method = "GET", body, binary = false} = {}) {
  const headers = new Headers();
  if (owner) headers.set("Authorization", `Bearer ${owner.token}`);
  if (body && !(body instanceof FormData)) {
    headers.set("Content-Type", "application/json");
    body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, {method, body, headers, signal: scope?.controller.signal, cache: "no-store", credentials: "same-origin", redirect: "error"});
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new RequestFailure(CONNECTION_FAILURE);
  }
  if (!response.ok) {
    const fallback = response.status >= 500 ? "Xizmatda vaqtinchalik xato yuz berdi." : "So‘rov bajarilmadi.";
    let detail;
    try { detail = (await response.json()).detail; } catch { /* Use the localized status message. */ }
    throw new RequestFailure(typeof detail === "string" ? detail : fallback, response.status);
  }
  if (response.status === 204) return null;
  try {
    return await (binary ? response.blob() : response.json());
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new RequestFailure("Xizmatdan kelgan javobni o‘qib bo‘lmadi.");
  }
}

function showLoginError(text) {
  ui.loginError.textContent = text;
  ui.loginError.hidden = !text;
}

function showNotice(text, {retry = false, success = false} = {}) {
  ui.noticeText.textContent = text;
  ui.notice.hidden = !text;
  ui.retryButton.hidden = !retry;
  ui.closeNotice.hidden = retry;
  ui.notice.dataset.success = String(success);
}

function closeRoom() {
  const previous = room;
  room = null;
  closeCapture(false, previous);
  if (previous) {
    if (previous.finalizingCapture) {
      previous.finalizingCapture.send = false;
      previous.finalizingCapture.chunks.length = 0;
      stopTracks(previous.finalizingCapture);
      releaseCapture();
    }
    clearInterval(previous.heartbeat);
    clearInterval(previous.pollTimer);
    clearTimeout(previous.connectTimer);
    clearTimeout(previous.typingTimer);
    previous.observer?.disconnect();
    if (previous.socket?.readyState < WebSocket.CLOSING) previous.socket.close();
    disposeScope(previous);
    previous.rows.clear();
  }
  ui.messageInput.value = "";
  ui.fileInput.value = "";
  ui.composer.hidden = false;
  ui.messageList.replaceChildren();
  ui.messagesBox.scrollTop = 0;
  ui.noMessages.hidden = true;
  ui.historyButton.hidden = true;
  ui.historyButton.disabled = false;
  ui.peerName.textContent = "";
  ui.peerStatus.textContent = "";
  ui.chatAvatar.textContent = "";
  ui.chatNumber.textContent = "";
  ui.chatPanel.hidden = true;
  ui.emptyRoom.hidden = session?.role === "admin";
  delete ui.workspace.dataset.active;
}

function clearAdmin() {
  const old = adminScope;
  adminScope = null;
  disposeScope(old);
  ui.adminMediaList.replaceChildren();
  ui.adminUserList.replaceChildren();
  ui.adminMediaEmpty.hidden = true;
  ui.adminUsersEmpty.hidden = true;
  ui.createUserForm.reset();
  ui.adminMediaForm.reset();
}

function eraseProtected() {
  if (session) {
    disposeScope(session.visibility);
    session.visibility = createScope();
  }
  chats = [];
  for (const {items} of records.values()) items.clear();
  records.clear();
  closeRoom();
  clearAdmin();
  ui.searchInput.value = "";
  ui.chatList.replaceChildren();
  ui.chatCount.textContent = "";
  ui.chatCount.hidden = true;
  ui.noChats.hidden = true;
}

function endSession(message = "", revoke = false) {
  if (loginAttempt) disposeScope(loginAttempt);
  loginAttempt = null;
  const previous = session;
  session = null;
  recover = null;
  recovering = false;
  eraseProtected();
  if (previous) {
    clearInterval(previous.pollTimer);
    disposeScope(previous.visibility);
  }
  disposeScope(previous);
  purgeStorage();
  ui.accountName.textContent = "";
  ui.loginForm.reset();
  ui.loginButton.disabled = false;
  ui.workspace.hidden = true;
  delete ui.workspace.dataset.mode;
  ui.loginScreen.hidden = false;
  showNotice("");
  showLoginError(message);
  if (revoke && previous) {
    fetch("/auth/logout", {method: "POST", cache: "no-store", keepalive: true, headers: {Authorization: `Bearer ${previous.token}`}}).catch(() => {});
  }
  if (!document.hidden) ui.username.focus();
}

function closedFailure(error, owner = session, {allowRetry = true} = {}) {
  if (owner !== session || !owner || error.name === "AbortError") return;
  if (error.status === 401) {
    endSession(error.message || "Kirish muddati tugadi. Qayta kiring.");
    return;
  }
  const needsConnection = !error.status || error.status >= 500;
  const chatId = room?.chat.id ?? recover?.chatId ?? null;
  recover = allowRetry && needsConnection ? {chatId} : null;
  eraseProtected();
  if (!recover) {
    if (owner.role === "user") {
      const scope = owner.visibility;
      refreshChats(owner).catch((failure) => {
        if (owner !== session || scope !== owner.visibility || failure.name === "AbortError") return;
        if (failure.status === 401) {
          endSession(failure.message);
          return;
        }
        recover = {chatId: null};
        showNotice(CONNECTION_FAILURE, {retry: true});
      });
    } else {
      adminScope = createScope();
    }
  }
  showNotice(error instanceof RequestFailure ? error.message : "So‘rov bajarilmadi.", {retry: Boolean(recover)});
}

async function reconnect() {
  const owner = session;
  const attempt = recover;
  if (!owner || !attempt || recovering) return;
  recovering = true;
  ui.retryButton.disabled = true;
  try {
    await request("/auth/session", {owner});
    if (owner !== session || attempt !== recover) return;
    if (owner.role === "user") {
      await refreshChats(owner);
      if (owner !== session || attempt !== recover) return;
      const preferred = chats.find(chat => chat.id === attempt.chatId);
      recover = null;
      showNotice("");
      if (preferred) openRoom(preferred);
    } else {
      recover = null;
      showNotice("");
      await showAdminSection(adminSection);
    }
  } catch (error) {
    closedFailure(error, owner);
  } finally {
    recovering = false;
    ui.retryButton.disabled = false;
  }
}

async function login(event) {
  event.preventDefault();
  if (ui.loginButton.disabled) return;
  const username = normalizedName(ui.username.value);
  const password = ui.password.value;
  if (!username || !password) {
    showLoginError("Foydalanuvchi nomi va parolni kiriting.");
    (username ? ui.password : ui.username).focus();
    return;
  }
  showLoginError("");
  const attempt = createScope();
  loginAttempt = attempt;
  ui.loginButton.disabled = true;
  try {
    const result = await request("/auth/login", {owner: null, scope: attempt, method: "POST", body: {username, password}});
    if (loginAttempt !== attempt) return;
    purgeStorage();
    const owner = {...createScope(), token: result.access_token, userId: result.user_id, role: result.role, visibility: createScope()};
    session = owner;
    ui.loginForm.reset();
    ui.loginScreen.hidden = true;
    ui.workspace.hidden = false;
    ui.accountName.textContent = `@${result.username}`;
    const admin = owner.role === "admin";
    ui.workspace.dataset.mode = admin ? "admin" : "member";
    ui.emptyRoom.hidden = admin;
    ui.memberSidebar.hidden = admin;
    ui.adminSidebar.hidden = !admin;
    ui.adminPanel.hidden = !admin;
    try {
      if (admin) await showAdminSection("media");
      else await refreshChats(owner);
    } catch (error) { closedFailure(error, owner); }
    if (owner !== session) return;
    owner.pollTimer = setInterval(() => pollSession(owner), 12000);
  } catch (error) {
    if (loginAttempt !== attempt) return;
    ui.password.value = "";
    showLoginError(error instanceof RequestFailure ? error.message : LOGIN_FAILURE);
    ui.password.focus();
  } finally {
    if (loginAttempt === attempt) {
      loginAttempt = null;
      ui.loginButton.disabled = false;
    }
  }
}

function normalizedName(value) {
  return value.trim().replace(/^@/, "").toLowerCase();
}

function fullName(peer) {
  return `${peer.first_name} ${peer.last_name}`.trim();
}

function avatar(avatarNode, peer) {
  avatarNode.classList.remove("avatar-0", "avatar-1", "avatar-2", "avatar-3");
  avatarNode.classList.add(`avatar-${peer.id % 4}`);
  const initial = (part) => [...part.trim()][0] || "";
  avatarNode.textContent = `${initial(peer.first_name)}${initial(peer.last_name)}`.toLocaleUpperCase("uz");
}

function drawChats() {
  const rows = document.createDocumentFragment();
  for (const chat of chats) {
    const row = button("", "chat-row", () => openRoom(chat));
    row.dataset.chatId = chat.id;
    if (room?.chat.id === chat.id) row.setAttribute("aria-current", "true");
    const portrait = node("span", "avatar");
    portrait.setAttribute("aria-hidden", "true");
    avatar(portrait, chat.peer);
    const text = node("span", "row-text");
    text.append(node("span", "row-name", fullName(chat.peer)), node("span", "row-username", `@${chat.peer.username}`));
    row.append(portrait, text);
    rows.append(row);
  }
  ui.chatList.replaceChildren(rows);
  ui.noChats.hidden = chats.length !== 0;
  ui.chatCount.textContent = chats.length;
  ui.chatCount.hidden = chats.length === 0;
}

async function refreshChats(owner) {
  const scope = owner.visibility;
  const revision = owner.chatRevision = (owner.chatRevision || 0) + 1;
  const result = await request("/chats", {owner, scope});
  if (owner !== session || scope !== owner.visibility || revision !== owner.chatRevision) return;
  const changed = result.length !== chats.length || result.some((chat, index) => {
    const previous = chats[index];
    return chat.id !== previous.id || chat.peer.username !== previous.peer.username || fullName(chat.peer) !== fullName(previous.peer);
  });
  chats = result;
  if (room) {
    const current = chats.find(chat => chat.id === room.chat.id);
    if (current && current.delivered_through > room.delivered) {
      room.delivered = current.delivered_through;
      for (const [id, row] of room.rows) updateDelivery(room, id, row);
    }
  }
  if (changed || ui.noChats.hidden && !chats.length) drawChats();
}

async function pollSession(owner) {
  if (owner !== session || recover || owner.polling) return;
  owner.polling = true;
  try {
    if (owner.role === "user") await refreshChats(owner);
    else await request("/auth/session", {owner});
  } catch (error) { closedFailure(error, owner); }
  finally { owner.polling = false; }
}

async function search(event) {
  event.preventDefault();
  const owner = session;
  const username = normalizedName(ui.searchInput.value);
  if (!owner || recover) return;
  if (!USERNAME_PATTERN.test(username)) {
    showNotice("Foydalanuvchi nomiga 3–24 ta harf, raqam yoki pastki chiziq kiriting.");
    return;
  }
  const submit = ui.searchForm.querySelector("button");
  const scope = owner.visibility;
  if (submit.disabled) return;
  submit.disabled = true;
  try {
    const result = await request("/chats/open", {owner, scope, method: "POST", body: {username}});
    if (owner !== session || scope !== owner.visibility || recover) return;
    owner.chatRevision = (owner.chatRevision || 0) + 1;
    ui.searchInput.value = "";
    chats = [result, ...chats.filter(chat => chat.id !== result.id)];
    openRoom(result);
  } catch (error) { closedFailure(error, owner); }
  finally { submit.disabled = false; }
}

function openRoom(chat, {httpOnly = false} = {}) {
  const owner = session;
  if (!owner || owner.role !== "user" || recover || room?.chat.id === chat.id) return;
  closeRoom();
  showNotice("");
  const saved = records.get(chat.id) || {items: new Map(), cursor: null, earlier: false};
  records.set(chat.id, saved);
  const view = {
    ...createScope(), owner, chat, saved, rows: new Map(), httpOnly, ready: httpOnly, online: false,
    delivered: chat.delivered_through || 0,
    typing: false, lastTyping: 0, lastPong: Date.now(), lastAck: 0, syncing: false, resync: false,
  };
  room = view;
  if (httpOnly) {
    view.pollTimer = setInterval(() => {
      if (!view.syncing) syncRoom(view);
    }, CHAT_POLL_INTERVAL);
    syncRoom(view);
    return;
  }
  showRoom(view);

  function disconnect() {
    if (room !== view) return;
    if (view.ready) {
      closedFailure(new RequestFailure(CONNECTION_FAILURE), owner);
      return;
    }
    view.saved.items.clear();
    records.delete(chat.id);
    closeRoom();
    openRoom(chat, {httpOnly: true});
  }

  try {
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    const endpoint = new URL("/ws/chats/" + chat.id, location.href);
    endpoint.protocol = scheme;
    const socket = new WebSocket(endpoint, ["xasanchat", "bearer." + owner.token]);
    view.socket = socket;
    socket.addEventListener("message", event => receiveSocket(view, event));
    socket.addEventListener("close", (event) => {
      if (room !== view) return;
      if (event.code === 4001) endSession("Kirish muddati tugadi. Qayta kiring.");
      else if (event.code === 4004) closedFailure(new RequestFailure("Suhbat mavjud emas yoki uni ochish huquqi yo‘q.", 404), owner);
      else disconnect();
    });
    view.connectTimer = setTimeout(disconnect, 4000);
  } catch { disconnect(); }
}

function showRoom(view) {
  const {chat} = view;
  ui.workspace.dataset.active = "true";
  ui.emptyRoom.hidden = true;
  ui.chatPanel.hidden = false;
  ui.peerName.textContent = fullName(chat.peer);
  ui.chatNumber.textContent = `№ ${chat.id}`;
  avatar(ui.chatAvatar, chat.peer);
  setRoomControls(view, false);
  drawChats();
  updatePresence(view);
}

function socketSend(view, payload) {
  if (room !== view || view.socket?.readyState !== WebSocket.OPEN) return false;
  try {
    view.socket.send(JSON.stringify(payload));
    return true;
  } catch {
    closedFailure(new RequestFailure(CONNECTION_FAILURE), view.owner);
    return false;
  }
}

function receiveSocket(view, event) {
  if (room !== view) return;
  let signal;
  try { signal = JSON.parse(event.data); } catch {
    closedFailure(new RequestFailure(CONNECTION_FAILURE), view.owner);
    return;
  }
  if (signal.event === "pong") {
    view.lastPong = Date.now();
    return;
  }
  if (signal.chat_id !== undefined && signal.chat_id !== view.chat.id) return;
  if (signal.event === "ready") {
    if (view.ready) return;
    clearTimeout(view.connectTimer);
    view.ready = true;
    view.online = Boolean(signal.online);
    view.delivered = Math.max(view.delivered, signal.delivered_through || 0);
    updatePresence(view);
    view.heartbeat = setInterval(() => {
      if (Date.now() - view.lastPong > 26000) closedFailure(new RequestFailure(CONNECTION_FAILURE), view.owner);
      else socketSend(view, {event: "ping"});
    }, 9000);
    syncRoom(view);
    return;
  }
  if (!view.ready) return;
  if (signal.event === "new_message" && signal.message?.chat_id === view.chat.id) {
    if (view.initialized) {
      mergeMessages(view, [signal.message]);
      view.typing = false;
      updatePresence(view);
    }
    syncRoom(view);
  }
  if (signal.event === "presence" && signal.user_id === view.chat.peer.id) {
    view.online = Boolean(signal.online);
    if (!view.online) view.typing = false;
    updatePresence(view);
  }
  if (signal.event === "typing" && signal.user_id === view.chat.peer.id) {
    clearTimeout(view.typingTimer);
    view.online = true;
    view.typing = true;
    updatePresence(view);
    view.typingTimer = setTimeout(() => {
      view.typing = false;
      updatePresence(view);
    }, 3200);
  }
  if (signal.event === "delivered" && signal.user_id === view.chat.peer.id) {
    view.delivered = Math.max(view.delivered, signal.message_id || 0);
    for (const [id, row] of view.rows) updateDelivery(view, id, row);
  }
}

function updatePresence(view) {
  if (room !== view) return;
  if (!view.ready) ui.peerStatus.textContent = "Ulanmoqda…";
  else if (view.httpOnly) ui.peerStatus.textContent = "Suhbat yangilanmoqda";
  else if (view.typing) ui.peerStatus.textContent = "Yozmoqda…";
  else ui.peerStatus.textContent = view.online ? "Tarmoqda" : "Tarmoqda emas";
  ui.peerStatus.dataset.online = String(view.ready && view.online);
}

function setRoomControls(view, enabled) {
  if (room !== view) return;
  enabled = enabled && !view.finalizingCapture;
  ui.messageInput.disabled = !enabled;
  ui.attachButton.disabled = !enabled;
  ui.voiceButton.disabled = !enabled;
  ui.videoButton.disabled = !enabled;
  ui.sendButton.disabled = !enabled || !ui.messageInput.value.trim();
}

async function syncRoom(view) {
  if (room !== view || !view.ready) return;
  if (view.syncing) {
    view.resync = true;
    return;
  }
  view.syncing = true;
  try {
    do {
      view.resync = false;
      let page;
      do {
        const {cursor} = view.saved;
        const query = cursor ? `&after_id=${cursor}` : "";
        page = await request(`/chats/${view.chat.id}/messages?limit=${PAGE_SIZE}${query}`, {owner: view.owner, scope: view});
        if (room !== view) return;
        if (!cursor) view.saved.earlier = page.length === PAGE_SIZE;
        for (const message of page) view.saved.cursor = Math.max(view.saved.cursor || 0, message.id);
        const firstDraw = !view.initialized;
        view.initialized = true;
        if (firstDraw && view.httpOnly) showRoom(view);
        mergeMessages(view, page, {redraw: firstDraw});
        setRoomControls(view, !view.pending);
        // The newest initial page is bounded. Only a delta page can require another page.
        if (!cursor) break;
      } while (page.length === PAGE_SIZE);
    } while (view.resync && room === view);
  } catch (error) { if (room === view) closedFailure(error, view.owner); }
  finally { view.syncing = false; }
}

async function loadHistory() {
  const view = room;
  if (!view || !view.saved.earlier || !view.saved.items.size || ui.historyButton.disabled) return;
  ui.historyButton.disabled = true;
  try {
    let before = Infinity;
    for (const id of view.saved.items.keys()) before = Math.min(before, id);
    const page = await request(`/chats/${view.chat.id}/messages?limit=${PAGE_SIZE}&before_id=${before}`, {owner: view.owner, scope: view});
    if (room !== view) return;
    view.saved.earlier = page.length === PAGE_SIZE;
    mergeMessages(view, page, {history: true});
  } catch (error) { if (room === view) closedFailure(error, view.owner); }
  finally { if (room === view) ui.historyButton.disabled = false; }
}

function mergeMessages(view, messages, {redraw = false, history = false} = {}) {
  if (room !== view) return;
  for (const message of messages) if (message.chat_id === view.chat.id) view.saved.items.set(message.id, message);
  const box = ui.messagesBox;
  const previousHeight = box.scrollHeight;
  const previousTop = box.scrollTop;
  const atEnd = previousHeight - previousTop - box.clientHeight < 85;
  const next = redraw ? [...view.saved.items.values()] : messages;
  let incoming = view.lastAck;
  for (const message of [...next].sort((a, b) => a.id - b.id)) {
    if (message.chat_id !== view.chat.id || view.rows.has(message.id)) continue;
    const row = drawMessage(view, message);
    let after = ui.messageList.lastElementChild;
    while (after && Number(after.dataset.messageId) > message.id) after = after.previousElementSibling;
    if (after) after.after(row); else ui.messageList.prepend(row);
    view.rows.set(message.id, row);
    if (message.sender_id !== view.owner.userId) incoming = Math.max(incoming, message.id);
  }
  ui.historyButton.hidden = !view.saved.earlier;
  ui.noMessages.hidden = view.rows.size !== 0;
  if (history) box.scrollTop = previousTop + box.scrollHeight - previousHeight;
  else if (redraw || atEnd) box.scrollTop = box.scrollHeight;
  if (incoming > view.lastAck && socketSend(view, {event: "received", message_id: incoming})) view.lastAck = incoming;
}

function drawMessage(view, message) {
  const outgoing = message.sender_id === view.owner.userId;
  const row = node("article", outgoing ? "message-row outgoing" : "message-row");
  row.dataset.messageId = message.id;
  const bubble = node("div", "bubble");
  if (message.media) {
    const asset = {...message.media, msg_type: message.msg_type};
    const path = `/media/${asset.id}/view`;
    bubble.append(makeMedia(view, asset, path, {autoImage: true}));
  } else {
    const body = node("p", "bubble-body");
    appendMessageText(body, message.cipher_payload, message.safe_url);
    bubble.append(body);
  }
  const stamp = node("time", "", timeFormat.format(timestamp(message.created_at)));
  stamp.dateTime = message.created_at;
  const meta = node("footer", "message-meta");
  meta.append(stamp);
  if (outgoing) meta.append(node("span", "delivery"));
  bubble.append(meta);
  row.append(bubble);
  updateDelivery(view, message.id, row);
  return row;
}

function timestamp(value) {
  const date = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`);
  return Number.isFinite(date.valueOf()) ? date : new Date(0);
}

function updateDelivery(view, id, row) {
  const badge = row.querySelector(".delivery");
  if (!badge) return;
  const delivered = id <= view.delivered;
  badge.textContent = delivered ? "✓✓" : "✓";
  badge.title = delivered ? "Yetkazildi" : "Yuborildi";
  badge.setAttribute("aria-label", badge.title);
}

function safeLink(value) {
  if (!/^https?:\/\/[^/?#]/i.test(value)) return null;
  try {
    const url = new URL(value);
    if ((url.protocol === "http:" || url.protocol === "https:") && !url.username && !url.password) return url.href;
  } catch { /* Keep malformed links as plain text. */ }
  return null;
}

function appendMessageText(target, text, singleUrl) {
  const addLink = (label, url) => {
    const anchor = node("a", "", label);
    anchor.href = url;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    anchor.draggable = false;
    target.append(anchor);
  };
  if (singleUrl && safeLink(singleUrl) && (!text || text === singleUrl)) {
    addLink(singleUrl, safeLink(singleUrl));
    return;
  }
  let last = 0;
  for (const match of text.matchAll(/https?:\/\/[^\s<>"'\u2018\u2019\u201c\u201d]+/gi)) {
    const part = match[0].replace(/[.,!?:;\])}]+$/, "");
    const url = safeLink(part);
    if (!url) continue;
    target.append(document.createTextNode(text.slice(last, match.index)));
    addLink(part, url);
    last = match.index + part.length;
  }
  target.append(document.createTextNode(text.slice(last)));
}

function currentScope(scope) {
  return scope === room || scope === adminScope;
}

function makeMedia(scope, asset, path, {autoImage = false} = {}) {
  const wrap = node("div", "message-media");
  const isImage = asset.msg_type === "image";
  const isVoice = asset.msg_type === "voice";
  const owner = scope.owner || session;
  const label = isImage ? "Rasmni ochish" : isVoice ? "Ovozni eshitish" : "Videoni ochish";
  const open = button(label, "plain-button", show);
  wrap.append(open);

  async function show() {
    if (!currentScope(scope) || open.disabled) return;
    open.disabled = true;
    open.textContent = "Ochilmoqda…";
    try {
      const blob = await request(path, {owner, scope, binary: true});
      if (!currentScope(scope) || !wrap.isConnected) return;
      const url = URL.createObjectURL(blob);
      scope.urls.add(url);
      const source = isImage ? node("img", "media-image") : node(isVoice ? "audio" : "video", "media-video");
      scope.sources.add(source);
      source.draggable = false;
      source.addEventListener("error", () => {
        if (currentScope(scope)) closedFailure(new RequestFailure(MEDIA_FAILURE), owner);
      });
      if (isImage) {
        source.alt = "Suhbatdagi rasm";
        source.decoding = "async";
        if (room === scope && ui.messagesBox.scrollHeight - ui.messagesBox.scrollTop - ui.messagesBox.clientHeight < 85) {
          source.addEventListener("load", () => {
            if (room === scope) ui.messagesBox.scrollTop = ui.messagesBox.scrollHeight;
          }, {once: true});
        }
        wrap.replaceChildren(source);
      } else {
        source.preload = "metadata";
        source.playsInline = true;
        source.disablePictureInPicture = true;
        source.disableRemotePlayback = true;
        source.setAttribute("controlsList", "nodownload noremoteplayback nofullscreen");
        if (asset.msg_type === "video_note") source.classList.add("round");
        if (isVoice) source.hidden = true;
        wrap.replaceChildren(source, playerControls(source));
      }
      source.src = url;
    } catch (error) {
      if (currentScope(scope)) closedFailure(error, owner);
    }
  }

  if (autoImage && isImage && "IntersectionObserver" in window) {
    scope.observer ??= new IntersectionObserver((entries, observer) => {
      for (const entry of entries) if (entry.isIntersecting) {
        observer.unobserve(entry.target);
        entry.target.click();
      }
    }, {root: ui.messagesBox});
    scope.observer.observe(open);
  }
  return wrap;
}

function playerControls(source) {
  const controls = node("div", "media-controls");
  const toggle = button("Ijro etish", "plain-button", async () => {
    if (!source.paused) {
      source.pause();
      return;
    }
    try { await source.play(); } catch (error) {
      if (source.isConnected && error.name !== "AbortError") closedFailure(new RequestFailure(MEDIA_FAILURE));
    }
  });
  const seek = node("input");
  seek.type = "range";
  seek.min = "0";
  seek.max = "1000";
  seek.value = "0";
  seek.disabled = true;
  seek.setAttribute("aria-label", "Ijro joyi");
  const stamp = node("span", "", "0:00");
  const prettyTime = seconds => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
  seek.addEventListener("input", () => {
    if (Number.isFinite(source.duration)) source.currentTime = Number(seek.value) * source.duration / 1000;
  });
  function update() {
    const {currentTime, duration} = source;
    const hasDuration = Number.isFinite(duration) && duration > 0;
    seek.disabled = !hasDuration;
    if (hasDuration) seek.value = String(Math.floor(currentTime * 1000 / duration));
    stamp.textContent = hasDuration ? `${prettyTime(currentTime)} / ${prettyTime(duration)}` : prettyTime(currentTime);
  }
  for (const name of ["loadedmetadata", "durationchange", "timeupdate"]) source.addEventListener(name, update);
  source.addEventListener("play", () => { toggle.textContent = "To‘xtatish"; });
  source.addEventListener("pause", () => { toggle.textContent = "Ijro etish"; });
  controls.append(toggle, seek, stamp);
  return controls;
}

function composerChanged() {
  const view = room;
  if (!view?.initialized) return;
  setRoomControls(view, !view.pending && !view.capture);
  const now = Date.now();
  if (ui.messageInput.value.trim() && now - view.lastTyping > 1200 && socketSend(view, {event: "typing"})) view.lastTyping = now;
}

async function sendText(event) {
  event.preventDefault();
  const view = room;
  const text = ui.messageInput.value.trim();
  if (!view?.initialized || view.pending || view.capture || view.finalizingCapture || !text) return;
  const url = text.length <= 2048 && /^https?:\/\/\S+$/i.test(text) && safeLink(text) ? text : null;
  const body = {msg_type: url ? "link" : "text", cipher_payload: text};
  if (url) body.url = url;
  await sendContent(view, "messages", body, true);
}

async function sendContent(view, endpoint, body, clearInput = false) {
  if (room !== view || !view.initialized || view.pending) return;
  showNotice("");
  view.pending = true;
  setRoomControls(view, false);
  try {
    const message = await request(`/chats/${view.chat.id}/${endpoint}`, {owner: view.owner, scope: view, method: "POST", body});
    if (room !== view) return;
    if (clearInput) ui.messageInput.value = "";
    mergeMessages(view, [message]);
    syncRoom(view);
  } catch (error) { if (room === view) closedFailure(error, view.owner); }
  finally {
    view.pending = false;
    if (room === view) {
      setRoomControls(view, true);
      if (clearInput) ui.messageInput.focus();
    }
  }
}

async function upload(view, type, blob, filename) {
  if (room !== view) return;
  if (blob.size > MAX_BYTES) {
    showNotice(SIZE_FAILURE);
    return;
  }
  if (blob.size === 0) {
    showNotice("Bo‘sh faylni yuborib bo‘lmaydi.");
    return;
  }
  const form = new FormData();
  form.append("msg_type", type);
  form.append("file", blob, filename);
  await sendContent(view, "media", form);
}

async function chooseFile() {
  const view = room;
  const file = ui.fileInput.files[0];
  ui.fileInput.value = "";
  if (!view || !file) return;
  const type = file.type.startsWith("image/") || (!file.type && /\.(avif|bmp|gif|heic|heif|jpe?g|png|webp)$/i.test(file.name)) ? "image"
    : file.type.startsWith("video/") || (!file.type && /\.(avi|m4v|mkv|mov|mp4|mpeg|ogv|webm)$/i.test(file.name)) ? "video" : null;
  if (!type) {
    showNotice("Rasm yoki video faylini tanlang.");
    return;
  }
  await upload(view, type, file, file.name);
}

function stopTracks(capture) {
  for (const track of capture.stream?.getTracks() || []) track.stop();
}

function releaseCapture() {
  ui.cameraPreview.srcObject = null;
  ui.cameraPreview.hidden = true;
  ui.captureBar.hidden = true;
  ui.cancelCapture.disabled = false;
  ui.composer.hidden = false;
}

function closeCapture(send, view = room) {
  const capture = view?.capture;
  if (!capture) return;
  view.capture = null;
  capture.send = send && capture.recorder?.state === "recording";
  if (capture.send) {
    view.finalizingCapture = capture;
    ui.captureLabel.textContent = "Yozuv tayyorlanmoqda…";
    ui.finishCapture.disabled = true;
    ui.cancelCapture.disabled = true;
  }
  if (capture.recorder?.state === "recording") capture.recorder.stop();
  if (!capture.send) {
    capture.chunks.length = 0;
    stopTracks(capture);
    releaseCapture();
  }
  setRoomControls(view, view.initialized && !view.pending);
}

async function startCapture(video) {
  const view = room;
  if (!view?.initialized || view.capture || view.pending || view.finalizingCapture) return;
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
    showNotice("Bu brauzerda yozib olish uchun xavfsiz ulanish va mos qurilma kerak.");
    return;
  }
  const capture = {stream: null, recorder: null, chunks: [], bytes: 0, send: false};
  view.capture = capture;
  showNotice("");
  ui.captureLabel.textContent = video ? "Kameraga ruxsat so‘ralmoqda…" : "Mikrofonga ruxsat so‘ralmoqda…";
  ui.captureBar.hidden = false;
  ui.composer.hidden = true;
  ui.finishCapture.disabled = true;
  try {
    const stream = await navigator.mediaDevices.getUserMedia({audio: true, video: video ? {facingMode: "user", width: {ideal: 480}, height: {ideal: 480}, aspectRatio: {ideal: 1}} : false});
    capture.stream = stream;
    if (room !== view || view.capture !== capture) {
      stopTracks(capture);
      return;
    }
    if (video) {
      const cameraTrack = stream.getVideoTracks()[0];
      if (cameraTrack?.readyState !== "live") throw new DOMException("Kamera ishga tushmadi.", "NotReadableError");
      cameraTrack.addEventListener("ended", () => {
        if (room === view && view.capture === capture) {
          closeCapture(false, view);
          showNotice("Kamera bilan aloqa uzildi.");
        }
      }, {once: true});
      ui.captureLabel.textContent = "Kamera tasviri kutilmoqda…";
      ui.cameraPreview.srcObject = stream;
      ui.cameraPreview.hidden = false;
      await ui.cameraPreview.play();
      if (room !== view || view.capture !== capture) return;
    }
    const types = video ? ["video/webm;codecs=vp8,opus", "video/webm", "video/mp4"] : ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/webm", "audio/mp4"];
    const mimeType = types.find(type => MediaRecorder.isTypeSupported(type));
    const recorder = new MediaRecorder(stream, mimeType ? {mimeType} : undefined);
    capture.recorder = recorder;
    recorder.addEventListener("dataavailable", ({data}) => {
      if (!data.size || view.capture !== capture && !capture.send) return;
      capture.bytes += data.size;
      if (capture.bytes > MAX_BYTES) {
        capture.send = false;
        capture.chunks.length = 0;
        if (view.capture === capture) closeCapture(false, view);
        if (room === view) showNotice(SIZE_FAILURE);
      } else capture.chunks.push(data);
    });
    recorder.addEventListener("error", () => {
      if (room === view && view.capture === capture) {
        closeCapture(false, view);
        showNotice("Yozib olishda xato yuz berdi.");
      } else if (room === view && view.finalizingCapture === capture) {
        capture.send = false;
        view.finalizingCapture = null;
        stopTracks(capture);
        releaseCapture();
        setRoomControls(view, !view.pending);
        showNotice("Yozib olishda xato yuz berdi.");
      }
    });
    recorder.addEventListener("stop", () => {
      if (room === view && view.capture === capture) closeCapture(false, view);
      stopTracks(capture);
      if (view.finalizingCapture === capture && room === view) {
        view.finalizingCapture = null;
        releaseCapture();
        setRoomControls(view, !view.pending);
      }
      if (room !== view || !capture.send) return;
      if (!capture.bytes) {
        showNotice("Yozuv juda qisqa. Qayta yozib ko‘ring.");
        return;
      }
      const type = (capture.chunks[0]?.type || recorder.mimeType).split(";")[0];
      const ext = type?.endsWith("mp4") ? (video ? "mp4" : "m4a") : type?.endsWith("ogg") ? "ogg" : "webm";
      const stem = video ? "dumaloq-video" : "ovozli-xabar";
      upload(view, video ? "video_note" : "voice", new Blob(capture.chunks, {type}), `${stem}.${ext}`);
      capture.chunks.length = 0;
    }, {once: true});
    recorder.start(250);
    ui.captureLabel.textContent = video ? "Dumaloq video yozilmoqda" : "Ovoz yozilmoqda";
    ui.finishCapture.disabled = false;
  } catch (error) {
    if (room !== view || view.capture !== capture) return;
    closeCapture(false, view);
    if (error.name === "NotAllowedError") {
      showNotice(video ? "Kamera yoki mikrofonga ruxsat berilmadi." : "Mikrofonga ruxsat berilmadi.");
    } else {
      showNotice(video ? "Kamera yoki mikrofonni ishga tushirib bo‘lmadi." : "Mikrofonni ishga tushirib bo‘lmadi.");
    }
  }
}

async function showAdminSection(section) {
  const owner = session;
  if (owner?.role !== "admin" || recover) return;
  clearAdmin();
  adminScope = createScope();
  const scope = adminScope;
  adminSection = section;
  const media = section === "media";
  ui.adminHeading.textContent = media ? "Rasm va videolar" : "Foydalanuvchilar";
  ui.mediaPanel.hidden = !media;
  ui.usersPanel.hidden = media;
  ui.mediaTab.toggleAttribute("aria-current", media);
  ui.usersTab.toggleAttribute("aria-current", !media);
  (media ? ui.mediaTab : ui.usersTab).setAttribute("aria-current", "page");
  showNotice("");
  if (!media) {
    try { await refreshUsers(owner, scope); } catch (error) {
      if (scope === adminScope) closedFailure(error, owner);
    }
  }
}

function adminCard(title, description) {
  const card = node("article", "admin-card");
  const text = node("div");
  text.append(node("h3", "", title), node("p", "", description));
  const actions = node("div", "admin-actions");
  card.append(text, actions);
  return {card, actions};
}

async function loadAdminMedia(event) {
  event.preventDefault();
  const owner = session;
  const chatId = Number(ui.adminChatId.value.trim());
  if (owner?.role !== "admin" || recover) return;
  if (!/^\d+$/.test(ui.adminChatId.value.trim()) || !Number.isSafeInteger(chatId) || chatId < 1) {
    showNotice("Suhbat raqamini musbat butun son bilan kiriting.");
    return;
  }
  disposeScope(adminScope);
  const scope = createScope();
  adminScope = scope;
  ui.adminMediaList.replaceChildren();
  ui.adminMediaEmpty.hidden = true;
  showNotice("");
  try {
    const assets = await request(`/admin/chats/${chatId}/media`, {owner, scope});
    if (owner !== session || scope !== adminScope) return;
    ui.adminMediaEmpty.hidden = assets.length !== 0;
    for (const asset of assets) {
      const {card, actions} = adminCard(asset.original_filename, `${fileSize(asset.size_bytes)} · ${dateTimeFormat.format(timestamp(asset.created_at))}`);
      actions.append(button("Yuklab olish", "plain-button", () => downloadAdminMedia(owner, scope, asset)));
      card.append(makeMedia(scope, asset, `/admin/media/${asset.id}/view`));
      ui.adminMediaList.append(card);
    }
  } catch (error) { if (scope === adminScope) closedFailure(error, owner); }
}

function fileSize(bytes) {
  const format = new Intl.NumberFormat("uz-Latn", {maximumFractionDigits: 1});
  if (bytes >= 1024 * 1024) return `${format.format(bytes / (1024 * 1024))} MB`;
  if (bytes >= 1024) return `${format.format(bytes / 1024)} KB`;
  return `${format.format(bytes)} bayt`;
}

async function downloadAdminMedia(owner, scope, asset) {
  if (owner.role !== "admin" || owner !== session || scope !== adminScope) return;
  try {
    const blob = await request(`/admin/media/${asset.id}/download`, {owner, scope, binary: true});
    if (owner !== session || scope !== adminScope) return;
    const url = URL.createObjectURL(blob);
    scope.urls.add(url);
    const link = node("a");
    link.href = url;
    link.download = asset.original_filename;
    link.hidden = true;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => {
      URL.revokeObjectURL(url);
      scope.urls.delete(url);
    }, 1000);
  } catch (error) { if (scope === adminScope) closedFailure(error, owner); }
}

async function refreshUsers(owner, scope) {
  const revision = scope.userRevision = (scope.userRevision || 0) + 1;
  const list = await request("/admin/users", {owner, scope});
  if (owner !== session || scope !== adminScope || revision !== scope.userRevision) return;
  ui.adminUserList.replaceChildren();
  ui.adminUsersEmpty.hidden = list.length !== 0;
  for (const person of list) {
    const state = person.is_active ? "Faol" : "To‘xtatilgan";
    const {card, actions} = adminCard(fullName(person), `@${person.username} · ${state}`);
    actions.append(button(person.is_active ? "To‘xtatish" : "Faollashtirish", "plain-button", (event) => setUserStatus(owner, scope, person, event.currentTarget)));
    ui.adminUserList.append(card);
  }
}

async function createUser(event) {
  event.preventDefault();
  const owner = session;
  const scope = adminScope;
  const submit = ui.createUserForm.querySelector("button");
  if (owner?.role !== "admin" || !scope || recover || submit.disabled) return;
  const username = normalizedName(ui.newUsername.value);
  const firstName = ui.newFirstName.value.trim();
  const lastName = ui.newLastName.value.trim();
  const password = ui.newPassword.value;
  if (!firstName || !lastName || !USERNAME_PATTERN.test(username) || password.length < 8) {
    showNotice("Ism va familiyani, 3–24 belgili foydalanuvchi nomini hamda kamida 8 belgili parolni kiriting.");
    return;
  }
  submit.disabled = true;
  ui.newPassword.value = "";
  try {
    await request("/admin/users", {owner, scope, method: "POST", body: {username, first_name: firstName, last_name: lastName, password}});
    if (owner !== session || scope !== adminScope) return;
    ui.createUserForm.reset();
    await refreshUsers(owner, scope);
    if (owner === session && scope === adminScope) showNotice("Foydalanuvchi qo‘shildi.", {success: true});
  } catch (error) { if (scope === adminScope) closedFailure(error, owner); }
  finally { submit.disabled = false; }
}

async function setUserStatus(owner, scope, person, control) {
  control.disabled = true;
  try {
    await request(`/admin/users/${person.id}/status`, {owner, scope, method: "PATCH", body: {is_active: !person.is_active}});
    if (owner === session && scope === adminScope) await refreshUsers(owner, scope);
  } catch (error) { if (scope === adminScope) closedFailure(error, owner); }
  finally { control.disabled = false; }
}

ui.loginForm.addEventListener("submit", login);
ui.logoutButton.addEventListener("click", () => endSession("", true));
ui.searchForm.addEventListener("submit", search);
ui.backButton.addEventListener("click", () => { closeRoom(); drawChats(); });
ui.closeNotice.addEventListener("click", () => showNotice(""));
ui.retryButton.addEventListener("click", reconnect);
ui.historyButton.addEventListener("click", loadHistory);
ui.composer.addEventListener("submit", sendText);
ui.messageInput.addEventListener("input", composerChanged);
ui.messageInput.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) sendText(event);
});
ui.attachButton.addEventListener("click", () => ui.fileInput.click());
ui.fileInput.addEventListener("change", chooseFile);
ui.voiceButton.addEventListener("click", () => startCapture(false));
ui.videoButton.addEventListener("click", () => startCapture(true));
ui.cancelCapture.addEventListener("click", () => closeCapture(false));
ui.finishCapture.addEventListener("click", () => closeCapture(true));
ui.adminMediaForm.addEventListener("submit", loadAdminMedia);
ui.createUserForm.addEventListener("submit", createUser);
ui.mediaTab.addEventListener("click", () => showAdminSection("media"));
ui.usersTab.addEventListener("click", () => showAdminSection("users"));

for (const event of ["copy", "cut", "contextmenu", "dragstart", "selectstart"]) {
  ui.messagesBox.addEventListener(event, action => action.preventDefault());
  ui.adminMediaList.addEventListener(event, action => action.preventDefault());
}
window.addEventListener("offline", () => {
  if (session) closedFailure(new RequestFailure(CONNECTION_FAILURE));
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && session) pollSession(session);
});
window.addEventListener("pagehide", () => endSession("", true));
purgeStorage();
