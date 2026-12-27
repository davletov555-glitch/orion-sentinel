(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const state = {
    csrf: "", username: "", mode: "safe", conversation: null, conversations: [],
    socket: null, socketReady: false, attachments: [], currentStep: null,
    terminal: null, terminalFit: null, terminalSocket: null, terminalBuffer: "",
    currentFile: null, currentDirectory: "/opt", monitorTimer: null, jobs: new Map(), activeTab: "chat"
  };

  function toast(text, error = false) {
    const element = $("toast");
    element.textContent = text;
    element.classList.remove("hidden");
    element.style.borderColor = error ? "#9f1239" : "#0e7490";
    element.style.background = error ? "#4c0519" : "#164e63";
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => element.classList.add("hidden"), 6000);
  }

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (state.csrf && options.method && options.method !== "GET") headers.set("X-CSRF-Token", state.csrf);
    if (options.json !== undefined) {
      headers.set("Content-Type", "application/json");
      options.body = JSON.stringify(options.json);
    }
    const response = await fetch(path, { ...options, headers, credentials: "same-origin" });
    if (response.status === 401 && path !== "/api/auth/login") {
      showLogin();
      throw new Error("Сессия истекла");
    }
    const type = response.headers.get("content-type") || "";
    const data = type.includes("application/json") ? await response.json() : await response.text();
    if (!response.ok) throw new Error(data.detail || data.error || `HTTP ${response.status}`);
    return data;
  }

  function showLogin() {
    state.socketReady = false;
    if (state.socket) state.socket.close();
    if (state.terminalSocket) state.terminalSocket.close();
    clearInterval(state.monitorTimer);
    $("app-view").classList.add("hidden");
    $("login-view").classList.remove("hidden");
  }

  async function showApp(session) {
    state.csrf = session.csrf;
    state.username = session.username;
    $("username").textContent = session.username;
    $("login-view").classList.add("hidden");
    $("app-view").classList.remove("hidden");
    await Promise.all([loadConversations(), loadKeys(), loadJobs()]);
    connectChat();
    if (!state.conversation) await newChat();
    state.monitorTimer = setInterval(() => {
      if (state.activeTab === "monitor") loadMonitor();
      loadJobs();
    }, 5000);
  }

  $("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    $("login-error").textContent = "";
    try {
      const session = await api("/api/auth/login", { method: "POST", json: { username: $("login-username").value, password: $("login-password").value } });
      $("login-password").value = "";
      await showApp(session);
    } catch (error) { $("login-error").textContent = error.message; }
  });

  $("logout").addEventListener("click", async () => {
    try { await api("/api/auth/logout", { method: "POST" }); } catch (_) {}
    showLogin();
  });

  async function loadKeys() {
    const keys = await api("/api/keys");
    for (const name of ["mistral", "gemini"]) {
      const item = keys[name] || { status: "ERROR", detail: "No status" };
      const element = $(`key-${name}`);
      const label = name === "mistral" ? "Mistral" : "Gemini";
      element.textContent = `${label}: ${item.status}`;
      element.title = item.detail || "";
      element.className = `badge ${item.status === "OK" ? "ok" : item.status === "NOT_CONFIGURED" ? "" : "error"}`;
    }
  }

  $("check-keys").addEventListener("click", async () => {
    try { await api("/api/keys/check", { method: "POST" }); await loadKeys(); toast("Проверка ключей завершена"); }
    catch (error) { toast(error.message, true); }
  });

  $("mode-toggle").addEventListener("click", () => {
    if (state.mode === "safe") {
      if (!confirm("Autonomous Mode разрешит агенту изменять файлы и систему без подтверждения каждого действия. Permanent blacklist останется активным. Продолжить?")) return;
      state.mode = "autonomous";
    } else state.mode = "safe";
    updateMode();
  });

  function updateMode() {
    const button = $("mode-toggle");
    button.textContent = state.mode === "safe" ? "Safe Mode" : "Autonomous Mode";
    button.className = `button ${state.mode === "safe" ? "safe" : "autonomous"}`;
  }

  document.querySelectorAll(".tab").forEach((button) => button.addEventListener("click", () => switchTab(button.dataset.tab)));
  function switchTab(name) {
    state.activeTab = name;
    document.querySelectorAll(".tab").forEach((button) => button.classList.toggle("active", button.dataset.tab === name));
    document.querySelectorAll(".tab-panel").forEach((panel) => panel.classList.toggle("hidden", panel.id !== `tab-${name}`));
    if (name === "terminal" && !state.terminalSocket) connectTerminal();
    if (name === "monitor") loadMonitor();
    if (name === "files") loadDirectory(state.currentDirectory);
  }

  async function loadConversations() {
    state.conversations = await api("/api/conversations");
    const list = $("conversation-list");
    list.replaceChildren();
    for (const conversation of state.conversations) {
      const button = document.createElement("button");
      button.className = `file-entry ${state.conversation === conversation.id ? "bg-slate-800" : ""}`;
      button.textContent = conversation.title || conversation.id;
      button.title = `${conversation.model} · ${conversation.mode}`;
      button.addEventListener("click", () => selectConversation(conversation.id));
      list.appendChild(button);
    }
  }

  async function newChat() {
    const conversation = await api("/api/conversations", { method: "POST", json: { title: "Новый чат", model: $("model-select").value, mode: state.mode } });
    state.conversation = conversation.id;
    $("messages").replaceChildren();
    await loadConversations();
  }

  $("new-chat").addEventListener("click", () => newChat().catch((error) => toast(error.message, true)));

  async function selectConversation(id) {
    state.conversation = id;
    const messages = await api(`/api/conversations/${id}/messages`);
    $("messages").replaceChildren();
    for (const message of messages) renderHistoryMessage(message);
    await loadConversations();
    scrollMessages();
  }

  $("clear-chat").addEventListener("click", async () => {
    if (!state.conversation || !confirm("Удалить текущий чат и его историю?")) return;
    try {
      await api(`/api/conversations/${state.conversation}`, { method: "DELETE" });
      state.conversation = null;
      await loadConversations();
      await newChat();
    } catch (error) { toast(error.message, true); }
  });

  function scrollMessages() { $("messages").scrollTop = $("messages").scrollHeight; }

  function markdown(text) {
    const raw = marked.parse(text || "", { breaks: true, gfm: true });
    const clean = DOMPurify.sanitize(raw, { USE_PROFILES: { html: true } });
    const element = document.createElement("div");
    element.className = "markdown";
    element.innerHTML = clean;
    element.querySelectorAll("pre code").forEach((block) => {
      try { hljs.highlightElement(block); } catch (_) {}
    });
    return element;
  }

  function renderHistoryMessage(message) {
    if (message.role === "user") {
      const element = document.createElement("div");
      element.className = "message-user";
      element.textContent = message.content;
      $("messages").appendChild(element);
    } else if (message.role === "assistant") {
      const element = document.createElement("div");
      element.className = "message-assistant";
      element.appendChild(markdown(message.content || "*(ответ без текста)*"));
      for (const call of message.tool_calls || []) appendToolCall(call, message.id);
      $("messages").appendChild(element);
    } else if (message.role === "tool") {
      try {
        const data = JSON.parse(message.content);
        appendToolResult({ call_id: data.tool_call_id, name: data.name, result: JSON.parse(data.result) });
      } catch (_) {}
    }
  }

  function appendToolCall(call, key) {
    const details = document.createElement("details");
    details.className = "message-tool rounded-lg border border-slate-800 bg-slate-950 p-3";
    details.dataset.callId = call.id || key || "";
    const summary = document.createElement("summary");
    summary.className = "cursor-pointer text-cyan-300";
    summary.textContent = `Инструмент: ${call.name || "unknown"}`;
    const pre = document.createElement("pre");
    pre.className = "mt-2 overflow-auto whitespace-pre-wrap text-slate-400";
    pre.textContent = JSON.stringify(call.arguments || {}, null, 2);
    details.append(summary, pre);
    $("messages").appendChild(details);
    return details;
  }

  function appendToolResult(event) {
    let details = [...document.querySelectorAll("details[data-call-id]")].find((item) => item.dataset.callId === event.call_id);
    if (!details) details = appendToolCall({ id: event.call_id, name: event.name, arguments: event.arguments }, event.call_id);
    details.open = true;
    let output = details.querySelector(".tool-output");
    if (!output) {
      output = document.createElement("pre");
      output.className = "tool-output mt-2 max-h-80 overflow-auto whitespace-pre-wrap rounded bg-black p-2 text-slate-300";
      details.appendChild(output);
    }
    output.textContent = typeof event.result === "string" ? event.result : JSON.stringify(event.result, null, 2);
    scrollMessages();
  }

  function connectChat() {
    if (state.socket) state.socket.close();
    const protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${protocol}//${location.host}/ws/chat`);
    state.socket = socket;
    socket.addEventListener("open", () => socket.send(JSON.stringify({ type: "auth", csrf: state.csrf })));
    socket.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      handleChatEvent(message).catch((error) => toast(error.message, true));
    });
    socket.addEventListener("close", () => {
      state.socketReady = false;
      $("chat-status").textContent = "WebSocket отключён";
      if (!$("app-view").classList.contains("hidden")) setTimeout(connectChat, 2500);
    });
    socket.addEventListener("error", () => { $("chat-status").textContent = "Ошибка WebSocket"; });
  }

  async function handleChatEvent(message) {
    if (message.type === "ready") {
      state.socketReady = true;
      $("chat-status").textContent = "WebSocket готов";
    } else if (message.type === "step") {
      state.currentStep = message.step;
      const element = document.createElement("div");
      element.className = "message-assistant";
      element.dataset.step = message.step;
      element.appendChild(markdown(""));
      const status = document.createElement("div");
      status.className = "mb-2 text-xs text-cyan-400 step-status";
      status.textContent = `Шаг ${message.step} · ${message.provider}/${message.model}`;
      element.prepend(status);
      $("messages").appendChild(element);
      scrollMessages();
    } else if (message.type === "delta") {
      const element = document.querySelector(`.message-assistant[data-step="${message.step}"]`);
      if (element) {
        const target = element.querySelector(".markdown");
        target.dataset.raw = (target.dataset.raw || "") + message.text;
        const updated = markdown(target.dataset.raw);
        target.replaceWith(updated);
        updated.dataset.raw = target.dataset.raw;
        scrollMessages();
      }
    } else if (message.type === "tool_call") {
      appendToolCall(message.call, message.call.id);
    } else if (message.type === "tool_result") {
      appendToolResult(message);
    } else if (message.type === "confirmation") {
      showConfirmation(message);
    } else if (message.type === "done") {
      $("chat-status").textContent = `Готово · ${message.provider}/${message.model}`;
      state.currentStep = null;
      await loadConversations();
    } else if (message.type === "error") {
      toast(message.error, true);
      const element = document.createElement("div");
      element.className = "message-assistant border-rose-900 text-rose-300";
      element.textContent = message.error;
      $("messages").appendChild(element);
      $("chat-status").textContent = "Ошибка";
    }
  }

  function showConfirmation(message) {
    const element = document.createElement("div");
    element.className = "confirmation";
    const text = document.createElement("div");
    text.className = "mb-2 text-sm";
    text.textContent = `${message.tool}: ${message.reason}`;
    const pre = document.createElement("pre");
    pre.className = "mb-3 max-h-40 overflow-auto whitespace-pre-wrap text-xs text-amber-200";
    pre.textContent = JSON.stringify(message.arguments, null, 2);
    const allow = document.createElement("button");
    allow.className = "button primary mr-2";
    allow.textContent = "Разрешить";
    const deny = document.createElement("button");
    deny.className = "button danger";
    deny.textContent = "Отклонить";
    const respond = (approved) => {
      state.socket.send(JSON.stringify({ type: "confirmation", id: message.id, approved }));
      element.remove();
    };
    allow.addEventListener("click", () => respond(true));
    deny.addEventListener("click", () => respond(false));
    element.append(text, pre, allow, deny);
    $("confirmations").appendChild(element);
  }

  function attachmentPayload() {
    const payload = state.attachments;
    state.attachments = [];
    renderAttachments();
    return payload;
  }

  function sendChat() {
    const input = $("chat-input");
    const text = input.value.trim();
    if ((!text && !state.attachments.length) || !state.conversation) return toast("Введите задачу или прикрепите файл", true);
    if (!state.socketReady) return toast("WebSocket ещё не готов", true);
    const payload = {
      type: "chat", conversation_id: state.conversation, text,
      model: $("model-select").value, mode: state.mode,
      ack_autonomous: state.mode === "autonomous", attachments: attachmentPayload()
    };
    const element = document.createElement("div");
    element.className = "message-user";
    element.textContent = text + (payload.attachments.length ? `\n[файлы: ${payload.attachments.map((item) => item.name).join(", ")}]` : "");
    $("messages").appendChild(element);
    state.socket.send(JSON.stringify(payload));
    input.value = "";
    $("chat-status").textContent = "Агент выполняет задачу…";
    scrollMessages();
  }

  $("send-chat").addEventListener("click", sendChat);
  $("chat-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); sendChat(); }
  });

  $("chat-file").addEventListener("change", async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    const body = new FormData();
    body.append("file", file);
    try {
      const attachment = await api("/api/uploads", { method: "POST", body });
      state.attachments.push(attachment);
      renderAttachments();
    } catch (error) { toast(error.message, true); }
    event.target.value = "";
  });

  function renderAttachments() {
    const list = $("attachment-list");
    list.replaceChildren();
    state.attachments.forEach((attachment, index) => {
      const button = document.createElement("button");
      button.className = "badge";
      button.textContent = `× ${attachment.name}`;
      button.addEventListener("click", () => { state.attachments.splice(index, 1); renderAttachments(); });
      list.appendChild(button);
    });
  }

  $("background-job").addEventListener("click", async () => {
    const prompt = $("chat-input").value.trim();
    if (!prompt) return toast("Введите задачу для фонового выполнения", true);
    try {
      const job = await api("/api/jobs", { method: "POST", json: {
        conversation_id: state.conversation, prompt, model: $("model-select").value,
        mode: state.mode, ack_autonomous: state.mode === "autonomous"
      } });
      $("chat-input").value = "";
      toast(`Фоновая задача ${job.job_id.slice(0, 8)} запущена`);
      await loadJobs();
    } catch (error) { toast(error.message, true); }
  });

  async function loadJobs() {
    try {
      const jobs = await api("/api/jobs");
      const list = $("job-list");
      list.replaceChildren();
      for (const job of jobs.slice(0, 15)) {
        const previous = state.jobs.get(job.id);
        if (previous === "running" && job.status !== "running") toast(`Фоновая задача ${job.id.slice(0, 8)}: ${job.status}`);
        state.jobs.set(job.id, job.status);
        const button = document.createElement("button");
        button.className = "file-entry";
        button.textContent = `${job.id.slice(0, 8)} · ${job.status}`;
        button.title = job.error || job.prompt;
        button.addEventListener("click", async () => {
          const log = await api(`/api/jobs/${job.id}/log`);
          toast(log.events.length ? `Событий в логе: ${log.events.length}. Полный лог: /opt/ai_center/data/jobs/${job.id}.log` : "Лог пока пуст");
        });
        list.appendChild(button);
      }
    } catch (_) {}
  }

  function connectTerminal() {
    if (!window.Terminal) return toast("xterm.js не загрузился", true);
    if (!state.terminal) {
      state.terminal = new Terminal({ cursorBlink: true, fontSize: 13, theme: { background: "#000000", foreground: "#d1fae5" } });
      state.terminalFit = new FitAddon.FitAddon();
      state.terminal.loadAddon(state.terminalFit);
      state.terminal.open($("terminal"));
      state.terminal.onData((data) => {
        if (state.terminalSocket?.readyState === WebSocket.OPEN) state.terminalSocket.send(JSON.stringify({ type: "input", data }));
      });
      window.addEventListener("resize", () => {
        state.terminalFit.fit();
        sendTerminalResize();
      });
    }
    if (state.terminalSocket) state.terminalSocket.close();
    const protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${protocol}//${location.host}/ws/terminal`);
    socket.binaryType = "arraybuffer";
    state.terminalSocket = socket;
    socket.addEventListener("open", () => {
      socket.send(JSON.stringify({ type: "auth", csrf: state.csrf }));
      state.terminalFit.fit();
      sendTerminalResize();
    });
    socket.addEventListener("message", (event) => {
      if (typeof event.data === "string") return;
      const text = new TextDecoder().decode(event.data);
      state.terminalBuffer = (state.terminalBuffer + text).slice(-100000);
      state.terminal.write(new Uint8Array(event.data));
    });
    socket.addEventListener("close", () => { state.terminalSocket = null; });
  }

  function sendTerminalResize() {
    if (state.terminalSocket?.readyState === WebSocket.OPEN && state.terminal) {
      state.terminalSocket.send(JSON.stringify({ type: "resize", cols: state.terminal.cols, rows: state.terminal.rows }));
    }
  }

  $("terminal-reconnect").addEventListener("click", connectTerminal);
  $("terminal-to-chat").addEventListener("click", () => {
    if (!state.terminalBuffer) return toast("Вывод терминала пока пуст", true);
    switchTab("chat");
    $("chat-input").value = `Разбери вывод терминала и предложи диагностику/исправление:\n\`\`\`text\n${state.terminalBuffer.slice(-20000)}\n\`\`\``;
    $("chat-input").focus();
  });

  document.querySelectorAll(".file-root").forEach((button) => button.addEventListener("click", () => loadDirectory(button.dataset.path)));
  $("file-open").addEventListener("click", () => loadDirectory($("file-path").value));

  async function loadDirectory(path) {
    try {
      const result = await api(`/api/files/list?path=${encodeURIComponent(path)}`);
      if (result.error) throw new Error(result.error);
      state.currentDirectory = result.path;
      $("file-path").value = result.path;
      const tree = $("file-tree");
      tree.replaceChildren();
      if (result.path !== "/") {
        const parent = document.createElement("button");
        parent.className = "file-entry directory";
        parent.textContent = "..";
        parent.addEventListener("click", () => loadDirectory(new URL(`file://${result.path}`).pathname.split("/").slice(0, -1).join("/") || "/"));
        tree.appendChild(parent);
      }
      for (const entry of result.entries || []) {
        const button = document.createElement("button");
        button.className = `file-entry ${entry.is_dir ? "directory" : ""}`;
        button.textContent = `${entry.is_dir ? "📁" : "📄"} ${entry.name}`;
        button.addEventListener("click", () => entry.is_dir ? loadDirectory(entry.path) : openFile(entry.path));
        tree.appendChild(button);
      }
    } catch (error) { toast(error.message, true); }
  }

  async function openFile(path) {
    try {
      const file = await api(`/api/files/content?path=${encodeURIComponent(path)}`);
      state.currentFile = file.path;
      $("file-name").textContent = file.path;
      $("file-editor").value = file.content;
    } catch (error) { toast(error.message, true); }
  }

  $("file-save").addEventListener("click", async () => {
    if (!state.currentFile) return toast("Сначала откройте файл", true);
    try {
      await api("/api/files/content", { method: "PUT", json: { path: state.currentFile, content: $("file-editor").value } });
      toast("Файл сохранён");
    } catch (error) { toast(error.message, true); }
  });

  $("file-download").addEventListener("click", () => {
    if (state.currentFile) location.href = `/api/files/download?path=${encodeURIComponent(state.currentFile)}`;
  });

  $("file-upload").addEventListener("change", async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    const body = new FormData();
    body.append("directory", state.currentDirectory);
    body.append("file", file);
    try { await api("/api/files/upload", { method: "POST", body }); await loadDirectory(state.currentDirectory); toast("Файл загружен"); }
    catch (error) { toast(error.message, true); }
    event.target.value = "";
  });

  $("file-to-agent").addEventListener("click", () => {
    if (!state.currentFile) return toast("Сначала откройте файл", true);
    state.attachments.push({ name: state.currentFile.split("/").pop(), path: state.currentFile });
    renderAttachments();
    switchTab("chat");
    toast("Файл прикреплён к следующему сообщению");
  });

  function metric(title, value, percent = null, detail = "") {
    return `<div class="metric"><div class="text-xs uppercase text-slate-500">${escapeHtml(title)}</div><div class="metric-value">${escapeHtml(value)}</div>${percent === null ? "" : `<div class="progress mt-3"><div style="width:${Math.max(0, Math.min(100, percent))}%"></div></div>`}<div class="mt-2 text-xs text-slate-500">${escapeHtml(detail)}</div></div>`;
  }

  function bytes(value) {
    if (!Number.isFinite(value)) return "—";
    const units = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
    let index = 0;
    while (value >= 1024 && index < units.length - 1) { value /= 1024; index++; }
    return `${value.toFixed(index ? 1 : 0)} ${units[index]}`;
  }

  async function loadMonitor() {
    try {
      const data = await api("/api/monitor");
      const memoryPercent = data.memory.total ? 100 * data.memory.used / data.memory.total : 0;
      const diskPercent = data.disk.total ? 100 * data.disk.used / data.disk.total : 0;
      $("monitor-cards").innerHTML = [
        metric("CPU", `${data.cpu_percent}%`, data.cpu_percent, `Load average: ${data.loadavg.join(" · ")}`),
        metric("RAM", bytes(data.memory.used), memoryPercent, `Доступно ${bytes(data.memory.available)} из ${bytes(data.memory.total)}`),
        metric("Диск", bytes(data.disk.free), diskPercent, `Свободно из ${bytes(data.disk.total)}`),
        metric("Google Drive", data.gdrive.mounted ? "Смонтирован" : "Не смонтирован", null, data.gdrive.mount)
      ].join("");
      const services = $("service-list");
      services.replaceChildren();
      for (const service of data.services) {
        const row = document.createElement("tr");
        row.className = "border-t border-slate-800";
        for (const value of [service.name, service.active, service.sub, service.description]) {
          const cell = document.createElement("td");
          cell.className = "p-2";
          cell.textContent = value;
          row.appendChild(cell);
        }
        const action = document.createElement("td");
        const button = document.createElement("button");
        button.className = "button subtle";
        button.textContent = "Логи";
        button.addEventListener("click", () => showServiceLogs(service.name));
        action.appendChild(button);
        row.appendChild(action);
        services.appendChild(row);
      }
      await loadKeys();
    } catch (error) { toast(error.message, true); }
  }

  $("monitor-refresh").addEventListener("click", loadMonitor);
  $("gdrive-sync").addEventListener("click", async () => {
    if (!confirm("Запустить не разрушающую синхронизацию rclone copy с Google Drive?")) return;
    try {
      const result = await api("/api/gdrive/sync", { method: "POST", json: { path: "/", confirmed: true } });
      toast(result.error || `Синхронизация завершена, exit code ${result.exit_code}`);
      await loadMonitor();
    } catch (error) { toast(error.message, true); }
  });

  async function showServiceLogs(service) {
    try {
      const result = await api(`/api/services/${encodeURIComponent(service)}/logs`);
      const logs = $("service-logs");
      logs.classList.remove("hidden");
      logs.textContent = `${service}\n\n${result.stdout || ""}${result.stderr || ""}`;
    } catch (error) { toast(error.message, true); }
  }

  api("/api/auth/session").then(showApp).catch(() => showLogin());
})();
