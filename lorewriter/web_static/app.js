"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const STORAGE_KEY = "lorewriterJob";
  const POLL_DELAY = 300;
  const STREAM_LIMIT = 60000;
  const VIEW_PATHS = { extract: "/extract", library: "/library", chat: "/chat" };
  const mobileChat = window.matchMedia("(max-width: 790px)");
  const state = {
    ready: false,
    extractWorking: false,
    extraction: null,
    chatWorking: false,
    chatJob: null,
    chatSession: null,
    playable: [],
    historyLoading: false,
    historyRequest: 0,
    historyPath: "",
    historySessions: [],
    fileCache: null,
    library: null,
    libraryLoading: false,
    libraryRequest: 0,
    libraryLimit: 40,
    downloads: new Set(),
  };

  function text(value) {
    return value === null || value === undefined ? "" : String(value);
  }

  function number(value) {
    return Number(value || 0).toLocaleString("zh-CN");
  }

  function showError(id, error) {
    const element = $(id);
    element.textContent = error instanceof Error ? error.message : text(error);
    element.hidden = !element.textContent;
  }

  function status(id, label, kind = "") {
    const element = $(id);
    element.textContent = label;
    element.dataset.state = kind;
  }

  async function request(path, { method = "GET", body, timeout = 90000 } = {}) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), timeout);
    try {
      return await fetch(path, {
        method,
        headers: body === undefined ? { Accept: "application/json" } : { "Content-Type": "application/json", Accept: "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
        credentials: "same-origin",
        cache: "no-store",
      });
    } catch (error) {
      if (error.name === "AbortError") throw new Error("连接超时。请求可能已到达服务器；请检查任务状态，不要反复提交。");
      throw new Error("无法连接本地服务。请确认 Lorewriter 服务仍在运行，再重新连接。");
    } finally {
      window.clearTimeout(timer);
    }
  }

  async function responseError(response) {
    let payload;
    try { payload = await response.json(); } catch (_) { /* An HTML error is not safe or useful feedback. */ }
    const error = new Error(payload && typeof payload.error === "string" ? payload.error : `服务请求失败（HTTP ${response.status}）。`);
    error.status = response.status;
    return error;
  }

  async function api(path, options) {
    const response = await request(path, options);
    if (!response.ok) throw await responseError(response);
    try { return await response.json(); } catch (_) { throw new Error("服务未返回有效的 JSON 数据，请检查本地服务。"); }
  }

  function extractBusy() { return state.extractWorking || Boolean(state.extraction); }
  function chatBusy() { return state.chatWorking || Boolean(state.chatJob); }

  function updateControls() {
    const notReady = !state.ready;
    const extracting = extractBusy();
    const chatting = chatBusy();
    $("connection-fields").disabled = notReady || extracting || chatting;
    $("extract-fields").disabled = notReady || extracting;
    $("extract-start").disabled = notReady || extracting;
    $("extract-cancel").disabled = !state.extraction || state.extraction.cancelPending || state.extraction.cancelRequested;
    $("extract-reconnect").hidden = !state.extraction?.paused;
    $("novel-clear-file").hidden = !$("novel-file").files.length;
    $("chat-library-fields").disabled = notReady || chatting;
    $("chat-history-fields").disabled = notReady || chatting || state.historyLoading;
    $("chat-history-refresh").textContent = state.historyLoading ? "读取中…" : "刷新";
    for (const button of $("chat-history-list").querySelectorAll("button")) {
      button.disabled = notReady || chatting || state.historyLoading || state.historyPath !== $("chat-lore-dir").value.trim();
      button.setAttribute("aria-current", String(button.dataset.sessionId === state.chatSession?.sessionId));
    }
    $("chat-options").disabled = notReady || chatting;
    $("chat-new").disabled = notReady || chatting || !state.chatSession;
    $("chat-message").disabled = notReady || chatting || !state.chatSession;
    const mode = $("chat-mode").value;
    const writingMode = mode === "continuation" || mode === "rewrite";
    const writingPrefix = writingMode && Boolean($("continuation-context").value.trim());
    const validWritingTask = writingPrefix && $("continuation-context").value.length <= 28000 && Number($("continuation-words").value) >= 100 && Number($("continuation-words").value) <= 10000;
    $("chat-send").disabled = notReady || chatting || !state.chatSession || (!$("chat-message").value.trim() && !validWritingTask) || (mode === "cosplay" && !$("chat-character").value);
    $("chat-cancel").disabled = !state.chatJob || state.chatJob.cancelPending || state.chatJob.cancelRequested;
    $("chat-reconnect").hidden = !state.chatJob?.paused;
    $("library-dir").disabled = notReady || state.libraryLoading;
    $("library-load").disabled = notReady || state.libraryLoading;
    $("library-load").textContent = state.libraryLoading ? "正在读取…" : "读取已有资料";
    $("library-search").disabled = !state.library;
    $("library-kind").disabled = !state.library;
    $("library-to-chat").disabled = notReady || !state.library || state.libraryLoading || chatting;
    for (const kind of ["worldbook", "characters", "progress"]) {
      const link = $(`download-${kind}`);
      link.setAttribute("aria-disabled", String(!state.library || state.downloads.has(kind)));
      link.setAttribute("aria-busy", String(state.downloads.has(kind)));
      link.tabIndex = state.library && !state.downloads.has(kind) ? 0 : -1;
    }
    $("extract-panel").setAttribute("aria-busy", String(extracting));
    $("chat-panel").setAttribute("aria-busy", String(chatting));
  }

  function setView(view, { focus = false, historyMode = "push" } = {}) {
    if (!Object.hasOwn(VIEW_PATHS, view)) return;
    for (const dialog of [$("chat-settings"), $("chat-sessions-dialog")]) {
      if (dialog.open) dialog.close();
    }
    for (const name of Object.keys(VIEW_PATHS)) {
      const link = $(`nav-${name}`);
      if (name === view) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    $("extract-panel").hidden = view !== "extract";
    $("chat-panel").hidden = view !== "chat";
    $("library-section").hidden = view !== "library";
    $("settings-sidebar").hidden = view !== "extract";
    if (view === "chat") $("chat-connection").append($("connection-card"));
    else $("settings-sidebar").prepend($("connection-card"));
    document.body.dataset.view = view;
    document.title = `${{ extract: "整理小说", library: "资料库", chat: "聊天室" }[view]} · Lorewriter`;
    if (historyMode !== "none" && location.pathname !== VIEW_PATHS[view]) {
      window.history[historyMode === "replace" ? "replaceState" : "pushState"](null, "", VIEW_PATHS[view]);
    }
    if (focus) $("workspace").focus({ preventScroll: true });
    if (view !== "chat") window.scrollTo(0, 0);
    if (view === "library" && state.ready && !state.library && !state.libraryLoading) loadLibrary($("library-dir").value).catch(() => {});
  }

  function placeSessionSidebar() {
    const dialog = $("chat-sessions-dialog");
    if (dialog.open) dialog.close();
    if (mobileChat.matches) dialog.append($("chat-sessions"));
    else document.querySelector(".chat-room").prepend($("chat-sessions"));
  }

  function openSessions() {
    if (mobileChat.matches) $("chat-sessions-dialog").showModal();
    $("chat-lore-dir").focus();
  }

  function updateModes() {
    const roleplay = $("extract-mode").value === "roleplay";
    $("extract-roleplay-field").hidden = !roleplay;
    $("extract-roleplay-character").required = roleplay;
    const mode = $("chat-mode").value;
    const cosplay = mode === "cosplay";
    $("chat-character-field").hidden = !cosplay;
    $("chat-character").required = cosplay;
    $("continuation-editor").hidden = cosplay;
    $("chat-character-hint").textContent = state.playable.length ? "仅列出资料中标记为可扮演的角色。" : "当前没有可扮演角色。请载入含可扮演人物的资料，或切换写作方式。";
    updateContinuationNote();
    updateControls();
  }

  function updateSummaryStatus() {
    const session = state.chatSession;
    if (!session) {
      $("chat-summary-status").textContent = "载入会话后显示最近一次 API token 用量；未提供 usage 时不会估算。";
      return;
    }
    const details = [];
    if (session.summaryInProgress) details.push("正在累计较早对话的摘要…");
    if (!session.hasMessages) {
      details.push("尚无成功回复的 API token 用量。");
    } else if (Number.isInteger(session.lastTotalTokens) && session.lastTotalTokens >= 0) {
      details.push(`最近成功回复的 API total_tokens：${number(session.lastTotalTokens)}。`);
    } else {
      details.push("最近成功回复未提供 total_tokens；不会估算。");
    }
    if (Number.isInteger(session.summarizedMessages) && session.summarizedMessages > 0) {
      details.push(`已纳入累计摘要的历史消息：${number(session.summarizedMessages)} 条。`);
    }
    $("chat-summary-status").textContent = details.join(" ");
  }

  function summarySettings() {
    const fields = [
      ["chat-summary-token-threshold", "摘要 token 阈值", 10000000],
      ["chat-summary-keep-turns", "保留完整轮数", 1000],
    ];
    const values = [];
    for (const [id, label, maximum] of fields) {
      const input = $(id);
      const raw = input.value.trim();
      const value = Number(raw);
      if (!raw || !input.checkValidity() || !Number.isSafeInteger(value) || value < 0 || value > maximum) {
        focusField(input);
        throw new Error(`${label}须为 0 到 ${number(maximum)} 之间的整数。`);
      }
      values.push(value);
    }
    return { summary_token_threshold: values[0], summary_keep_turns: values[1] };
  }

  function continuationContext() {
    const source = $("continuation-context").value.trim();
    const scope = $("continuation-scope").value;
    if (!source) return "";
    if (scope === "sentence") {
      const sentences = source.match(/[^。！？!?…\n]+[。！？!?…]+[」』”’）)]*|[^。！？!?…\n]+$/gmu);
      if (sentences?.length) return sentences[sentences.length - 1].trim();
      return source.split("\n").map((line) => line.trim()).filter(Boolean).at(-1) || "";
    }
    if (scope === "paragraph") {
      return source.split(/\n\s*\n/u).map((part) => part.trim()).filter(Boolean).at(-1) || "";
    }
    const headings = [...source.matchAll(/(?:^|\n)\s*(?:第[零〇一二三四五六七八九十百千万\d]+[章节回卷部篇][^\n]*|Chapter\s+\d+[^\n]*)/giu)];
    return headings.length ? source.slice(headings[headings.length - 1].index).trim() : source;
  }

  function updateContinuationNote() {
    const context = continuationContext();
    const scopeLabels = { sentence: "最近一句", paragraph: "最近一段", chapter: "最近一章" };
    const scope = $("continuation-scope").value;
    const length = $("continuation-context").value.length;
    if (length > 28000) {
      $("continuation-note").textContent = "前缀超过 28,000 字符，请缩短后发送。";
      return;
    }
    $("continuation-note").textContent = context
      ? `将取${scopeLabels[scope]}${scope === "chapter" ? "（未识别章节标题时使用全文）" : ""}（${number(context.length)} 字）作为续写上下文；可继续编辑或调整范围。`
      : "续写与同人模式可用；输入为空时，仍按普通聊天方式发送。";
  }

  function writingTask() {
    const mode = $("chat-mode").value;
    const context = mode === "cosplay" ? "" : continuationContext();
    if (!context) return null;
    const words = Number($("continuation-words").value);
    if (!Number.isInteger(words) || words < 100 || words > 10000) {
      focusField($("continuation-words"));
      throw new Error("目标字数须为 100 到 10,000 之间的整数。");
    }
    if ($("continuation-context").value.length > 28000) {
      focusField($("continuation-context"));
      throw new Error("前缀超过 28,000 字符，请缩短后发送。");
    }
    return {
      context,
      scope: $("continuation-scope").value,
      goal: $("continuation-goal").value.trim(),
      conflict: $("continuation-conflict").value.trim(),
      target_words: words,
    };
  }

  async function importContinuationFile() {
    const file = $("continuation-file").files[0];
    if (!file) return;
    if (file.size > 32 * 1024 * 1024) {
      showError("chat-error", "TXT 文件超过 32 MiB，无法导入。");
      $("continuation-file").value = "";
      return;
    }
    try {
      const bytes = await file.arrayBuffer();
      let content;
      try { content = new TextDecoder("utf-8", { fatal: true }).decode(bytes); }
      catch (_) { content = new TextDecoder("gb18030").decode(bytes); }
      $("continuation-context").value = content;
      showError("chat-error", "");
      updateContinuationNote();
      updateControls();
    } catch (_) {
      showError("chat-error", "无法读取此 TXT 文件。");
    }
  }


  function focusField(element) {
    const details = element.closest("details");
    if (details) details.open = true;
    const dialog = element.closest("dialog");
    if (dialog && !dialog.open) dialog.showModal();
    element.focus();
  }

  function requiredValue(id, label) {
    const value = $(id).value.trim();
    if (!value) {
      focusField($(id));
      throw new Error(`请填写${label}。`);
    }
    return value;
  }

  function connection() {
    const model = requiredValue("model", "模型名称");
    const base_url = $("base-url").value.trim();
    if (base_url) {
      let url;
      try { url = new URL(base_url); } catch (_) { throw new Error("API Base URL 必须是完整的 HTTP 或 HTTPS 地址。"); }
      if (!["http:", "https:"].includes(url.protocol)) throw new Error("API Base URL 只支持 HTTP 或 HTTPS 地址。");
    }
    return { model, base_url, api_key: $("api-key").value.trim() };
  }

  function numericField(id, label, integer = false, minimum = 0) {
    const raw = $(id).value.trim();
    const value = Number(raw);
    if (!raw || !Number.isFinite(value) || value < minimum || (integer && !Number.isInteger(value))) {
      focusField($(id));
      throw new Error(`${label}须为不小于 ${minimum} 的${integer ? "整数" : "数值"}。`);
    }
    return value;
  }

  async function novelSource() {
    const encoding = requiredValue("encoding", "文本编码");
    const file = $("novel-file").files[0];
    if (file) {
      if (!state.fileCache || state.fileCache.file !== file) {
        const bytes = new Uint8Array(await file.arrayBuffer());
        const chunks = [];
        for (let offset = 0; offset < bytes.length; offset += 0x8000) {
          chunks.push(String.fromCharCode.apply(null, bytes.subarray(offset, offset + 0x8000)));
        }
        state.fileCache = { file, base64: btoa(chunks.join("")) };
      }
      return { novel_base64: state.fileCache.base64, novel_name: file.name, encoding };
    }
    return { novel_path: requiredValue("novel-path", "小说文件或本机小说路径"), encoding };
  }

  function saveExtraction(record) {
    try {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify({ job_id: record.id, output_dir: record.outputDir }));
    } catch (_) {
      $("extract-recovery-note").textContent = "当前浏览器不允许会话存储，刷新后无法自动重连。任务仍在服务端运行，进度会保存到输出目录。";
    }
  }

  function forgetExtraction() {
    try { sessionStorage.removeItem(STORAGE_KEY); } catch (_) { /* Storage can be disabled. */ }
  }

  function currentJob(kind) { return kind === "extract" ? state.extraction : state.chatJob; }

  function resetEvents(kind) {
    $(`${kind}-events`).replaceChildren();
    $(`${kind}-event-count`).textContent = "0";
  }

  function logEvent(kind, label) {
    const list = $(`${kind}-events`);
    const item = document.createElement("li");
    const stamp = document.createElement("time");
    const now = new Date();
    stamp.dateTime = now.toISOString();
    stamp.textContent = now.toLocaleTimeString("zh-CN", { hour12: false });
    const description = document.createElement("span");
    description.textContent = label;
    item.append(stamp, description);
    list.append(item);
    const limit = kind === "extract" ? 160 : 80;
    while (list.children.length > limit) list.firstElementChild.remove();
    $(`${kind}-event-count`).textContent = `${list.children.length}${list.children.length === limit ? " · 最近" : ""}`;
  }

  function eventLabel(event) {
    const chapter = event.chapter === undefined ? "" : `章节 ${text(event.chapter)} · `;
    switch (event.event) {
      case "chapter_start": return `${chapter}${event.resumed ? "从进度继续" : "开始整理"}${event.title ? `：${text(event.title)}` : ""}`;
      case "context_summary_start": return "开始累计摘要较早的对话上下文";
      case "chapter_done": return `${chapter}已完成`;
      case "summary_start": return `${chapter}整理章节摘要`;
      case "input": return `${chapter}请求模型${event.request === undefined ? "" : ` · 第 ${text(event.request)} 次请求`}`;
      case "tool_call": return `工具调用 · ${text(event.name || "未命名工具")}`;
      case "retry": return `${chapter}重试 ${text(event.retry)}/${text(event.retries)} · 等待 ${text(event.delay_seconds)} 秒${event.error ? ` · ${text(event.error).slice(0, 240)}` : ""}`;
      case "round_start": return "开始新一轮模型请求";
      case "done": return "服务端已结束本次任务";
      default: return text(event.event || "任务事件").slice(0, 200);
    }
  }

  function nearBottom(element) {
    return element.scrollHeight - element.scrollTop - element.clientHeight < 100;
  }

  function appendStream(kind, record, delta) {
    if (!delta) return;
    record.stream += text(delta);
    if (record.stream.length > STREAM_LIMIT) {
      record.stream = record.stream.slice(-STREAM_LIMIT);
      record.truncated = true;
    }
    if (kind === "extract") {
      const element = $("extract-stream");
      const follow = nearBottom(element);
      element.textContent = record.stream;
      $("extract-stream-note").hidden = !record.truncated;
      if (follow) element.scrollTop = element.scrollHeight;
    } else {
      const pane = $("chat-messages");
      const follow = nearBottom(pane);
      record.assistant.body.textContent = record.stream;
      record.assistant.note.textContent = record.truncated ? "生成中 · 暂只显示最近的文字，完成后显示最终回复" : "生成中";
      if (follow) pane.scrollTop = pane.scrollHeight;
    }
  }

  function handleEvents(kind, record, events) {
    for (const event of events) {
      if (!event || typeof event !== "object") continue;
      if (event.event === "output_delta") {
        appendStream(kind, record, event.delta);
        continue;
      }
      if (kind === "chat" && event.event === "context_summary_start") {
        if (state.chatSession) {
          state.chatSession.summaryInProgress = true;
          updateSummaryStatus();
        }
        $("chat-query-state").textContent = "正在累计较早对话的摘要…";
      }
      if (event.event === "progress" && kind === "extract") {
        const total = Number(event.total);
        const completed = Number(event.completed);
        if (Number.isFinite(total) && total > 0 && Number.isFinite(completed)) {
          record.completed = completed;
          record.total = total;
          $("extract-progress").max = total;
          $("extract-progress").value = Math.max(0, Math.min(completed, total));
          $("extract-progress-label").textContent = `${number(completed)} / ${number(total)} 章已完成`;
        }
        if (event.active_chapter !== undefined && event.active_chapter !== null) {
          $("extract-active-chapter").textContent = `当前章节：${text(event.active_chapter)}`;
        }
        continue;
      }
      if (kind === "extract" && event.event === "chapter_start") {
        $("extract-active-chapter").textContent = `正在整理：${text(event.title || event.chapter)}`;
      }
      if (kind === "extract" && event.event === "chapter_done") {
        record.completed = (record.completed || 0) + 1;
        if (record.total) {
          record.completed = Math.min(record.completed, record.total);
          $("extract-progress").value = record.completed;
          $("extract-progress-label").textContent = `${number(record.completed)} / ${number(record.total)} 章已完成`;
        }
      }
      if (kind === "chat" && event.event === "round_start") {
        record.rounds += 1;
        record.stream = "";
        record.truncated = false;
        record.assistant.body.textContent = "";
        record.assistant.note.textContent = "正在生成";
        $("chat-query-state").textContent = `第 ${number(record.rounds)} 轮模型请求中…`;
      }
      if (kind === "chat" && event.event === "tool_call") {
        $("chat-query-state").textContent = `正在读取资料：${text(event.name)}`;
      }
      logEvent(kind, eventLabel(event));
    }
  }

  async function poll(kind, record) {
    if (currentJob(kind) !== record || record.inFlight || record.paused) return;
    record.inFlight = true;
    let terminal = false;
    try {
      const data = await api(`/api/jobs/${encodeURIComponent(record.id)}?after=${record.cursor}`, { timeout: 25000 });
      if (currentJob(kind) !== record) return;
      if (!Array.isArray(data.events) || !Number.isInteger(data.cursor) || data.cursor < record.cursor || !["running", "completed", "cancelled", "failed"].includes(data.status)) {
        throw new Error("任务状态格式不正确，已暂停轮询。请重新连接。");
      }
      handleEvents(kind, record, data.events);
      record.cursor = data.cursor;
      if (data.status !== "running") {
        terminal = true;
        finishJob(kind, record, data);
      }
    } catch (error) {
      if (currentJob(kind) !== record) return;
      if (error.status === 404) {
        terminal = true;
        finishJob(kind, record, { status: "failed", error: kind === "extract" ? "此整理任务已不存在，服务可能已重启。已保存的进度仍在输出目录中；请重新选择相同原文与配置，点击“开始 / 继续整理”续跑。" : "此回复任务已不存在，服务可能已重启。输入已恢复；如会话也已过期，请从历史对话恢复后继续。" });
        return;
      }
      record.paused = true;
      status(`${kind}-status`, "连接已中断", "warning");
      showError(`${kind}-error`, `${error.message} 任务可能仍在服务端运行；请点击“重新连接”，不会重复发起任务。`);
      logEvent(kind, "连接中断 · 已暂停轮询，等待手动重连");
    } finally {
      record.inFlight = false;
      if (!terminal && currentJob(kind) === record && !record.paused) {
        record.timer = window.setTimeout(() => poll(kind, record), POLL_DELAY);
      }
      updateControls();
    }
  }

  function resumePoll(kind) {
    const record = currentJob(kind);
    if (!record || record.inFlight) return;
    window.clearTimeout(record.timer);
    record.paused = false;
    showError(`${kind}-error`, "");
    status(`${kind}-status`, record.cancelRequested ? "正在停止" : "已重新连接", "running");
    updateControls();
    poll(kind, record);
  }

  function finishJob(kind, record, data) {
    window.clearTimeout(record.timer);
    const completed = data.status === "completed";
    const cancelled = data.status === "cancelled";
    status(`${kind}-status`, completed ? "已完成" : cancelled ? "已停止" : "任务失败", completed ? "success" : cancelled ? "warning" : "error");
    logEvent(kind, completed ? "任务完成" : cancelled ? "任务已停止" : "任务失败");
    if (completed) showError(`${kind}-error`, "");
    if (kind === "extract") {
      state.extraction = null;
      forgetExtraction();
      $("extract-active-chapter").textContent = completed ? "全部章节整理完成" : "进度已保留，可使用相同配置继续整理";
      if (!completed) {
        $("extract-progress").max = record.total || 1;
        $("extract-progress").value = record.completed || 0;
        if (!record.total) $("extract-progress-label").textContent = cancelled ? "任务已停止" : "任务未完成";
      }
      if (completed) {
        $("extract-progress").max = record.total || 1;
        $("extract-progress").value = record.total || 1;
        $("extract-progress-label").textContent = record.total ? `${number(record.total)} / ${number(record.total)} 章已完成` : "整理已完成";
        const outputDir = text(data.result?.output_dir || record.outputDir);
        $("output-dir").value = outputDir;
        $("library-dir").value = outputDir;
        if (!state.chatSession && !chatBusy() && !$("chat-lore-dir").value.trim()) $("chat-lore-dir").value = outputDir;
        if (outputDir) loadLibrary(outputDir).catch(() => {});
      }
      if (!completed && !cancelled) showError("extract-error", data.error || "整理失败。请检查连接、配置与任务事件，再使用同一输出目录继续。");
      if (cancelled) showError("extract-error", "整理已停止。再次点击“开始 / 继续整理”将从已保存的进度续跑。");
    } else {
      state.chatJob = null;
      record.assistant.article.classList.remove("streaming");
      if (completed) {
        if (typeof data.result?.response === "string") record.assistant.body.textContent = data.result.response;
        record.assistant.note.textContent = record.assistant.body.textContent ? "已完成" : "本轮没有返回正文";
        $("chat-query-state").textContent = "回复完成 · Enter 发送 · Shift + Enter 换行";
        showError("chat-warning", data.result?.warning ? `回复已完成，但聊天历史保存失败：${text(data.result.warning)} 当前对话仍可继续，请勿重复发送本轮；刷新前请留存需要的文字。` : "");
        const session = state.chatSession;
        if (session && data.result) {
          session.summaryTokenThreshold = data.result.summary_token_threshold;
          session.summaryKeepTurns = data.result.summary_keep_turns;
          session.lastTotalTokens = data.result.last_total_tokens;
          session.summarizedMessages = data.result.summarized_messages || 0;
          session.hasMessages = true;
          session.summaryInProgress = false;
          $("chat-summary-token-threshold").value = text(session.summaryTokenThreshold);
          $("chat-summary-keep-turns").value = text(session.summaryKeepTurns);
          updateSummaryStatus();
        }
        if (state.chatSession) refreshHistory(state.chatSession.path);
      } else {
        record.assistant.article.classList.add("incomplete");
        record.user.article.classList.add("incomplete");
        record.user.note.textContent = "本轮未加入上下文";
        record.assistant.note.textContent = cancelled ? "已停止 · 不完整回复，未加入上下文" : "生成失败 · 未加入上下文";
        $("chat-message").value = record.message;
        $("chat-query-state").textContent = "本轮输入已恢复，可编辑后重发。";
        showError("chat-error", cancelled ? "本轮已停止，输入已放回编辑框；本轮不会加入后续对话上下文。" : data.error || "回复失败，输入已恢复。请检查连接或调整要求后重试。");
        if (state.chatSession) {
          state.chatSession.summaryInProgress = false;
          updateSummaryStatus();
        }
      }
      const pane = $("chat-messages");
      if (nearBottom(pane)) pane.scrollTop = pane.scrollHeight;
    }
    updateControls();
  }

  async function cancelJob(kind) {
    const record = currentJob(kind);
    if (!record || record.cancelPending || record.cancelRequested) return;
    record.cancelPending = true;
    updateControls();
    try {
      await api(`/api/jobs/${encodeURIComponent(record.id)}/cancel`, { method: "POST", body: {} });
      if (currentJob(kind) !== record) return;
      record.cancelRequested = true;
      status(`${kind}-status`, "正在停止", "running");
      if (kind === "extract") $("extract-active-chapter").textContent = "停止请求已发送，正在等待任务结束与进度保存…";
      else $("chat-query-state").textContent = "停止请求已发送，正在等待本轮结束…";
      logEvent(kind, "已请求停止任务");
      if (record.paused) resumePoll(kind);
    } catch (error) {
      if (currentJob(kind) === record) showError(`${kind}-error`, error);
    } finally {
      record.cancelPending = false;
      updateControls();
    }
  }

  async function previewChapters() {
    if (!state.ready || extractBusy()) return;
    showError("extract-error", "");
    state.extractWorking = true;
    status("extract-status", "正在识别章节", "running");
    updateControls();
    try {
      const source = await novelSource();
      const data = await api("/api/chapters", { method: "POST", body: source });
      if (!Array.isArray(data.chapters)) throw new Error("章节预览格式不正确。");
      const fragment = document.createDocumentFragment();
      for (const chapter of data.chapters) {
        const item = document.createElement("li");
        const title = document.createElement("span");
        const count = document.createElement("span");
        title.textContent = text(chapter.title || `章节 ${text(chapter.index)}`);
        count.textContent = `${number(chapter.characters)} 字`;
        item.append(title, count);
        fragment.append(item);
      }
      $("chapter-list").replaceChildren(fragment);
      $("chapter-count").textContent = `${number(data.chapters.length)} 章`;
      $("chapter-preview-note").textContent = `共 ${number(data.total_characters)} 字。此步骤只识别章节，不调用模型。更换小说或编码后请重新预览。`;
      $("chapter-preview").hidden = false;
      $("chapter-preview").open = true;
      status("extract-status", "章节已就绪", "success");
    } catch (error) {
      showError("extract-error", error);
      status("extract-status", "预览未完成", "error");
    } finally {
      state.extractWorking = false;
      updateControls();
    }
  }

  async function startExtraction(event) {
    event.preventDefault();
    if (!state.ready || extractBusy()) return;
    showError("extract-error", "");
    try {
      const config = connection();
      const output_dir = requiredValue("output-dir", "输出目录");
      const mode = $("extract-mode").value;
      const roleplay_character = mode === "roleplay" ? requiredValue("extract-roleplay-character", "扮演角色") : "";
      const settings = {
        output_dir, mode, roleplay_character,
        instruction: $("instruction").value,
        max_tool_rounds: numericField("max-tool-rounds", "最大工具轮次", true, 1),
        retries: numericField("retries", "重试次数", true),
        retry_base_delay: numericField("retry-base-delay", "起始等待时间"),
        retry_max_delay: numericField("retry-max-delay", "最长等待时间"),
      };
      state.extractWorking = true;
      status("extract-status", "正在提交", "running");
      updateControls();
      const source = await novelSource();
      const result = await api("/api/extractions", { method: "POST", body: { ...source, ...config, ...settings } });
      if (!result.job_id) throw new Error("服务未返回整理任务编号。");
      const record = { id: text(result.job_id), outputDir: output_dir, cursor: 0, stream: "", paused: false, inFlight: false, rounds: 0 };
      state.extraction = record;
      saveExtraction(record);
      resetEvents("extract");
      $("extract-stream").textContent = "等待模型输出…";
      $("extract-stream-note").hidden = true;
      $("extract-progress").removeAttribute("value");
      $("extract-progress-label").textContent = "正在读取章节与检查点…";
      $("extract-active-chapter").textContent = "任务已启动";
      status("extract-status", "正在整理", "running");
      logEvent("extract", "已连接整理任务");
      poll("extract", record);
    } catch (error) {
      showError("extract-error", error);
      if (!state.extraction) status("extract-status", "未能开始", "error");
    } finally {
      state.extractWorking = false;
      updateControls();
    }
  }

  function createMessage(role, content) {
    $("chat-empty")?.remove();
    const pane = $("chat-messages");
    const article = document.createElement("article");
    article.className = `message message-${role}`;
    const meta = document.createElement("div");
    meta.className = "message-meta";
    const author = document.createElement("strong");
    const name = role === "user" ? $("chat-identity").value.trim() || "读者" : "Lorewriter";
    author.textContent = name;
    const note = document.createElement("span");
    const body = document.createElement("div");
    body.className = "message-body";
    body.textContent = content;
    meta.append(author, note);
    const avatar = document.createElement("span");
    avatar.className = "message-avatar";
    avatar.setAttribute("aria-hidden", "true");
    avatar.textContent = Array.from(name)[0];
    const contentBox = document.createElement("div");
    contentBox.className = "message-content";
    contentBox.append(meta, body);
    article.append(avatar, contentBox);
    pane.append(article);
    const messages = pane.querySelectorAll(".message");
    if (messages.length > 80) {
      messages[0].remove();
      let hint = pane.querySelector(".history-note");
      if (!hint) {
        hint = document.createElement("p");
        hint.className = "history-note field-help";
        hint.textContent = "为保持页面流畅，仅显示最近 80 条消息；服务器仍保留本次成功对话的上下文。";
        pane.prepend(hint);
      }
    }
    pane.scrollTop = pane.scrollHeight;
    return { article, body, note };
  }

  function populateCharacters(characters) {
    state.playable = characters.filter((entry) => entry && entry.isRoleplayable === true);
    const select = $("chat-character");
    const options = document.createDocumentFragment();
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = state.playable.length ? "请选择可扮演的角色" : "此资料没有可扮演角色";
    options.append(empty);
    for (const entry of state.playable) {
      const option = document.createElement("option");
      option.value = text(entry.id);
      option.textContent = text(entry.name);
      options.append(option);
    }
    select.replaceChildren(options);
    if (state.playable.length === 1) select.value = text(state.playable[0].id);
    updateModes();
  }

  async function loadChat(path, sessionId = undefined) {
    if (!state.ready || chatBusy()) return;
    showError("chat-error", "");
    showError("chat-warning", "");
    let nextSession = null;
    try {
      const config = connection();
      if (!path.trim()) throw new Error("请填写世界书目录。");
      const summary = sessionId === undefined ? summarySettings() : null;
      state.chatWorking = true;
      status("chat-status", "正在载入资料", "running");
      updateControls();
      const body = { lore_dir: path.trim(), ...config };
      if (summary) Object.assign(body, summary);
      if (sessionId !== undefined) body.session_id = sessionId;
      const data = await api("/api/chats", { method: "POST", body });
      if (!data.chat_id || !Array.isArray(data.characters)) throw new Error("服务未返回有效的聊天会话。");
      nextSession = text(data.chat_id);
      if (state.chatSession) {
        try {
          await api(`/api/chats/${encodeURIComponent(state.chatSession.id)}`, { method: "DELETE" });
        } catch (error) {
          if (error.status !== 404) {
            await api(`/api/chats/${encodeURIComponent(nextSession)}`, { method: "DELETE" }).catch(() => {});
            nextSession = null;
            throw new Error(`未能结束上一段对话，新对话尚未启用。${error.message}`);
          }
        }
      }
      state.chatSession = {
        id: nextSession, path: path.trim(), sessionId: text(data.session_id),
        summaryTokenThreshold: data.summary_token_threshold,
        summaryKeepTurns: data.summary_keep_turns,
        lastTotalTokens: data.last_total_tokens,
        summarizedMessages: data.summarized_messages || 0,
        hasMessages: Array.isArray(data.messages) && data.messages.length > 0,
        summaryInProgress: false,
      };
      $("chat-lore-dir").value = path.trim();
      $("chat-messages").replaceChildren();
      const note = document.createElement("div");
      note.className = "conversation-start";
      note.textContent = sessionId === undefined ? "新对话已建立，可以开始写作。源世界书不会被修改。" : "历史对话已恢复。以下仅显示用户与助手的文字，不展示工具内部记录。";
      $("chat-messages").append(note);
      $("chat-message").value = "";
      $("chat-message").placeholder = "写下续写要求、同人方向，或你想对角色说的话…";
      $("chat-context-label").textContent = `世界书 ${number(data.worldbook_count)} 条 · 人物 ${number(data.character_count)} 位 · ${path.trim()}`;
      $("chat-context-label").title = path.trim();
      $("chat-query-state").textContent = "Enter 发送 · Shift + Enter 换行";
      resetEvents("chat");
      const previousCharacter = $("chat-character").value;
      populateCharacters(data.characters);
      if (sessionId !== undefined) {
        if (["continuation", "rewrite", "cosplay", "roleplay"].includes(data.mode)) $("chat-mode").value = data.mode === "roleplay" ? "cosplay" : data.mode;
        if (["full", "lazy"].includes(data.load_mode)) $("chat-load-mode").value = data.load_mode;
        if (typeof data.user_identity === "string") $("chat-identity").value = data.user_identity;
        if (data.character_id !== undefined && data.character_id !== null) $("chat-character").value = text(data.character_id);
      } else {
        const desired = previousCharacter || $("extract-roleplay-character").value.trim();
        const match = state.playable.find((character) => text(character.id) === desired || text(character.name) === desired);
        if (match) $("chat-character").value = text(match.id);
      }
      if (Number.isInteger(data.summary_token_threshold)) $("chat-summary-token-threshold").value = text(data.summary_token_threshold);
      if (Number.isInteger(data.summary_keep_turns)) $("chat-summary-keep-turns").value = text(data.summary_keep_turns);
      updateSummaryStatus();
      if (Array.isArray(data.messages)) {
        for (const message of data.messages) {
          if (!message || !["user", "assistant"].includes(message.role)) continue;
          const content = typeof message.content === "string" ? message.content : Array.isArray(message.content) ? message.content.filter((part) => part && part.type === "text" && typeof part.text === "string").map((part) => part.text).join("\n") : "";
          if (content.trim()) createMessage(message.role, content);
        }
      }
      updateModes();
      status("chat-status", sessionId === undefined ? "可以开始对话" : "历史对话已恢复", "success");
      await Promise.all([loadLibrary(path.trim()).catch(() => {}), refreshHistory(path.trim())]);
      if ($("chat-sessions-dialog").open) $("chat-sessions-dialog").close();
    } catch (error) {
      showError("chat-error", error);
      status("chat-status", state.chatSession ? "原对话仍可使用" : "载入失败", "error");
    } finally {
      state.chatWorking = false;
      updateControls();
    }
  }

  function renderHistory() {
    const fragment = document.createDocumentFragment();
    const modes = { continuation: "续写", rewrite: "同人", cosplay: "角色扮演", roleplay: "角色扮演" };
    for (const session of state.historySessions) {
      if (!session || !session.id) continue;
      const item = document.createElement("div");
      item.setAttribute("role", "listitem");
      const button = document.createElement("button");
      button.className = "conversation-button";
      button.type = "button";
      button.dataset.sessionId = text(session.id);
      const title = document.createElement("span");
      title.className = "conversation-title";
      title.textContent = text(session.title) || "未命名对话";
      const meta = document.createElement("span");
      meta.className = "conversation-meta";
      const date = new Date(session.updated_at || session.created_at);
      const stamp = Number.isNaN(date.getTime()) ? "" : date.toLocaleDateString("zh-CN");
      meta.textContent = [text(session.nickname || "读者"), modes[session.mode] || text(session.mode), stamp].filter(Boolean).join(" · ");
      button.append(title, meta);
      button.title = `${title.textContent} · ${text(session.id)}`;
      button.addEventListener("click", () => loadChat(state.historyPath, text(session.id)));
      item.append(button);
      fragment.append(item);
    }
    if (!fragment.childNodes.length) {
      const empty = document.createElement("p");
      empty.className = "field-help";
      empty.textContent = "还没有保存的对话。开始聊天后，会自动出现在这里。";
      fragment.append(empty);
    }
    $("chat-history-list").replaceChildren(fragment);
    const active = state.historySessions.find((session) => session.id === state.chatSession?.sessionId);
    $("chat-room-title").textContent = text(active?.title) || "新对话";
  }

  async function refreshHistory(path) {
    const requestId = ++state.historyRequest;
    if (!path.trim()) {
      showError("chat-error", "请先填写世界书目录，再读取历史对话。");
      state.historyLoading = false;
      updateControls();
      return;
    }
    state.historyLoading = true;
    $("chat-history-note").textContent = "正在读取本机保存的对话…";
    updateControls();
    try {
      const data = await api(`/api/chat-history?${new URLSearchParams({ lore_dir: path.trim() })}`);
      if (!Array.isArray(data.sessions)) throw new Error("历史对话列表格式不正确。");
      if (requestId !== state.historyRequest) return;
      state.historySessions = data.sessions;
      state.historyPath = path.trim();
      renderHistory();
      $("chat-history-note").textContent = `${number(data.sessions.length)} 段已保存对话 · 点击即可恢复`;
    } catch (error) {
      if (requestId === state.historyRequest) {
        showError("chat-error", error);
        $("chat-history-note").textContent = "读取失败，请点击刷新重试；当前对话不受影响。";
      }
    } finally {
      if (requestId === state.historyRequest) {
        state.historyLoading = false;
        updateControls();
      }
    }
  }

  async function sendChat(event) {
    event.preventDefault();
    if (!state.ready || chatBusy() || !state.chatSession) return;
    const message = $("chat-message").value.trim();
    let task;
    let summary;
    try {
      task = writingTask();
      summary = summarySettings();
    } catch (error) { showError("chat-error", error); return; }
    if (!message && !task) return;
    showError("chat-error", "");
    try {
      const config = connection();
      const mode = $("chat-mode").value;
      const character_id = mode === "cosplay" ? requiredValue("chat-character", "扮演角色") : null;
      const user_identity = $("chat-identity").value.trim() || "读者";
      state.chatWorking = true;
      status("chat-status", "正在发送", "running");
      $("chat-query-state").textContent = "正在提交本轮要求…";
      updateControls();
      const body = { ...config, ...summary, message, mode, character_id, user_identity, load_mode: $("chat-load-mode").value };
      if (task) body.writing_task = task;
      const result = await api(`/api/chats/${encodeURIComponent(state.chatSession.id)}/messages`, { method: "POST", body });
      if (!result.job_id) throw new Error("服务未返回回复任务编号。");
      const scopeLabels = { sentence: "最近一句", paragraph: "最近一段", chapter: "最近一章" };
      const displayMessage = task ? [`续写前缀（${scopeLabels[task.scope]}）`, task.goal, task.conflict, message].filter(Boolean).join("\n") : message;
      const user = createMessage("user", displayMessage);
      const assistant = createMessage("assistant", "");
      assistant.article.classList.add("streaming");
      assistant.note.textContent = "等待模型回复";
      const record = { id: text(result.job_id), cursor: 0, stream: "", message, user, assistant, rounds: 0, paused: false, inFlight: false };
      state.chatJob = record;
      $("chat-message").value = "";
      status("chat-status", "正在生成", "running");
      poll("chat", record);
    } catch (error) {
      showError("chat-error", error);
      status("chat-status", "发送未完成", "error");
      $("chat-query-state").textContent = "输入已保留，请检查错误后重试。";
    } finally {
      state.chatWorking = false;
      updateControls();
    }
  }

  function libraryEntry(record) {
    const entry = record.entry;
    const details = document.createElement("details");
    details.className = "lore-entry";
    details.dataset.entryKey = record.key;
    const summary = document.createElement("summary");
    const heading = document.createElement("span");
    heading.className = "entry-title";
    heading.textContent = text(entry.name);
    const type = document.createElement("span");
    type.className = "entry-type";
    type.textContent = record.kind === "worldbook" ? "世界书" : entry.isRoleplayable ? "人物 · 可扮演" : "人物";
    summary.append(type, heading);
    if (entry.summary) {
      const teaser = document.createElement("span");
      teaser.className = "entry-teaser";
      teaser.textContent = text(entry.summary);
      summary.append(teaser);
    }
    const content = document.createElement("div");
    content.className = "entry-content";
    if (entry.summary) {
      const abstract = document.createElement("p");
      abstract.className = "entry-abstract";
      abstract.textContent = text(entry.summary);
      content.append(abstract);
    }
    const body = document.createElement("div");
    body.className = "entry-body";
    body.textContent = text(entry.content) || "此条目未填写正文。";
    content.append(body);
    if (Array.isArray(entry.tags) && entry.tags.length) {
      const tags = document.createElement("ul");
      tags.className = "entry-tags";
      tags.setAttribute("aria-label", "标签");
      for (const tag of entry.tags) {
        const item = document.createElement("li");
        item.textContent = text(tag);
        tags.append(item);
      }
      content.append(tags);
    }
    const facts = document.createElement("dl");
    facts.className = "entry-facts";
    for (const [label, value] of [["条目 ID", entry.id], ["可扮演", entry.isRoleplayable ? "是" : "否"], ["更新时间", entry.updated_at || "未记录"]]) {
      const term = document.createElement("dt");
      const definition = document.createElement("dd");
      term.textContent = label;
      definition.textContent = text(value);
      facts.append(term, definition);
    }
    content.append(facts);
    if (entry.metadata && Object.keys(entry.metadata).length) {
      const metadata = document.createElement("details");
      metadata.className = "entry-metadata";
      const title = document.createElement("summary");
      title.textContent = "元数据";
      const value = document.createElement("pre");
      value.textContent = JSON.stringify(entry.metadata, null, 2);
      metadata.append(title, value);
      content.append(metadata);
    }
    details.append(summary, content);
    return details;
  }

  function renderLibrary() {
    if (!state.library) return;
    const query = $("library-search").value.trim().toLocaleLowerCase();
    const kind = $("library-kind").value;
    const matches = state.library.records.filter((record) => (kind === "all" || record.kind === kind) && (!query || record.search.includes(query)));
    const open = new Set(Array.from($("library-entries").querySelectorAll(".lore-entry[open]")).map((entry) => entry.dataset.entryKey));
    const fragment = document.createDocumentFragment();
    for (const record of matches.slice(0, state.libraryLimit)) {
      const entry = libraryEntry(record);
      entry.open = open.has(record.key);
      fragment.append(entry);
    }
    if (!matches.length) {
      const empty = document.createElement("p");
      empty.className = "library-empty";
      empty.textContent = query ? "没有找到匹配的条目，试试其他关键词。" : "此类别暂无条目。";
      fragment.append(empty);
    }
    $("library-entries").replaceChildren(fragment);
    $("library-result-count").textContent = `显示 ${number(Math.min(state.libraryLimit, matches.length))} / ${number(matches.length)} 条`;
    $("library-more").hidden = state.libraryLimit >= matches.length;
    $("library-more").textContent = `显示更多条目（还有 ${number(Math.max(0, matches.length - state.libraryLimit))} 条）`;
  }

  async function loadLibrary(path) {
    const requestId = ++state.libraryRequest;
    state.libraryLoading = true;
    showError("library-error", "");
    updateControls();
    try {
      if (!path.trim()) throw new Error("请填写要浏览的资料目录。");
      const data = await api(`/api/lore?${new URLSearchParams({ lore_dir: path.trim() })}`);
      if (!Array.isArray(data.worldbook) || !Array.isArray(data.characters)) throw new Error("世界书资料格式不正确。");
      if (requestId !== state.libraryRequest) return;
      const records = [];
      for (const kind of ["worldbook", "characters"]) {
        for (const [index, entry] of data[kind].entries()) {
          if (!entry || typeof entry !== "object") continue;
          records.push({ entry, kind, key: `${kind}-${index}`, search: [entry.id, entry.name, entry.summary, entry.content, ...(Array.isArray(entry.tags) ? entry.tags : []), JSON.stringify(entry.metadata || {})].map(text).join("\n").toLocaleLowerCase() });
        }
      }
      state.library = { path: path.trim(), records };
      state.libraryLimit = 40;
      $("library-dir").value = path.trim();
      $("worldbook-count").textContent = number(data.worldbook.length);
      $("character-count").textContent = number(data.characters.length);
      $("library-source").textContent = `当前只读目录：${path.trim()}`;
      for (const kind of ["worldbook", "characters", "progress"]) {
        const link = $(`download-${kind}`);
        link.href = `/api/download?${new URLSearchParams({ lore_dir: path.trim(), kind })}`;
        link.download = `${kind}.json`;
      }
      renderLibrary();
    } catch (error) {
      if (requestId === state.libraryRequest) {
        showError("library-error", error);
        $("library-source").textContent = state.library ? `读取失败，仍显示上次资料：${state.library.path}` : "未能读取资料。请检查目录是否包含有效的世界书文件。";
      }
      throw error;
    } finally {
      if (requestId === state.libraryRequest) {
        state.libraryLoading = false;
        updateControls();
      }
    }
  }

  async function downloadFile(event, kind) {
    event.preventDefault();
    if (!state.library || state.downloads.has(kind)) return;
    const path = state.library.path;
    state.downloads.add(kind);
    showError("library-error", "");
    updateControls();
    try {
      const response = await request(`/api/download?${new URLSearchParams({ lore_dir: path, kind })}`);
      if (!response.ok) throw await responseError(response);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `${kind}.json`;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      showError("library-error", error);
    } finally {
      state.downloads.delete(kind);
      updateControls();
    }
  }

  function bindEvents() {
    for (const link of document.querySelectorAll("a[data-view]")) {
      link.addEventListener("click", (event) => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        setView(link.dataset.view, { focus: true });
      });
    }
    window.addEventListener("popstate", () => {
      setView(Object.keys(VIEW_PATHS).find((view) => VIEW_PATHS[view] === location.pathname) || "extract", { historyMode: "none" });
    });
    mobileChat.addEventListener("change", placeSessionSidebar);
    placeSessionSidebar();
    $("chat-sessions-toggle").addEventListener("click", openSessions);
    $("chat-setup").addEventListener("click", openSessions);
    $("chat-sessions-close").addEventListener("click", () => $("chat-sessions-dialog").close());
    $("chat-settings-toggle").addEventListener("click", () => $("chat-settings").showModal());
    $("chat-settings-close").addEventListener("click", () => $("chat-settings").close());
    $("extract-form").addEventListener("submit", startExtraction);
    $("extract-preview").addEventListener("click", previewChapters);
    $("extract-cancel").addEventListener("click", () => cancelJob("extract"));
    $("chat-cancel").addEventListener("click", () => cancelJob("chat"));
    $("extract-reconnect").addEventListener("click", () => resumePoll("extract"));
    $("chat-reconnect").addEventListener("click", () => resumePoll("chat"));
    $("extract-mode").addEventListener("change", updateModes);
    $("chat-mode").addEventListener("change", updateModes);
    $("chat-character").addEventListener("change", updateControls);
    $("continuation-file").addEventListener("change", importContinuationFile);
    $("continuation-context").addEventListener("input", () => { updateContinuationNote(); updateControls(); });
    $("continuation-scope").addEventListener("change", () => { updateContinuationNote(); updateControls(); });
    $("continuation-words").addEventListener("input", updateControls);
    $("continuation-goal").addEventListener("input", updateControls);
    $("continuation-conflict").addEventListener("input", updateControls);
    for (const id of ["novel-file", "novel-path", "encoding"]) {
      $(id).addEventListener("change", () => {
        $("chapter-preview").hidden = true;
        if (id === "novel-file") {
          state.fileCache = null;
          const file = $("novel-file").files[0];
          $("file-note").textContent = file ? `${file.name} · ${number(file.size)} 字节 · 将上传原始文件` : "上传原始文件字节；与命令行使用同一份续跑校验。";
        }
      });
    }
    $("chat-load-form").addEventListener("submit", (event) => { event.preventDefault(); loadChat($("chat-lore-dir").value); });
    $("novel-file").addEventListener("change", updateControls);
    $("novel-clear-file").addEventListener("click", () => {
      $("novel-file").value = "";
      $("novel-file").dispatchEvent(new Event("change", { bubbles: true }));
    });
    $("chat-new").addEventListener("click", () => { if (state.chatSession) loadChat(state.chatSession.path); });
    $("chat-history-refresh").addEventListener("click", () => refreshHistory($("chat-lore-dir").value));
    $("chat-lore-dir").addEventListener("input", () => {
      state.historyRequest += 1;
      state.historyLoading = false;
      state.historyPath = "";
      state.historySessions = [];
      renderHistory();
      $("chat-history-note").textContent = "目录已更改，请刷新历史对话。";
      updateControls();
    });
    $("chat-form").addEventListener("submit", sendChat);
    $("chat-message").addEventListener("input", updateControls);
    $("chat-message").addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        if (!$("chat-send").disabled) $("chat-form").requestSubmit();
      }
    });
    $("library-form").addEventListener("submit", (event) => { event.preventDefault(); loadLibrary($("library-dir").value).catch(() => {}); });
    $("library-to-chat").addEventListener("click", () => {
      if (!state.library || chatBusy()) return;
      setView("chat");
      $("chat-lore-dir").value = state.library.path;
      loadChat(state.library.path);
      $("workspace").focus({ preventScroll: true });
    });
    let searchTimer;
    $("library-search").addEventListener("input", () => {
      window.clearTimeout(searchTimer);
      searchTimer = window.setTimeout(() => { state.libraryLimit = 40; renderLibrary(); }, 150);
    });
    $("library-kind").addEventListener("change", () => { state.libraryLimit = 40; renderLibrary(); });
    $("library-more").addEventListener("click", () => { state.libraryLimit += 40; renderLibrary(); });
    for (const kind of ["worldbook", "characters", "progress"]) {
      $(`download-${kind}`).addEventListener("click", (event) => downloadFile(event, kind));
    }
  }

  function reconnectExtraction() {
    let saved;
    try {
      const raw = sessionStorage.getItem(STORAGE_KEY);
      saved = raw ? JSON.parse(raw) : null;
    } catch (_) { forgetExtraction(); return; }
    if (!saved || typeof saved.job_id !== "string" || !saved.job_id) return;
    const outputDir = text(saved.output_dir);
    const record = { id: saved.job_id, outputDir, cursor: 0, stream: "", paused: false, inFlight: false, rounds: 0 };
    state.extraction = record;
    if (outputDir) {
      $("output-dir").value = outputDir;
      $("library-dir").value = outputDir;
      if (!$("chat-lore-dir").value.trim()) $("chat-lore-dir").value = outputDir;
    }
    $("extract-progress").removeAttribute("value");
    $("extract-progress-label").textContent = "正在重连上次任务并读取最新进度…";
    $("extract-stream").textContent = "正在恢复服务端仍保留的实时输出…";
    status("extract-status", "正在重连", "running");
    logEvent("extract", "从本页会话存储恢复任务编号；实时输出仅能恢复服务端仍保留的部分");
    updateControls();
    poll("extract", record);
  }

  async function boot() {
    showError("boot-error", "");
    try {
      const config = await api("/api/config");
      const fields = {
        "chat-summary-token-threshold": "summary_token_threshold", "chat-summary-keep-turns": "summary_keep_turns",
        model: "model", "base-url": "base_url", "novel-path": "novel_path", "output-dir": "output_dir", "chat-lore-dir": "lore_dir", instruction: "instruction", encoding: "encoding", "max-tool-rounds": "max_tool_rounds", retries: "retries", "retry-base-delay": "retry_base_delay", "retry-max-delay": "retry_max_delay", "extract-roleplay-character": "roleplay_character",
      };
      for (const [id, key] of Object.entries(fields)) {
        if (config[key] !== undefined && config[key] !== null) $(id).value = text(config[key]);
      }
      $("library-dir").value = text(config.lore_dir || config.output_dir);
      $("key-hint").textContent = config.has_api_key ? "服务器已有密钥；留空即可使用。新填密钥仅用于本次连接，不会写入浏览器存储。" : "请填写密钥（如接口需要）。预览章节和只读阅览无需密钥。密钥不会写入浏览器存储。";
      if (["continuation", "rewrite", "roleplay"].includes(config.mode)) $("extract-mode").value = config.mode;
      if (["continuation", "rewrite", "cosplay", "roleplay"].includes(config.mode)) $("chat-mode").value = config.mode === "roleplay" ? "cosplay" : config.mode;
      if (["full", "lazy"].includes(config.load_mode)) $("chat-load-mode").value = config.load_mode;
      state.ready = true;
      const route = Object.keys(VIEW_PATHS).find((view) => VIEW_PATHS[view] === location.pathname);
      setView(route || (config.initial_view === "chat" ? "chat" : "extract"), { historyMode: "replace" });
      updateModes();
      reconnectExtraction();
      updateControls();
      if (document.body.dataset.view === "chat" && config.resume !== null && config.resume !== undefined) loadChat(text(config.lore_dir), text(config.resume));
    } catch (error) {
      showError("boot-error", `无法读取本地服务配置。${error.message} `);
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "text-button";
      retry.textContent = "重试连接";
      retry.addEventListener("click", boot, { once: true });
      $("boot-error").append(retry);
    }
  }

  bindEvents();
  updateControls();
  boot();
})();
