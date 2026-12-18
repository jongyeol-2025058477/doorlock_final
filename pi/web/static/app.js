"use strict";

const element = (id) => document.getElementById(id);
const buttons = [element("lock"), element("unlock")];
const image = element("camera");
const alerts = element("alerts");
const history = element("history");
const older = element("older");
const sessionKey = "doorlock.pending";
const stateLabels = { LOCKED: "잠김", UNLOCKED: "잠금 해제" };
const clock = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3,
  hourCycle: "h23",
});

let cursor = 0;
let stream;
let online = false;
let currentState = null;
let serialReady = false;
let storageReady = true;
let busy = false;
let pending = loadPending();
let lastMessage = 0;
let firstHistory = null;
let videoRevision = null;
let checkingVideo = false;
let checkingSnapshot = false;
let needsSnapshot = false;
let requiredCursor = 0;
let starting = false;
let loaded = false;

const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
function selectTab(selected) {
  cancelGesture();
  tabs.forEach((tab) => {
    const active = tab === selected;
    tab.setAttribute("aria-selected", active);
    tab.tabIndex = active ? 0 : -1;
    element(tab.getAttribute("aria-controls")).hidden = !active;
  });
  selected.focus({ preventScroll: true });
  window.scrollTo(0, 0);
}

tabs.forEach((tab, index) => {
  tab.addEventListener("click", () => selectTab(tab));
  tab.addEventListener("keydown", (event) => {
    const positions = {
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      ArrowRight: (index + 1) % tabs.length,
      Home: 0, End: tabs.length - 1,
    };
    if (Object.hasOwn(positions, event.key)) {
      event.preventDefault();
      selectTab(tabs[positions[event.key]]);
    }
  });
});

async function request(path, options = {}) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 5000);
  try {
    const response = await fetch(path, { ...options, signal: abort.signal });
    return { status: response.status, data: await response.json() };
  } finally {
    clearTimeout(timer);
  }
}

const connection = element("connection");
document.addEventListener("click", (event) => {
  if (!connection.contains(event.target)) connection.open = false;
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") connection.open = false;
});

function synchronizing() {
  return needsSnapshot || cursor < requiredCursor;
}

function showConnection() {
  const errors = [];
  function status(id, ready, normal, error) {
    const line = element(id);
    line.textContent = ready ? normal : error;
    line.toggleAttribute("data-error", !ready);
    if (!ready) errors.push(error);
  }
  status("pi-status", online, "Pi 연결됨", "Pi 연결 확인 중");
  status("storage-status", storageReady, "기록 저장 정상", "기록 저장 확인 필요");
  if (!online || !storageReady) {
    const serial = element("serial-status");
    serial.textContent = "시리얼 상태 확인 보류";
    serial.removeAttribute("data-error");
  } else if (synchronizing()) {
    status("serial-status", false, "", "시리얼 상태 확인 중");
  } else {
    status("serial-status", serialReady, "시리얼 연결됨", "시리얼 연결 확인 필요");
  }
  status("video-status", !image.hidden, "영상 연결됨", "영상 연결 확인 중");
  connection.classList.toggle("fault", errors.length > 0);
  const summary = errors[0] || "연결됨";
  if (element("summary").textContent !== summary) element("summary").textContent = summary;
}

function updateControls() {
  showConnection();
  const known = online && serialReady && storageReady && !synchronizing();
  const locked = currentState === "LOCKED";
  const title = known ? (locked ? "잠겨 있어요" : "잠금 해제됨") : "현재 상태 확인 불가";
  const state = element("door-state");
  if (state.textContent !== title) state.textContent = title;
  state.parentElement.classList.toggle("unknown", !known);
  element("padlock").toggleAttribute("hidden", !known);
  element("padlock").firstElementChild.setAttribute("d", locked
    ? "M9 19V13a11 11 0 0 1 22 0v6" : "M9 19V13a11 11 0 0 1 22 0");
  const disabled = !known || busy || pending !== null;
  buttons.forEach((button) => { button.disabled = disabled; });
  slide.hidden = known && !locked;
  slide.classList.toggle("disabled", disabled);
  element("lock").classList.toggle("primary", known && !locked);
  const label = known && !locked ? "다시 잠그기" : "잠금";
  if (element("lock").textContent !== label) element("lock").textContent = label;
  if (disabled) cancelGesture();
}

function showState(status, state) {
  serialReady = status === "ready" && Boolean(stateLabels[state]);
  if (currentState !== state) cancelGesture();
  currentState = state;
}

function showAvailability(current) {
  storageReady = current.storage_status === "ready";
  if (!storageReady) showState("unavailable", null);
  else if (current.cursor === cursor) showState(current.serial_status, current.state);
  busy = current.busy;
}

function koreaTime(date) {
  const parts = Object.fromEntries(
    clock.formatToParts(date).map(({ type, value }) => [type, value]),
  );
  const day = `${parts.year}-${parts.month}-${parts.day}`;
  const minute = `${parts.hour}:${parts.minute}`;
  return { day, minute, full: `${day} ${minute}:${parts.second}.${parts.fractionalSecond} KST` };
}

function timeElement(receivedAt, compact = false) {
  const time = document.createElement("time");
  time.dateTime = receivedAt;
  const { day, minute, full } = koreaTime(new Date(receivedAt));
  time.textContent = compact ? minute : full;
  if (compact) {
    time.dataset.date = day;
    time.title = full;
    time.setAttribute("aria-label", full);
  }
  return time;
}

const visits = element("visits");
const photo = element("photo");
const enlarged = element("enlarged");
const doorbells = element("doorbells");
const bellHeader = doorbells.parentElement;
let bellCount = 0;
let bellTimer;
let lastBell = 0;
let visitRevision = -1;

const filters = element("filters");
let filterKind = "";

function labelDates() {
  const now = Date.now();
  const today = koreaTime(new Date(now)).day;
  const yesterday = koreaTime(new Date(now - 86400000)).day;
  let previous = "";
  for (const row of visits.children) {
    const { date, kind } = row.dataset;
    row.hidden = Boolean(filterKind && filterKind !== kind);
    if (row.hidden) continue;
    const heading = row.querySelector("h2");
    heading.hidden = previous === date;
    if (!heading.hidden) {
      heading.textContent = date === today ? "오늘" : date === yesterday ? "어제" :
        date.replace(/^(\d+)-(\d+)-(\d+)$/, "$1년 $2월 $3일");
    }
    previous = date;
  }
  element("no-visits").hidden = Boolean(previous);
  element("no-visits").textContent = filterKind ? "해당하는 방문 기록이 없습니다." : "아직 방문 기록이 없습니다.";
}

function filterVisits(kind) {
  filterKind = kind;
  for (const button of filters.children) {
    button.setAttribute("aria-pressed", button.dataset.kind === kind);
  }
  labelDates();
}
for (const button of filters.children) {
  button.addEventListener("click", () => filterVisits(button.dataset.kind));
}
element("all-visits").addEventListener("click", () => {
  filterVisits("");
  selectTab(element("visits-tab"));
});

function showPhoto(visit, title) {
  photo.dataset.id = visit.id;
  element("photo-title").textContent = title;
  element("photo-error").hidden = true;
  enlarged.hidden = false;
  enlarged.src = `/api/visits/${visit.id}/photo`;
  photo.showModal();
  photo.append(doorbells);
}

enlarged.addEventListener("error", () => {
  enlarged.hidden = true;
  element("photo-error").hidden = false;
});
photo.addEventListener("close", () => {
  enlarged.removeAttribute("src");
  bellHeader.prepend(doorbells);
});

function visitRow(visit, recent = false) {
  const row = document.createElement("li");
  row.dataset.id = visit.id;
  row.dataset.status = visit.status;
  const details = document.createElement("div");
  const cause = visit.kind === "MOTION" ? "움직임 감지" : "초인종";
  const time = timeElement(visit.received_at, true);
  const title = `${cause} · ${time.title}`;
  row.dataset.kind = visit.kind;
  row.dataset.date = time.dataset.date;
  if (!recent) row.append(document.createElement("h2"));
  const label = document.createElement("span");
  label.textContent = cause;
  details.append(label, time);
  details.className = "details";
  const content = document.createElement("div");
  content.className = "entry";
  row.append(content);
  content.append(details);
  if (visit.status === "ready") {
    const button = document.createElement("button");
    button.className = "preview";
    button.setAttribute("aria-label", `${title} 사진 보기`);
    const preview = document.createElement("img");
    preview.alt = "";
    preview.loading = "lazy";
    preview.src = `/api/visits/${visit.id}/photo`;
    preview.addEventListener("error", () => {
      preview.hidden = true;
      button.append("사진 다시 보기");
    });
    button.append(preview);
    button.addEventListener("click", () => showPhoto(visit, title));
    content.append(button);
  } else {
    const status = document.createElement("span");
    const placeholder = document.createElement("span");
    placeholder.className = "preview";
    placeholder.setAttribute("aria-hidden", "true");
    placeholder.textContent = visit.status === "pending" ? "···" : "×";
    status.className = "capture";
    status.textContent = visit.status === "pending" ? "촬영 중" : "사진 저장 실패";
    details.append(status);
    content.append(placeholder);
  }
  return row;
}

function showVisits(data, reset = false) {
  // Revisions start over with the server. Each ready event is authoritative.
  if (!reset && data.revision <= visitRevision) return;
  if (data.revision !== undefined) visitRevision = data.revision;
  const existing = new Map(Array.from(visits.children, (row) => [Number(row.dataset.id), row]));
  data.visits.forEach((visit, index) => {
    let row = existing.get(visit.id);
    existing.delete(visit.id);
    if (!row || row.dataset.status !== visit.status) {
      row?.remove();
      row = visitRow(visit);
    }
    if (row !== visits.children[index]) visits.insertBefore(row, visits.children[index] || null);
  });
  existing.forEach((row) => row.remove());
  labelDates();
  const newest = data.visits[0];
  const recent = element("recent");
  element("no-recent").hidden = Boolean(newest);
  element("no-recent").textContent = "아직 방문 기록이 없습니다.";
  const previous = recent.firstElementChild?.dataset;
  if (!newest) recent.replaceChildren();
  else if (previous?.id !== String(newest.id) || previous.status !== newest.status) {
    recent.replaceChildren(visitRow(newest, true));
  }
  if (photo.open && !data.visits.some((visit) => visit.id === Number(photo.dataset.id))) photo.close();

  for (const id of data.doorbells || []) {
    if (id <= lastBell) continue;
    lastBell = id;
    if (photo.open && !photo.contains(doorbells)) photo.append(doorbells);
    const notice = document.createElement("p");
    notice.dataset.id = id;
    bellCount += 1;
    notice.textContent = "초인종이 울렸습니다" + (bellCount > 1 ? ` · ${bellCount}회` : "");
    doorbells.replaceChildren(notice);
    clearTimeout(bellTimer);
    bellTimer = setTimeout(clearBells, 5000);
  }
}

function clearBells() {
  clearTimeout(bellTimer);
  bellCount = 0;
  doorbells.replaceChildren();
}

function recordRow(event) {
  const item = document.createElement("li");
  item.dataset.seq = event.seq;
  const label = document.createElement("span");
  const source = event.source === "KEYPAD" ? "현장 키패드" : "원격";
  label.textContent = `${event.label} · ${stateLabels[event.state]} · ${source}`;
  const time = timeElement(event.received_at);
  item.append(label, time);
  return item;
}

function addHistory(rows, prepend = false) {
  if (!rows.length) return;
  element("no-history").hidden = true;
  const entries = rows.map(recordRow);
  if (prepend) history.prepend(...entries);
  else history.append(...entries);
  firstHistory = firstHistory === null ? rows[0].seq : Math.min(firstHistory, rows[0].seq);
}

older.addEventListener("click", async () => {
  older.disabled = true;
  try {
    const response = await request(`/api/history?before=${firstHistory}&limit=50`);
    if (response.status !== 200) throw new Error("history");
    addHistory(response.data.history, true);
    older.hidden = !response.data.has_more;
    older.textContent = "이전 기록";
  } catch {
    older.textContent = "이전 기록 다시 불러오기";
  } finally {
    older.disabled = false;
  }
});

function connectEvents() {
  if (stream) stream.close();
  online = false;
  lastMessage = performance.now();
  updateControls();
  const source = new EventSource(`/api/events?after=${cursor}`);
  stream = source;
  source.addEventListener("state", (message) => {
    if (stream !== source) return;
    lastMessage = performance.now();
    const event = JSON.parse(message.data);
    if (event.seq <= cursor) return;
    cursor = event.seq;
    if (storageReady) showState(event.serial_status, event.current_state);
    if (event.label) {
      element("no-alerts").hidden = true;
      alerts.append(recordRow(event));
      const notice = document.createElement("p");
      notice.textContent = event.label + " · " + (event.source === "KEYPAD" ? "현장 키패드" : "원격");
      element("changes").replaceChildren(notice);
      setTimeout(() => notice.remove(), 4000);
      if (alerts.childElementCount > 20) alerts.firstElementChild.remove();
      addHistory([event]);
    }
    updateControls();
  });
  source.addEventListener("visits", (message) => {
    if (stream !== source) return;
    lastMessage = performance.now();
    showVisits(JSON.parse(message.data));
  });
  for (const name of ["ready", "heartbeat", "storage"]) {
    source.addEventListener(name, (message) => {
      if (stream !== source) return;
      lastMessage = performance.now();
      const current = JSON.parse(message.data);
      showAvailability(current);
      if (name === "ready") {
        showVisits(current, true);
        online = true;
      }
      updateControls();
    });
  }
  source.onerror = () => {
    if (stream !== source) return;
    online = false;
    updateControls();
  };
}

async function initialize() {
  if (starting || loaded) return;
  starting = true;
  try {
    const response = await request("/api/snapshot");
    if (response.status !== 200) throw new Error("snapshot");
    const initial = response.data;
    cursor = initial.cursor;
    showAvailability(initial);
    addHistory(initial.history);
    showVisits(initial);
    element("no-history").textContent = "아직 변경 기록이 없습니다.";
    older.hidden = initial.history.length < 50;
    loaded = true;
    connectEvents();
  } catch {
    setTimeout(initialize, 2000);
  } finally {
    starting = false;
  }
}

// A command response can overtake the state stream. The snapshot is a lower
// bound only: never skip FIFO history or replace a newer keypad/STATE event.
async function refreshAvailability() {
  if (checkingSnapshot || !online || pending || (!busy && !needsSnapshot)) return;
  checkingSnapshot = true;
  const afterResult = needsSnapshot;
  const source = stream;
  try {
    const { status, data } = await request("/api/snapshot");
    if (status !== 200 || !online || stream !== source || pending || afterResult !== needsSnapshot) return;
    if (data.storage_status !== "ready") {
      showAvailability(data);
      needsSnapshot = true;
      return;
    }
    requiredCursor = Math.max(requiredCursor, data.cursor);
    needsSnapshot = false;
    busy = data.busy;
  } catch {
    // Keep waiting and retry on the next poll, including after reconnect.
  } finally {
    checkingSnapshot = false;
    updateControls();
  }
}

function loadPending() {
  try {
    return JSON.parse(sessionStorage.getItem(sessionKey));
  } catch {
    return null;
  }
}

function savePending(command) {
  pending = command;
  try {
    if (command) sessionStorage.setItem(sessionKey, JSON.stringify(command));
    else sessionStorage.removeItem(sessionKey);
  } catch {
    // Keep the in-memory command when session storage is unavailable.
  }
}

const waitForPoll = () => new Promise((resolve) => setTimeout(resolve, 500));

async function followCommand(command, submit) {
  const result = element("result");
  result.textContent = "Uno 회신 대기 중";
  updateControls();
  while (pending === command) {
    try {
      const response = submit
        ? await request("/api/commands", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(command),
        })
        : await request(`/api/commands/${command.web_id}`);

      if (submit && response.status === 503 && response.data.error === "storage_unavailable") {
        result.textContent = "기록 저장 확인 필요 · 조작 요청을 접수하지 못했습니다";
        savePending(null);
        showAvailability({ storage_status: "unavailable", busy: false });
        updateControls();
        return;
      }
      submit = !submit && response.status === 404;
      if (response.status === 200 && response.data.status !== "pending") {
        const outcome = response.data;
        const messages = {
          success: `마지막 조작 성공 · ${stateLabels[outcome.state]}${outcome.effect === "UNCHANGED" ? " 상태 유지" : ""}`,
          rejected: `Uno가 요청을 거부했습니다 (${outcome.error})`,
          unknown: "결과 확인 불가 (시리얼 연결 확인 필요)",
          busy: "다른 요청 처리 중",
        };
        result.textContent = messages[outcome.status];
        if (outcome.status === "busy") busy = true;
        else needsSnapshot = true;
        savePending(null);
        updateControls();
        refreshAvailability();
        return;
      }
      if ([400, 403, 409, 415].includes(response.status)) {
        result.textContent = "조작 요청을 접수하지 못했습니다";
        savePending(null);
        updateControls();
        return;
      }
      result.textContent = response.data.error === "storage_unavailable"
        ? "기록 저장 확인 중 · 조작 결과 조회 대기"
        : "Uno 회신 대기 중";
    } catch {
      submit = false;
      result.textContent = "Pi 연결 확인 중 · 조작 결과 조회 대기";
    }
    await waitForPoll();
  }
}

const slide = element("slide");
const thumb = element("thumb");
const confirmation = element("confirm");
let drag = null;

function cancelGesture() {
  if (drag) {
    drag = null;
    thumb.style.removeProperty("transform");
    slide.classList.remove("dragging");
  }
  if (confirmation.open) confirmation.close();
}

function sendCommand(target) {
  if (element("home").hidden || element("lock").disabled || pending) return;
  const command = { web_id: crypto.randomUUID(), target };
  savePending(command);
  followCommand(command, true);
}

element("lock").addEventListener("click", () => sendCommand("LOCKED"));
element("unlock").addEventListener("click", () => {
  cancelGesture();
  confirmation.showModal();
  confirmation.append(doorbells);
});
confirmation.addEventListener("close", () => bellHeader.prepend(doorbells));
element("approve").addEventListener("click", () => {
  if (!confirmation.open) return;
  confirmation.close();
  sendCommand("UNLOCKED");
});

thumb.addEventListener("pointerdown", (event) => {
  if (!event.isPrimary || event.button !== 0 || element("unlock").disabled || drag) return;
  const track = slide.getBoundingClientRect();
  const knob = thumb.getBoundingClientRect();
  const distance = track.width - knob.width - 2 * (knob.left - track.left);
  if (distance <= 0) return;
  drag = { id: event.pointerId, x: event.clientX, distance, track };
  thumb.setPointerCapture(event.pointerId);
  slide.classList.add("dragging");
});

function progress(event) {
  const { track, x, distance } = drag;
  if (event.clientY < track.top || event.clientY > track.bottom ||
      event.clientX < track.left || event.clientX > track.right) {
    cancelGesture();
    return 0;
  }
  // Allow one CSS pixel for pointer coordinate rounding at the stop.
  const offset = event.clientX - x;
  return offset >= distance - 1 ? 1 : Math.max(0, offset / distance);
}

thumb.addEventListener("pointermove", (event) => {
  if (drag?.id !== event.pointerId) return;
  const fraction = progress(event);
  if (drag) thumb.style.transform = `translateX(${fraction * drag.distance}px)`;
});
thumb.addEventListener("pointerup", (event) => {
  if (drag?.id !== event.pointerId) return;
  const complete = progress(event) === 1;
  cancelGesture();
  if (complete) sendCommand("UNLOCKED");
});
for (const name of ["pointercancel", "lostpointercapture"]) {
  thumb.addEventListener(name, (event) => {
    if (drag?.id === event.pointerId) cancelGesture();
  });
}
window.addEventListener("blur", cancelGesture);
window.addEventListener("resize", () => { if (drag) cancelGesture(); });
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") cancelGesture();
});

function hideVideo() {
  videoRevision = null;
  image.removeAttribute("src");
  image.hidden = true;
  element("video-placeholder").hidden = false;
  element("live").hidden = true;
  showConnection();
}

image.addEventListener("error", () => { if (videoRevision !== null) hideVideo(); });
image.addEventListener("load", () => {
  if (videoRevision === null) return;
  image.hidden = false;
  element("video-placeholder").hidden = true;
  element("live").hidden = false;
  showConnection();
});

async function checkCamera() {
  if (checkingVideo) return;
  checkingVideo = true;
  try {
    const response = await request("/api/camera");
    if (response.status !== 200 || response.data.status !== "ready") {
      hideVideo();
    } else if (videoRevision !== response.data.stream_revision) {
      hideVideo();
      videoRevision = response.data.stream_revision;
      image.src = `/camera.mjpg?revision=${videoRevision}`;
    }
  } catch {
    hideVideo();
  } finally {
    checkingVideo = false;
  }
}

function checkEvents() {
  if (loaded && performance.now() - lastMessage > 20000) connectEvents();
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) return cancelGesture();
  if (loaded) labelDates();
  checkCamera();
  if (loaded && (!stream || stream.readyState !== EventSource.OPEN)) connectEvents();
  else checkEvents();
});

window.addEventListener("pagehide", () => {
  cancelGesture();
  stream?.close();
  stream = null;
  clearBells();
  hideVideo();
});
window.addEventListener("pageshow", (event) => {
  if (event.persisted) {
    checkCamera();
    if (loaded) connectEvents();
  }
});

initialize();
checkCamera();
if (pending) followCommand(pending, false);
setInterval(() => { if (loaded) labelDates(); }, 60000);
setInterval(checkCamera, 2000);
setInterval(checkEvents, 1000);
setInterval(refreshAvailability, 500);
