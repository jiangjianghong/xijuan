/* 析卷智能体：前端只编排展示与交互，保留现有 SSE 和历史上下文契约。 */
(() => {
    const TOOLS = [
        ["search_context", "上下文检索", "text-search"], ["search_rule", "规则检索", "list-filter"],
        ["search_chunk_db", "分块检索", "database"], ["search_bm25", "关键词检索", "list-ordered"],
        ["search_vector_db", "语义检索", "scan-search"], ["search_page", "页码检索", "files"],
        ["list_sections", "章节目录", "list-tree"], ["read_section", "章节精读", "book-open-text"],
        ["list_tables", "表格目录", "table-2"], ["read_table", "表格精读", "table-properties"],
        ["web_search", "联网搜索", "globe-2"], ["pdf_reader", "PDF 视觉阅读", "scan-eye"],
        ["calculator", "计算器", "calculator"],
    ];
    const SYSTEM_TOOLS = [
        ["activate_skill", "激活技能", "sparkles"],
    ];
    const THINKING_STORAGE_KEY = "xijuan_agent_thinking_pref";
    const MAX_BACKGROUND_RUNS = 2;
    const TITLE_POLL_INTERVAL_MS = 3000;
    const TITLE_POLL_MAX_ATTEMPTS = 10;
    let pendingBackgroundSeq = 0;
    const REASONING_LEVELS = [
        { value: "none", label: "关" },
        { value: "low", label: "低" },
        { value: "medium", label: "中" },
        { value: "high", label: "高" },
    ];
    const ids = ["tool-catalog", "skill-catalog", "skill-total", "reference-summary", "reference-count", "source-caption", "workspace-note", "context-usage", "context-meter", "context-fill", "conversation", "conversation-status", "conversation-title", "edit-title", "title-input", "save-title", "cancel-title", "conversation-list", "conversation-total", "load-more-conversations", "chat-scroll", "chat-inner", "welcome", "composer", "composer-files", "composer-guidance", "question", "attach-files", "thinking-control", "thinking-toggle", "thinking-slider-panel", "send-button", "stop-button", "new-chat", "file-picker", "close-picker", "cancel-picker", "add-picker", "file-search", "file-list", "picker-count", "picker-total", "rail-add-files", "welcome-add-files", "toggle-rail", "close-rail", "rail-backdrop", "reference-panel", "jump-latest", "export-chat", "new-chat-dialog", "cancel-new-chat", "confirm-new-chat", "mermaid-preview-dialog", "mermaid-preview-canvas", "mermaid-zoom-out", "mermaid-zoom-reset", "mermaid-zoom-in", "mermaid-preview-fullscreen", "mermaid-preview-download", "mermaid-preview-copy", "close-mermaid-preview", "toast"];
    const els = Object.fromEntries(ids.map(id => [id, document.getElementById(id)]));
    const state = {
        conversationFiles: [], transcript: [], skillCatalog: [], conversationId: null, conversationTitle: "文档研究",
        conversations: [], conversationPage: 0, conversationTotal: 0, conversationVersion: 0,
        conversationController: null, conversationLoadVersion: 0, conversationLoading: false,
        conversationDetailLoading: false, conversationLoadTarget: null, renderedRun: null, titleEditing: false,
        pickerFiles: new Map(), pickerSelection: new Set(), pickerPage: 1, pickerTotal: 0,
        pickerLoading: false, pickerVersion: 0, pickerController: null,
        controller: null, currentRun: null, backgroundRuns: new Map(), titleWatchers: new Map(), searchTimer: null, toastTimer: null,
        suggestionsController: null, suggestionsVersion: 0,
        mermaidPreview: { svg: "", source: "", zoom: 1, baseWidth: 720, fullscreen: false, nativeFullscreen: false },
        followOutput: true, scrollFrame: null, hasStarted: false,
        thinkingEnabled: false, thinkingLevel: "none", thinkingPanelOpen: false,
    };
    const COPY_ICON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
    const CHECK_ICON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>';
    const FOLLOW_UP_ARROW_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 7h10v10"/><path d="M7 17 17 7"/></svg>';
    const CODE_ICON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>';
    const DIAGRAM_ICON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/><path d="M10 6.5h4a3.5 3.5 0 0 1 3.5 3.5v4"/></svg>';
    const ZOOM_ICON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>';
    const DOWNLOAD_ICON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>';
    const EXIT_FULLSCREEN_ICON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="4 14 10 14 10 20"/><polyline points="20 10 14 10 14 4"/><line x1="14" y1="10" x2="21" y2="3"/><line x1="3" y1="21" x2="10" y2="14"/></svg>';
    const MERMAID_SCRIPT_URL = "/ui/vendor/mermaid/mermaid.min.js";
    const MERMAID_CACHE_LIMIT = 80;
    const mermaidSvgCache = new Map();
    const mermaidInFlight = new Map();
    let mermaidLoadPromise = null;
    let mermaidInitialized = false;
    let mermaidRenderSeq = 0;
    const icon = name => { const node = document.createElement("i"); node.setAttribute("data-lucide", name); return node; };
    const refreshIcons = () => window.lucide?.createIcons({ attrs: { "stroke-width": 1.6, "aria-hidden": "true" } });
    const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
    const redactImageData = value => String(value ?? "").replace(/data:image\/[a-z0-9.+-]+;base64,[a-z0-9+/=\r\n]+/gi, "[image data hidden]");
    function sanitizeEventValue(value) {
        if (typeof value === "string") return redactImageData(value);
        if (Array.isArray(value)) return value.map(sanitizeEventValue);
        if (!value || typeof value !== "object") return value;
        return Object.fromEntries(Object.entries(value)
            .filter(([key]) => key !== "data_url")
            .map(([key, item]) => [key, sanitizeEventValue(item)]));
    }
    const toolInfo = name => TOOLS.find(item => item[0] === name) || SYSTEM_TOOLS.find(item => item[0] === name);
    const toolIcon = name => toolInfo(name)?.[2] || "wrench";
    const toolLabel = name => toolInfo(name)?.[1] || name || "准备调用工具";
    const reducedMotion = () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;

    function toast(text) {
        clearTimeout(state.toastTimer);
        els.toast.textContent = text;
        els.toast.classList.remove("hidden");
        state.toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 3200);
    }
    function setStatus(text, stateName = "idle") {
        els["conversation-status"].textContent = text;
        els["conversation-status"].dataset.state = stateName;
        els["workspace-note"].dataset.state = stateName;
    }
    function setConversationTitle(title) {
        state.conversationTitle = String(title || "文档研究").trim() || "文档研究";
        els["conversation-title"].textContent = state.conversationTitle;
        if (!state.titleEditing) els["title-input"].value = state.conversationTitle;
        els["edit-title"].disabled = !state.conversationId || isCurrentConversationBusy();
    }
    function backgroundRunFor(conversationId = state.conversationId) {
        return conversationId ? state.backgroundRuns.get(conversationId) || null : null;
    }
    function isRunVisible(run) {
        return !!run && !run.detached && state.currentRun === run;
    }
    function isCurrentConversationBusy() {
        return !!state.controller || !!backgroundRunFor();
    }
    function activeBackgroundRunCount() {
        let count = 0;
        for (const run of state.backgroundRuns.values()) {
            if (run && !run.discarded && !run.terminal && !run.finishedInBackground) count += 1;
        }
        return count;
    }
    function isDocumentHidden() {
        return typeof document !== "undefined" && (document.visibilityState === "hidden" || document.hidden === true);
    }
    function scheduleTimer(callback, delayMs) {
        const fn = typeof window !== "undefined" && typeof window.setTimeout === "function" ? window.setTimeout : setTimeout;
        return fn(callback, delayMs);
    }
    function clearTimer(timerId) {
        if (timerId == null) return;
        const fn = typeof window !== "undefined" && typeof window.clearTimeout === "function" ? window.clearTimeout : clearTimeout;
        fn(timerId);
    }
    function detachCurrentRun() {
        const run = state.currentRun;
        if (!run) return;
        run.detached = true;
        state.renderedRun = run;
        run.followOutput = state.followOutput;
        run.scrollTop = els["chat-scroll"].scrollTop;
        run.transcript = state.transcript.map(item => ({ ...item }));
        run.conversationFiles = state.conversationFiles.map(file => ({ ...file }));
        run.hasStarted = state.hasStarted;
        run.title = state.conversationTitle;
        if (run.conversationId) {
            state.backgroundRuns.set(run.conversationId, run);
        } else {
            // 尚未收到 conversation_id 的流也计入后台并发配额
            run.tempBackgroundKey ||= `bg-pending-${++pendingBackgroundSeq}`;
            state.backgroundRuns.set(run.tempBackgroundKey, run);
        }
        state.currentRun = null;
        state.controller = null;
        syncComposer();
        return run;
    }
    function cacheRenderedRun() {
        const run = state.renderedRun;
        state.renderedRun = null;
        if (!run || run.chatFragment || run.discarded) return;
        if (run.view.article?.parentNode !== els["chat-inner"]) return;
        run.followOutput = state.followOutput;
        run.scrollTop = els["chat-scroll"].scrollTop;
        run.chatFragment = document.createDocumentFragment();
        while (els["chat-inner"].firstChild) run.chatFragment.append(els["chat-inner"].firstChild);
    }
    function setTitleEditor(open) {
        state.titleEditing = open;
        els["conversation-title"].classList.toggle("hidden", open);
        els["edit-title"].classList.toggle("hidden", open);
        els["title-input"].classList.toggle("hidden", !open);
        els["save-title"].classList.toggle("hidden", !open);
        els["cancel-title"].classList.toggle("hidden", !open);
        if (open) {
            els["title-input"].value = state.conversationTitle;
            els["title-input"].focus();
            els["title-input"].select();
        }
    }
    function loadThinkingPreference() {
        try {
            const raw = window.localStorage?.getItem(THINKING_STORAGE_KEY);
            if (!raw) return;
            const parsed = JSON.parse(raw);
            if (parsed && typeof parsed === "object") {
                state.thinkingEnabled = Boolean(parsed.enabled);
                if (REASONING_LEVELS.some(item => item.value === parsed.level)) {
                    state.thinkingLevel = parsed.level;
                }
            }
        } catch {}
    }
    function saveThinkingPreference() {
        try {
            window.localStorage?.setItem(THINKING_STORAGE_KEY, JSON.stringify({
                enabled: state.thinkingEnabled,
                level: state.thinkingLevel,
            }));
        } catch {}
    }
    function renderThinkingControl() {
        const control = els["thinking-control"];
        if (!control) return;
        const idx = Math.max(0, REASONING_LEVELS.findIndex(item => item.value === state.thinkingLevel));
        const active = REASONING_LEVELS[idx] || REASONING_LEVELS[0];
        const isLit = state.thinkingEnabled && active.value !== "none";
        control.dataset.active = String(isLit);
        control.dataset.open = String(state.thinkingPanelOpen);
        control.dataset.selected = String(state.thinkingEnabled);
        if (els["thinking-toggle"]) {
            els["thinking-toggle"].setAttribute("aria-expanded", String(state.thinkingPanelOpen));
            els["thinking-toggle"].title = state.thinkingEnabled
                ? `思考强度：${active.label}（${active.value}）；点击展开调整`
                : "点击设置思考强度（当前跟随系统设置）";
        }
        if (els["thinking-slider-panel"]) {
            els["thinking-slider-panel"].hidden = !state.thinkingPanelOpen;
            els["thinking-slider-panel"].classList.remove("is-dragging");
            els["thinking-slider-panel"].style.setProperty("--seg-pos", String(idx));
        }
        control.querySelectorAll(".thinking-tick").forEach(btn => {
            const isSelected = state.thinkingEnabled && btn.dataset.level === active.value;
            btn.classList.toggle("is-active", isSelected);
            btn.setAttribute("aria-checked", String(isSelected));
        });
    }
    function setThinkingPanelOpen(open) {
        const next = Boolean(open);
        if (state.thinkingPanelOpen === next) return;
        state.thinkingPanelOpen = next;
        renderThinkingControl();
    }
    function setThinkingPreference(enabled, level = state.thinkingLevel) {
        state.thinkingEnabled = Boolean(enabled);
        if (REASONING_LEVELS.some(item => item.value === level)) {
            state.thinkingLevel = level;
        }
        saveThinkingPreference();
        renderThinkingControl();
    }
    function syncComposer() {
        const running = !!state.controller;
        const backgroundRun = backgroundRunFor();
        const busy = running || !!backgroundRun;
        const loadingConversation = state.conversationDetailLoading;
        const hasQuestion = !!els.question.value.trim();
        els["send-button"].disabled = busy || loadingConversation || !hasQuestion;
        els["send-button"].classList.toggle("hidden", running);
        els["stop-button"].classList.toggle("hidden", !running);
        for (const id of ["attach-files", "rail-add-files", "welcome-add-files"]) els[id].disabled = busy;
        if (els["thinking-toggle"]) els["thinking-toggle"].disabled = busy;
        if (busy && state.thinkingPanelOpen) setThinkingPanelOpen(false);
        els["thinking-slider-panel"]?.classList.toggle("is-disabled", busy);
        els["thinking-control"]?.querySelectorAll(".thinking-tick").forEach(button => { button.disabled = busy; });
        els["export-chat"].disabled = running || !state.transcript.length;
        els["composer-guidance"].textContent = running ? "正在查阅资料；你可以随时停止研究" : backgroundRun ? "该对话仍在后台研究；完成后会自动载入回答" : loadingConversation ? "正在载入历史对话" : state.conversationFiles.length ? `已引用 ${state.conversationFiles.length} 份文档，可继续追问` : "添加文档后，即可开始有据可循的研究";
        els["send-button"].title = !hasQuestion ? "请输入研究问题" : !state.conversationFiles.length ? "先选择研究文档" : "发送问题（Ctrl / ⌘ + Enter）";
        els["edit-title"].disabled = busy || loadingConversation || !state.conversationId;
        els["chat-inner"].querySelectorAll(".follow-up-item").forEach(button => { button.disabled = busy || loadingConversation; });
    }
    function resizeQuestion() {
        els.question.style.height = "auto";
        els.question.style.height = `${Math.min(160, Math.max(64, els.question.scrollHeight))}px`;
    }
    function removeFile(id) {
        if (state.controller) return;
        if (state.hasStarted && state.conversationFiles.find(file => file.file_id === id)?.available !== false) return;
        state.conversationFiles = state.conversationFiles.filter(file => file.file_id !== id);
        renderReferences();
    }
    function removeButton(file) {
        const button = document.createElement("button");
        button.type = "button"; button.className = "icon-button";
        button.setAttribute("aria-label", `移除 ${file.file_name || file.file_id}`);
        button.append(icon("x")); button.addEventListener("click", () => removeFile(file.file_id));
        return button;
    }
    function renderReferenceSummary() {
        els["reference-summary"].replaceChildren();
        els["reference-count"].textContent = `${state.conversationFiles.length} / 20`;
        if (!state.conversationFiles.length) {
            const empty = document.createElement("div"); empty.className = "ref-empty";
            const line = document.createElement("p"); line.textContent = "好的研究，从一份资料开始。";
            empty.append(line); els["reference-summary"].append(empty);
        }
        for (const file of state.conversationFiles) {
            const item = document.createElement("div"); item.className = "ref-item"; item.title = file.file_name || file.file_id;
            const copy = document.createElement("div");
            const name = document.createElement("strong"); name.textContent = file.file_name || file.file_id;
            const detail = document.createElement("span"); detail.textContent = file.available === false ? "PDF · 文件不可用" : "PDF · 已处理完成";
            copy.append(name, detail); item.append(icon("file-text"), copy);
            if (!state.hasStarted) item.append(removeButton(file));
            else { const check = icon("check"); check.setAttribute("title", "持续引用"); item.append(check); }
            els["reference-summary"].append(item);
        }
        els["source-caption"].textContent = state.hasStarted ? "资料在本次对话持续引用。更换资料范围，请开启新研究。" : "选择已处理完成的 PDF，建立本次研究的资料范围。";
        els["welcome-add-files"].querySelector("span").textContent = state.conversationFiles.length ? `已选 ${state.conversationFiles.length} 份 · 继续添加` : "选择研究文档";
    }
    function renderComposerFiles() {
        els["composer-files"].replaceChildren();
        for (const file of state.conversationFiles) {
            const chip = document.createElement("span"); chip.className = "pending-chip"; chip.title = file.file_name || file.file_id;
            const label = document.createElement("span"); label.textContent = file.file_name || file.file_id;
            chip.append(icon("file-text"), label);
            if (!state.hasStarted) chip.append(removeButton(file));
            els["composer-files"].append(chip);
        }
    }
    function renderReferences() { renderReferenceSummary(); renderComposerFiles(); syncComposer(); refreshIcons(); }
    function renderCatalog() {
        const toolTotal = document.getElementById("tool-total");
        if (toolTotal) toolTotal.textContent = String(TOOLS.length);
        for (const [name, label, iconName] of TOOLS) {
            const row = document.createElement("div"); row.className = "catalog-row"; row.dataset.tool = name; row.title = name;
            const text = document.createElement("span"); text.textContent = label;
            row.append(icon(iconName), text); els["tool-catalog"].append(row);
        }
    }
    function renderSkillCatalog(skills = state.skillCatalog) {
        els["skill-catalog"].replaceChildren();
        const entries = skills.filter(skill => skill && typeof skill === "object" && String(skill.name || "").trim());
        els["skill-total"].textContent = String(entries.length);
        if (!entries.length) {
            const empty = document.createElement("p"); empty.className = "skill-catalog-empty"; empty.textContent = "\u6682\u65e0\u53ef\u7528 Skill";
            els["skill-catalog"].append(empty); return;
        }
        for (const skill of entries) {
            const row = document.createElement("article"); row.className = "skill-catalog-row";
            const name = document.createElement("strong"); name.className = "skill-catalog-name"; name.textContent = redactImageData(skill.name);
            const description = document.createElement("p"); description.className = "skill-catalog-description"; description.textContent = redactImageData(skill.description || "");
            row.append(name, description); els["skill-catalog"].append(row);
        }
    }
    async function loadSkillCatalog() {
        try {
            const response = await fetch("/agent/skills", { credentials: "same-origin" });
            if (!response.ok) throw new Error(`Skill catalog request failed (${response.status})`);
            const data = await response.json();
            const skills = Array.isArray(data) ? data : Array.isArray(data?.items) ? data.items : Array.isArray(data?.skills) ? data.skills : [];
            state.skillCatalog = skills.filter(skill => skill && typeof skill === "object").map(skill => ({
                name: redactImageData(skill.name), description: redactImageData(skill.description || ""),
            }));
        } catch {
            state.skillCatalog = [];
        }
        renderSkillCatalog();
        return state.skillCatalog;
    }
    function markTool(name) {
        [...els["tool-catalog"].children].find(row => row.dataset.tool === name)?.classList.add("used");
    }
    function markRunTool(run, name) {
        if (!name) return;
        run.toolNames ||= new Set();
        run.toolNames.add(name);
        if (isRunVisible(run)) markTool(name);
    }
    function createMessage(role, text) {
        els.welcome.classList.add("hidden");
        const article = document.createElement("article"); article.className = `message ${role}`;
        const meta = document.createElement("div"); meta.className = "message-meta";
        meta.append(icon(role === "user" ? "user-round" : "book-open"), document.createTextNode(role === "user" ? "你" : "析卷 AI"));
        const bubble = document.createElement("div"); bubble.className = "bubble"; bubble.textContent = redactImageData(text || "");
        article.append(meta, bubble); els["chat-inner"].append(article);
        refreshIcons(); scrollToBottom(); return { article, bubble };
    }
    function snapshotFiles(files) {
        if (!Array.isArray(files)) return [];
        return files.map(item => {
            const file = typeof item === "string" ? { file_id: item } : item;
            if (!file || typeof file !== "object") return null;
            const fileId = String(file.file_id || "").trim();
            if (!fileId) return null;
            const fallback = state.conversationFiles.find(candidate => candidate.file_id === fileId);
            const pages = Array.isArray(file.pages) ? file.pages.map(Number).filter(Number.isFinite) : [];
            return { file_id: fileId, file_name: redactImageData(file.file_name || fallback?.file_name || fileId), ...(pages.length ? { pages } : {}) };
        }).filter(Boolean);
    }
    function renderMessageFileRefs(article, files) {
        const snapshots = snapshotFiles(files);
        if (!snapshots.length) return snapshots;
        const refs = document.createElement("div"); refs.className = "message-file-refs";
        for (const file of snapshots) {
            const item = document.createElement("span"); item.className = "message-file-ref"; item.append(icon("file-text"));
            const label = document.createElement("span"); label.textContent = file.file_name; item.append(label);
            if (file.pages?.length) {
                const pages = document.createElement("span"); pages.className = "message-file-pages"; pages.textContent = `\u7b2c ${file.pages.join("\u3001")} \u9875`;
                item.append(pages);
            }
            refs.append(item);
        }
        article.append(refs); refreshIcons(); return snapshots;
    }
    function createAssistantMessage() {
        const view = createMessage("assistant", "");
        const progress = document.createElement("div"); progress.className = "research-status"; progress.dataset.phase = "reading";
        const bars = document.createElement("span"); bars.className = "activity-bars"; bars.setAttribute("aria-hidden", "true");
        bars.append(document.createElement("i"), document.createElement("i"), document.createElement("i"));
        const progressText = document.createElement("span"); progressText.textContent = "正在理解问题";
        const elapsed = document.createElement("span"); elapsed.className = "elapsed";
        progress.append(bars, progressText, elapsed);
        const answer = document.createElement("div"); answer.className = "answer-text";
        const evidence = document.createElement("div"); evidence.className = "evidence";
        const evidenceDetails = document.createElement("details"); evidenceDetails.className = "research-evidence"; evidenceDetails.open = false;
        const evidenceSummary = document.createElement("summary"); evidenceSummary.append(icon("route"), document.createTextNode("研究过程"));
        const evidenceCount = document.createElement("span"); evidenceCount.className = "evidence-count"; evidenceSummary.append(evidenceCount);
        evidenceSummary.addEventListener("click", () => { view.evidenceTouched = true; });
        evidenceDetails.append(evidenceSummary, evidence);
        view.bubble.replaceChildren(progress, evidenceDetails, answer);
        Object.assign(view, { answer, evidence, evidenceDetails, evidenceCount, progress, progressText, elapsed, thinkingRounds: new Map() });
        return view;
    }
    function setRunPhase(run, text) { if (run.view.progressText) run.view.progressText.textContent = text; }
    function appendThinking(run, event) {
        const view = run.view;
        if (!view.thinkingDetails) {
            const details = document.createElement("details"); details.className = "thinking-details";
            const summary = document.createElement("summary"); summary.className = "thinking-summary"; summary.textContent = "思考过程";
            const body = document.createElement("div"); body.className = "thinking-body";
            details.append(summary, body); view.bubble.insertBefore(details, view.evidenceDetails);
            view.thinkingDetails = details; view.thinkingBody = body;
        }
        const round = event.round ?? 0;
        let segment = view.thinkingRounds.get(round);
        if (!segment) { segment = document.createElement("div"); segment.className = "thinking-round"; view.thinkingRounds.set(round, segment); view.thinkingBody.append(segment); }
        const text = redactImageData(event.text || "");
        if (event.separate && segment.textContent && !segment.textContent.endsWith("\n")) segment.textContent += "\n\n";
        segment.textContent += text; scrollToBottom(false, run);
    }
    function archiveInterimAnswerToThinking(run, round) {
        if (!run?.answerText) return;
        const interim = run.answerText.trim();
        run.answerText = "";
        run.answerRound = null;
        run.renderScheduled = false;
        renderStreamingAnswer(run, { final: false });
        if (interim) appendThinking(run, { round: round ?? 0, text: interim, separate: true });
    }
    function appendSkillActivation(run, skill) {
        if (!skill || typeof skill !== "object") return;
        const activation = document.createElement("section"); activation.className = "skill-activation";
        const name = document.createElement("strong"); name.className = "skill-activation-name"; name.textContent = redactImageData(skill.name || "Skill");
        activation.append(name);
        if (skill.description) {
            const description = document.createElement("p"); description.className = "skill-activation-description"; description.textContent = redactImageData(skill.description);
            activation.append(description);
        }
        if (Array.isArray(skill.allowed_tools) && skill.allowed_tools.length) {
            const rawNames = skill.allowed_tools.filter(name => typeof name === "string").map(redactImageData);
            const tools = document.createElement("div"); tools.className = "skill-activation-tools";
            tools.textContent = `已启用工具：${rawNames.map(toolLabel).join(" · ")}`;
            tools.title = rawNames.join(" · ");
            activation.append(tools);
        }
        run.view.evidence.append(activation); scrollToBottom(false, run);
    }
    function createToolCard(run, event) {
        const slot = `slot:${event.round ?? 0}:${event.index ?? 0}`;
        const callId = event.tool_call_id || event.id;
        const key = callId || slot;
        // 错误结果可能没有 index；此时只能按调用 ID 查找，不能误落到第一个工具。
        let card = run.toolCards.get(key) || (event.index != null ? run.toolCards.get(slot) : null);
        if (card) { run.toolCards.set(key, card); return card; }
        const details = document.createElement("details"); details.className = "tool-card"; details.dataset.running = "true";
        const summary = document.createElement("summary");
        const glyph = document.createElement("span"); glyph.className = "tool-glyph"; glyph.append(icon(toolIcon(event.name)));
        const label = document.createElement("span"); label.className = "tool-name"; label.textContent = toolLabel(event.name);
        const toolId = document.createElement("code"); toolId.className = "tool-id"; toolId.textContent = event.name || "";
        const status = document.createElement("span"); status.className = "tool-state"; status.textContent = "执行中";
        summary.append(glyph, label, toolId, status);
        const body = document.createElement("div"); body.className = "tool-body";
        const args = document.createElement("details"); args.className = "tool-subdetail"; args.open = true;
        const argsSummary = document.createElement("summary"); argsSummary.textContent = "调用参数";
        const argsPre = document.createElement("pre"); args.append(argsSummary, argsPre); body.append(args);
        details.append(summary, body); run.view.evidence.append(details);
        card = { details, glyph, label, toolId, status, argsPre, body, name: event.name || "" };
        run.toolCards.set(key, card); if (event.index != null || !callId) run.toolCards.set(slot, card);
        run.view.evidenceCount.textContent = `${run.view.evidence.querySelectorAll(".tool-card").length} 次工具调用`;
        markRunTool(run, event.name); refreshIcons(); scrollToBottom(false, run); return card;
    }
    function parseResult(raw) { try { return JSON.parse(raw); } catch { return raw; } }
    function showToolResult(run, event) {
        const card = createToolCard(run, event);
        const parsed = parseResult(redactImageData(event.content));
        const failed = !!(parsed && typeof parsed === "object" && parsed.error);
        card.details.dataset.running = "false"; card.status.textContent = failed ? "未完成" : "已完成"; card.status.classList.toggle("fail", failed);
        const result = document.createElement("details"); result.className = "tool-subdetail";
        const summary = document.createElement("summary");
        summary.textContent = event.name === "activate_skill" || event.name === "calculator" ? "执行结果" : "检索结果";
        const pre = document.createElement("pre"); pre.textContent = typeof parsed === "string" ? parsed : JSON.stringify(parsed, null, 2);
        result.append(summary, pre); card.body.append(result);
        if (Array.isArray(event.images) && event.images.length) {
            const grid = document.createElement("div"); grid.className = "page-grid";
            for (const data of event.images) {
                let attachment;
                try { attachment = new URL(data.url, window.location.href); } catch { continue; }
                if (!/^https?:$/.test(attachment.protocol) || attachment.origin !== window.location.origin) continue;
                const figure = document.createElement("figure"); figure.className = "page-figure";
                const image = document.createElement("img"); image.setAttribute("src", data.url); image.alt = `${data.file_name || "PDF"} 第 ${data.page} 页`; image.loading = "lazy";
                const caption = document.createElement("figcaption"); caption.textContent = `${data.file_name || data.file_id || "PDF"} · 第 ${data.page} 页`;
                figure.append(image, caption); grid.append(figure);
            }
            card.body.append(grid);
        }
        refreshIcons(); scrollToBottom(false, run);
    }
    function appendEvidenceNote(run, text) {
        const note = document.createElement("div"); note.className = "evidence-note";
        note.append(icon("check"), document.createTextNode(text)); run.view.evidence.append(note); refreshIcons(); scrollToBottom(false, run);
    }
    function updateCompaction(run, event) {
        if (event.task_id && event.task_id < (run.compactionTaskId || 0)) return;
        run.compactionTaskId = event.task_id || run.compactionTaskId || 0;
        const status = event.state || "completed";
        if (status === "skipped" || status === "cancelled") { run.compactionNote?.remove(); run.compactionNote = null; return; }
        const labels = { started: "正在后台整理较早的工具结果，可继续研究", waiting: "正在等待后台整理完成，以满足上下文预算", completed: "较早的工具结果已整理为对话记忆" };
        if (!labels[status]) return;
        if (!run.compactionNote) {
            const note = document.createElement("div"); note.className = "evidence-note context-note";
            note.setAttribute("role", "status"); note.setAttribute("aria-live", "polite");
            run.view.evidence.append(note); run.compactionNote = note;
        }
        run.compactionNote.dataset.state = status;
        run.compactionNote.replaceChildren(icon("notebook-pen"), document.createTextNode(labels[status]));
        refreshIcons(); scrollToBottom(false, run);
    }
    function clearPendingCompaction(run) {
        if (run.compactionNote && run.compactionNote.dataset.state !== "completed") { run.compactionNote.remove(); run.compactionNote = null; }
    }
    function showError(run, text) {
        run.failed = true;
        const note = document.createElement("div"); note.className = "error-note"; note.setAttribute("role", "alert"); note.textContent = text || "研究暂时中断，请重试。";
        if (run.question) {
            const retry = document.createElement("button"); retry.type = "button"; retry.className = "quiet-button"; retry.textContent = "重新尝试";
            retry.addEventListener("click", () => { if (state.controller) return; els.question.value = run.question; resizeQuestion(); syncComposer(); els.composer.requestSubmit(); });
            note.append(retry);
        }
        run.view.evidence.append(note);
        if (!run.view.evidenceTouched) run.view.evidenceDetails.open = true;
        refreshIcons(); scrollToBottom(false, run);
    }
    // 阅读旧消息时保留当前位置；只在用户跟随输出时滚动，合并同一帧的 token 更新。
    function scrollToBottom(force = false, run = null) {
        if (run && !isRunVisible(run)) return;
        if (force) state.followOutput = true;
        if (!state.followOutput || state.scrollFrame) return;
        state.scrollFrame = requestAnimationFrame(() => {
            state.scrollFrame = null;
            if (state.followOutput) els["chat-scroll"].scrollTop = els["chat-scroll"].scrollHeight;
        });
    }
    // 只解析常用 Markdown 结构；所有模型文本先转义，绝不执行原始 HTML。
    function renderAnswer(text, { streaming = false } = {}) {
        const rawText = String(text).replace(/\r\n/g, "\n");
        const inline = value => {
            const code = [];
            let escaped = escapeHtml(value).replace(/`([^`]+)`/g, (_, content) => { code.push(`<code>${content}</code>`); return `\u0000${code.length - 1}\u0000`; });
            escaped = escaped.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
            return escaped.replace(/\u0000(\d+)\u0000/g, (_, index) => code[Number(index)] || "");
        };
        const lines = rawText.split("\n");
        const html = []; let paragraph = [], list = [], listTag = "", fence = null;
        const flush = () => {
            if (paragraph.length) { html.push(`<p>${paragraph.map(inline).join("<br>")}</p>`); paragraph = []; }
            if (list.length) { html.push(`<${listTag}>${list.map(item => `<li>${inline(item)}</li>`).join("")}</${listTag}>`); list = []; listTag = ""; }
        };
        const cells = line => {
            const source = line.trim(); const result = []; let cell = "", ticks = 0;
            for (let position = 0; position < source.length; position++) {
                const char = source[position];
                if (char === "\\" && /[|\\]/.test(source[position + 1] || "")) { cell += source[++position]; continue; }
                if (char === "`") {
                    let count = 1; while (source[position + count] === "`") count++;
                    if (!ticks) ticks = count; else if (ticks === count) ticks = 0;
                    cell += "`".repeat(count); position += count - 1; continue;
                }
                if (char === "|" && !ticks) { result.push(cell.trim()); cell = ""; }
                else cell += char;
            }
            result.push(cell.trim());
            if (source.startsWith("|") && result[0] === "") result.shift();
            if (source.endsWith("|") && result.at(-1) === "") result.pop();
            return result;
        };
        const codeBlock = linesList => `<div class="code-block"><button type="button" class="code-copy-button" aria-label="复制代码" title="复制代码">${COPY_ICON_SVG}<span>复制</span></button><pre><code>${escapeHtml(linesList.join("\n"))}</code></pre></div>`;
        const mermaidBlock = linesList => {
            const source = linesList.join("\n");
            const cached = mermaidSvgCache.get(source);
            const blockState = cached ? (cached.svg ? "ready" : "error") : "pending";
            const viewMode = blockState === "error" ? "source" : "diagram";
            const stageHtml = blockState === "ready"
                ? cached.svg
                : '<div class="mermaid-loading">正在渲染 Mermaid 图表…</div>';
            const readyOnlyDisabled = blockState !== "ready" ? " disabled" : "";
            return `<div class="mermaid-block" data-state="${blockState}" data-view="${viewMode}">`
                + `<div class="mermaid-header">`
                + `<span class="mermaid-label">${DIAGRAM_ICON_SVG}<span>Mermaid 图表</span></span>`
                + `<div class="mermaid-actions">`
                + `<button type="button" class="mermaid-action-btn" data-mermaid-action="toggle" aria-pressed="false" title="查看源码"${readyOnlyDisabled}>${CODE_ICON_SVG}<span>源码</span></button>`
                + `<button type="button" class="mermaid-action-btn" data-mermaid-action="zoom" title="放大查看"${readyOnlyDisabled}>${ZOOM_ICON_SVG}<span>放大</span></button>`
                + `<button type="button" class="mermaid-action-btn" data-mermaid-action="download" title="下载 SVG"${readyOnlyDisabled}>${DOWNLOAD_ICON_SVG}<span>下载 SVG</span></button>`
                + `<button type="button" class="mermaid-action-btn" data-mermaid-action="copy" aria-label="复制 Mermaid 源码" title="复制源码">${COPY_ICON_SVG}<span>复制</span></button>`
                + `</div></div>`
                + `<div class="mermaid-stage" data-mermaid-stage${blockState === "ready" ? ' title="点击放大查看"' : ""}>${stageHtml}</div>`
                + `<div class="mermaid-source"><pre><code>${escapeHtml(source)}</code></pre></div>`
                + `<div class="mermaid-error${blockState === "error" ? "" : " hidden"}">图表语法暂无法渲染，已自动展示源码</div>`
                + `</div>`;
        };
        let fenceLang = "";
        for (let i = 0; i < lines.length; i++) {
            const line = lines[i];
            if (!fence && /^\s*```/.test(line)) {
                flush();
                const match = line.match(/^\s*```([^\s`]*)/);
                fenceLang = (match?.[1] || "").trim().toLowerCase();
                fence = [];
                continue;
            }
            if (fence && /^\s*```\s*$/.test(line)) {
                flush();
                if (fenceLang === "mermaid" && fence.join("\n").trim()) html.push(mermaidBlock(fence));
                else html.push(codeBlock(fence));
                fence = null;
                fenceLang = "";
                continue;
            }
            if (fence) { fence.push(line); continue; }
            if (!line.trim()) { flush(); continue; }
            if (line.includes("|") && i + 1 < lines.length && /^\s*\|?\s*:?-{3,}:?\s*\|/.test(lines[i + 1])) {
                flush(); const start = i; const headings = cells(line); const separators = cells(lines[++i]);
                const rows = [];
                while (i + 1 < lines.length && lines[i + 1].includes("|") && lines[i + 1].trim()) rows.push(cells(lines[++i]));
                const atTrailingLine = streaming && i === lines.length - 1 && !rawText.endsWith("\n");
                const validSeparators = separators.length === headings.length && separators.every(cell => /^:?-{3,}:?$/.test(cell));
                if (!validSeparators) {
                    const partialSeparator = atTrailingLine && !rows.length && separators.length <= headings.length
                        && separators.slice(0, -1).every(cell => /^:?-{3,}:?$/.test(cell))
                        && /^:?-*:?$/.test(separators.at(-1) || "");
                    if (partialSeparator) { paragraph.push(lines[start], lines[i]); continue; }
                    html.push(`<pre>${escapeHtml(lines.slice(start, i + 1).join("\n"))}</pre>`); continue;
                }
                const completedRows = atTrailingLine && rows.length ? rows.slice(0, -1) : rows;
                const trailingRow = atTrailingLine && rows.length ? rows.at(-1) : null;
                const invalidRow = completedRows.some(row => row.length !== headings.length)
                    || (trailingRow ? trailingRow.length > headings.length : false);
                if (invalidRow) {
                    html.push(`<pre>${escapeHtml(lines.slice(start, i + 1).join("\n"))}</pre>`); continue;
                }
                html.push(`<div class="answer-table"><table><thead><tr>${headings.map(cell => `<th scope="col">${inline(cell)}</th>`).join("")}</tr></thead><tbody>${rows.map(row => `<tr>${headings.map((_, index) => `<td>${inline(row[index] || "")}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`); continue;
            }
            const heading = line.match(/^(#{1,6})\s+(.+)$/);
            if (heading) { flush(); const level = Math.min(4, heading[1].length + 1); html.push(`<h${level}>${inline(heading[2])}</h${level}>`); continue; }
            if (/^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(line)) { flush(); html.push("<hr>"); continue; }
            const item = line.match(/^\s*(?:([-*])|\d+[.)])\s+(.+)$/);
            if (item) { const tag = item[1] ? "ul" : "ol"; if (paragraph.length || (listTag && listTag !== tag)) flush(); listTag = tag; list.push(item[2]); continue; }
            if (line.startsWith("> ")) { flush(); html.push(`<blockquote>${inline(line.slice(2))}</blockquote>`); continue; }
            if (list.length) flush(); paragraph.push(line);
        }
        flush();
        if (fence) {
            if (!streaming && fenceLang === "mermaid" && fence.join("\n").trim()) html.push(mermaidBlock(fence));
            else html.push(codeBlock(fence));
        }
        return html.join("");
    }
    function setMermaidCache(source, entry) {
        if (mermaidSvgCache.has(source)) mermaidSvgCache.delete(source);
        mermaidSvgCache.set(source, entry);
        if (mermaidSvgCache.size > MERMAID_CACHE_LIMIT) {
            const oldestKey = mermaidSvgCache.keys().next().value;
            if (oldestKey !== undefined) mermaidSvgCache.delete(oldestKey);
        }
    }
    function initMermaid(lib) {
        if (mermaidInitialized || !lib || typeof lib.initialize !== "function") return lib;
        lib.initialize({
            startOnLoad: false,
            securityLevel: "strict",
            suppressErrorRendering: true,
            theme: "base",
            fontFamily: 'Nunito, "Microsoft YaHei", "PingFang SC", sans-serif',
            themeVariables: {
                fontSize: "14px",
                background: "#ffffff",
                primaryColor: "#eaf1e9",
                primaryTextColor: "#24382e",
                primaryBorderColor: "#8ea997",
                secondaryColor: "#f4f6f2",
                secondaryTextColor: "#24382e",
                secondaryBorderColor: "#cbd5ca",
                tertiaryColor: "#fcfdfa",
                tertiaryTextColor: "#24382e",
                tertiaryBorderColor: "#cbd5ca",
                lineColor: "#506c5c",
                textColor: "#24382e",
                mainBkg: "#eaf1e9",
                nodeBorder: "#7a9a86",
                clusterBkg: "#f6f8f4",
                clusterBorder: "#cbd5ca",
                edgeLabelBackground: "#fcfdfa",
                actorBkg: "#eaf1e9",
                actorBorder: "#7a9a86",
                actorTextColor: "#24382e",
                signalColor: "#355343",
                signalTextColor: "#24382e",
                noteBkgColor: "#f7f5e8",
                noteBorderColor: "#d3caa3",
                noteTextColor: "#3b3722",
            },
            flowchart: { htmlLabels: true, curve: "basis", useMaxWidth: true },
            sequence: { useMaxWidth: true },
        });
        mermaidInitialized = true;
        return lib;
    }
    function ensureMermaid() {
        if (window.mermaid && typeof window.mermaid.render === "function") {
            return Promise.resolve(initMermaid(window.mermaid));
        }
        if (mermaidLoadPromise) return mermaidLoadPromise;
        mermaidLoadPromise = new Promise((resolve, reject) => {
            const existing = document.querySelector(`script[src="${MERMAID_SCRIPT_URL}"]`);
            if (existing) {
                if (window.mermaid && typeof window.mermaid.render === "function") {
                    resolve(initMermaid(window.mermaid));
                    return;
                }
                existing.addEventListener("load", () => {
                    if (window.mermaid && typeof window.mermaid.render === "function") resolve(initMermaid(window.mermaid));
                    else { mermaidLoadPromise = null; reject(new Error("Mermaid 初始化失败")); }
                }, { once: true });
                existing.addEventListener("error", () => { mermaidLoadPromise = null; reject(new Error("Mermaid 脚本加载失败")); }, { once: true });
                return;
            }
            const script = document.createElement("script");
            script.src = MERMAID_SCRIPT_URL;
            script.async = true;
            script.onload = () => {
                if (window.mermaid && typeof window.mermaid.render === "function") resolve(initMermaid(window.mermaid));
                else { mermaidLoadPromise = null; reject(new Error("Mermaid 初始化失败")); }
            };
            script.onerror = () => {
                script.remove();
                mermaidLoadPromise = null;
                reject(new Error("Mermaid 脚本加载失败"));
            };
            document.head.append(script);
        });
        return mermaidLoadPromise;
    }
    function renderMermaidSource(source) {
        if (mermaidSvgCache.has(source)) return Promise.resolve(mermaidSvgCache.get(source));
        if (mermaidInFlight.has(source)) return mermaidInFlight.get(source);
        const task = (async () => {
            const renderId = `xijuan-mermaid-${++mermaidRenderSeq}`;
            try {
                const lib = await ensureMermaid();
                const rendered = await lib.render(renderId, source);
                const svg = typeof rendered === "string" ? rendered : rendered?.svg;
                document.getElementById(`d${renderId}`)?.remove();
                if (!svg || typeof svg !== "string") throw new Error("空 SVG 输出");
                const entry = { svg, error: null };
                setMermaidCache(source, entry);
                return entry;
            } catch (error) {
                document.getElementById(`d${renderId}`)?.remove();
                const entry = { svg: null, error: error?.message || "渲染失败" };
                setMermaidCache(source, entry);
                return entry;
            } finally {
                mermaidInFlight.delete(source);
            }
        })();
        mermaidInFlight.set(source, task);
        return task;
    }
    function applyMermaidResult(block, entry) {
        if (!block?.isConnected) return;
        const stage = block.querySelector("[data-mermaid-stage]");
        const errorBox = block.querySelector(".mermaid-error");
        const readyButtons = block.querySelectorAll('[data-mermaid-action="toggle"], [data-mermaid-action="zoom"], [data-mermaid-action="download"]');
        if (entry?.svg) {
            block.dataset.state = "ready";
            if (!block.dataset.view) block.dataset.view = "diagram";
            if (stage) {
                stage.innerHTML = entry.svg;
                stage.setAttribute("title", "点击放大查看");
            }
            errorBox?.classList.add("hidden");
            readyButtons.forEach(button => { button.disabled = false; });
        } else {
            block.dataset.state = "error";
            block.dataset.view = "source";
            if (stage) {
                stage.replaceChildren();
                stage.removeAttribute("title");
            }
            errorBox?.classList.remove("hidden");
            readyButtons.forEach(button => { button.disabled = true; });
        }
    }
    function hydrateMermaidBlocks(container, run = null) {
        if (!container) return;
        const pending = [...container.querySelectorAll('.mermaid-block[data-state="pending"]')];
        if (!pending.length) return;
        for (const block of pending) {
            const source = block.querySelector(".mermaid-source pre code")?.textContent || "";
            if (!source.trim()) {
                applyMermaidResult(block, { svg: null, error: "空图表" });
                continue;
            }
            renderMermaidSource(source).then(entry => {
                applyMermaidResult(block, entry);
                if (run) scrollToBottom(false, run);
            });
        }
    }
    function toggleMermaidView(block) {
        if (!block || block.dataset.state !== "ready") return;
        const nextView = block.dataset.view === "source" ? "diagram" : "source";
        block.dataset.view = nextView;
        const toggleButton = block.querySelector('[data-mermaid-action="toggle"]');
        if (toggleButton) {
            const showingSource = nextView === "source";
            toggleButton.setAttribute("aria-pressed", String(showingSource));
            toggleButton.setAttribute("title", showingSource ? "查看图表" : "查看源码");
            toggleButton.innerHTML = showingSource
                ? `${DIAGRAM_ICON_SVG}<span>图表</span>`
                : `${CODE_ICON_SVG}<span>源码</span>`;
        }
    }
    function serializeMermaidSvg(svgNode) {
        const SVG_NS = "http://www.w3.org/2000/svg";
        const XMLNS_NS = "http://www.w3.org/2000/xmlns/";
        const XLINK_NS = "http://www.w3.org/1999/xlink";
        const clone = svgNode.cloneNode(true);
        // 清理 HTML5 解析阶段遗留的空命名空间 xmlns 属性，避免 XMLSerializer 重复输出 xmlns 导致 XML 解析失败
        for (const el of [clone, ...clone.querySelectorAll("*")]) {
            for (const attr of [...el.attributes]) {
                if (!attr.namespaceURI && (attr.name === "xmlns" || attr.name === "xmlns:xlink")) {
                    if (attr.name === "xmlns" && el.namespaceURI) el.removeAttributeNode(attr);
                    else if (attr.name === "xmlns:xlink") el.removeAttributeNode(attr);
                }
            }
        }
        clone.setAttributeNS(XMLNS_NS, "xmlns", SVG_NS);
        clone.setAttributeNS(XMLNS_NS, "xmlns:xlink", XLINK_NS);
        const viewBox = clone.getAttribute("viewBox");
        if (viewBox) {
            const parts = viewBox.trim().split(/[\s,]+/).map(Number);
            if (parts.length === 4 && Number.isFinite(parts[2]) && parts[2] > 0 && Number.isFinite(parts[3]) && parts[3] > 0) {
                clone.setAttribute("width", String(Math.ceil(parts[2])));
                clone.setAttribute("height", String(Math.ceil(parts[3])));
                clone.style.removeProperty("width");
                clone.style.removeProperty("height");
                clone.style.removeProperty("max-width");
            }
        }
        clone.style.backgroundColor = "#ffffff";
        const exportStyle = document.createElementNS(SVG_NS, "style");
        exportStyle.textContent = "foreignObject p { margin: 0; line-height: 1.45; }";
        clone.insertBefore(exportStyle, clone.firstChild);
        const serialized = typeof XMLSerializer === "function"
            ? new XMLSerializer().serializeToString(clone)
            : clone.outerHTML;
        return `<?xml version="1.0" encoding="UTF-8"?>\n${serialized}`;
    }
    function downloadMermaidSvg(svgNode) {
        if (!svgNode) return;
        const svgContent = serializeMermaidSvg(svgNode);
        const blob = new Blob([svgContent], { type: "image/svg+xml;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        const stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
        link.href = url;
        link.download = `析卷-图表-${stamp}.svg`;
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        toast("SVG 图表已下载");
    }
    function measureSvgBaseWidth(svgNode) {
        const viewBox = svgNode?.getAttribute?.("viewBox");
        if (viewBox) {
            const parts = viewBox.trim().split(/[\s,]+/).map(Number);
            if (parts.length === 4 && Number.isFinite(parts[2]) && parts[2] > 0) return Math.max(320, Math.min(1800, parts[2]));
        }
        const rectWidth = svgNode?.getBoundingClientRect?.().width || 0;
        return rectWidth > 80 ? rectWidth : 720;
    }
    function applyMermaidPreviewZoom(zoom) {
        const clamped = Math.max(0.5, Math.min(3, Math.round(zoom * 100) / 100));
        state.mermaidPreview.zoom = clamped;
        els["mermaid-zoom-reset"].textContent = `${Math.round(clamped * 100)}%`;
        els["mermaid-zoom-out"].disabled = clamped <= 0.5;
        els["mermaid-zoom-in"].disabled = clamped >= 3;
        const svg = els["mermaid-preview-canvas"].querySelector("svg");
        if (svg) {
            svg.style.width = `${Math.round(state.mermaidPreview.baseWidth * clamped)}px`;
            svg.style.height = "auto";
            svg.style.maxWidth = "none";
        }
    }
    function applyMermaidPreviewFullscreen(active) {
        const isFullscreen = Boolean(active);
        state.mermaidPreview.fullscreen = isFullscreen;
        const dialog = els["mermaid-preview-dialog"];
        if (dialog) {
            dialog.classList.toggle("is-fullscreen", isFullscreen);
            dialog.dataset.fullscreen = String(isFullscreen);
        }
        const button = els["mermaid-preview-fullscreen"];
        if (button) {
            const label = isFullscreen ? "退出全屏" : "全屏";
            button.setAttribute("aria-pressed", String(isFullscreen));
            button.setAttribute("aria-label", label);
            button.setAttribute("title", label);
            button.innerHTML = isFullscreen
                ? `${EXIT_FULLSCREEN_ICON_SVG}<span>退出全屏</span>`
                : `${ZOOM_ICON_SVG}<span>全屏</span>`;
        }
    }
    function setMermaidPreviewFullscreen(active) {
        const isFullscreen = Boolean(active);
        const dialog = els["mermaid-preview-dialog"];
        applyMermaidPreviewFullscreen(isFullscreen);
        if (isFullscreen) {
            if (dialog && document.fullscreenEnabled !== false && typeof dialog.requestFullscreen === "function" && document.fullscreenElement !== dialog) {
                Promise.resolve(dialog.requestFullscreen())
                    .then(() => {
                        if (document.fullscreenElement === dialog) state.mermaidPreview.nativeFullscreen = true;
                    })
                    .catch(() => {
                        state.mermaidPreview.nativeFullscreen = false;
                    });
            }
            return;
        }
        state.mermaidPreview.nativeFullscreen = false;
        if (dialog && document.fullscreenElement === dialog && typeof document.exitFullscreen === "function") {
            Promise.resolve(document.exitFullscreen()).catch(() => {});
        }
    }
    function openMermaidPreview(block) {
        if (!block || block.dataset.state !== "ready") return;
        const svgNode = block.querySelector("[data-mermaid-stage] svg");
        const source = block.querySelector(".mermaid-source pre code")?.textContent || "";
        if (!svgNode || !els["mermaid-preview-dialog"]) return;
        const clone = svgNode.cloneNode(true);
        state.mermaidPreview.svg = clone.outerHTML;
        state.mermaidPreview.source = source;
        state.mermaidPreview.baseWidth = measureSvgBaseWidth(svgNode);
        state.mermaidPreview.nativeFullscreen = false;
        applyMermaidPreviewFullscreen(false);
        els["mermaid-preview-canvas"].replaceChildren(clone);
        applyMermaidPreviewZoom(1);
        els["mermaid-preview-dialog"].classList.remove("is-closing");
        els["mermaid-preview-dialog"].showModal();
        refreshIcons();
    }
    function renderStreamingAnswer(run, { final = false } = {}) {
        if (!run?.view?.answer) return;
        const text = run.answerText || "";
        if (!text) {
            run.view.answer.replaceChildren();
            run.view.answer.classList.remove("rendered");
            run.renderedAnswerText = "";
            run.renderedAnswerFinal = final;
            return;
        }
        if (run.renderedAnswerText === text && run.renderedAnswerFinal === final) return;
        run.view.answer.innerHTML = renderAnswer(text, { streaming: !final });
        run.view.answer.classList.add("rendered");
        run.renderedAnswerText = text;
        run.renderedAnswerFinal = final;
        hydrateMermaidBlocks(run.view.answer, run);
    }
    function scheduleAnswerRender(run) {
        if (!run || run.replaying || run.finalized || run.discarded || run.renderScheduled) return;
        run.renderScheduled = true;
        const flush = () => {
            run.renderScheduled = false;
            if (run.finalized || run.discarded) return;
            renderStreamingAnswer(run, { final: false });
            scrollToBottom(false, run);
        };
        if (typeof queueMicrotask === "function") queueMicrotask(flush);
        else Promise.resolve().then(flush);
    }
    async function writeClipboardText(text) {
        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
            try {
                await navigator.clipboard.writeText(text);
                return;
            } catch {}
        }
        const textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.setAttribute("readonly", "");
        textarea.style.position = "fixed";
        textarea.style.top = "-9999px";
        textarea.style.opacity = "0";
        document.body.append(textarea);
        textarea.select();
        const ok = typeof document.execCommand === "function" && document.execCommand("copy");
        textarea.remove();
        if (!ok) throw new Error("Clipboard unavailable");
    }
    async function copyAnswer(text) {
        try { await writeClipboardText(text); toast("回答已复制"); }
        catch { toast("无法访问剪贴板，请选中回答后复制"); }
    }
    async function copyCodeBlock(text, button) {
        try {
            await writeClipboardText(text);
            if (button) {
                clearTimeout(button._copyTimer);
                if (button._copyDefaultHtml === undefined) button._copyDefaultHtml = button.innerHTML;
                if (button._copyDefaultAria === undefined) button._copyDefaultAria = button.getAttribute("aria-label") || "";
                button.dataset.copied = "true";
                button.setAttribute("aria-label", "已复制代码");
                button.innerHTML = `${CHECK_ICON_SVG}<span>已复制</span>`;
                button._copyTimer = setTimeout(() => {
                    delete button.dataset.copied;
                    if (button._copyDefaultAria) button.setAttribute("aria-label", button._copyDefaultAria);
                    else button.removeAttribute("aria-label");
                    button.innerHTML = button._copyDefaultHtml;
                }, 1800);
            }
            toast("代码已复制");
        } catch {
            toast("无法访问剪贴板，请选中代码后复制");
        }
    }
    function sanitizeFollowUpQuestions(items) {
        if (!Array.isArray(items)) return [];
        const seen = new Set();
        const result = [];
        for (const item of items) {
            if (typeof item !== "string") continue;
            const text = redactImageData(item).replace(/\s+/g, " ").trim();
            if (!text || seen.has(text)) continue;
            seen.add(text);
            result.push(text);
            if (result.length >= 3) break;
        }
        return result;
    }
    function cancelFollowUpSuggestions() {
        state.suggestionsVersion += 1;
        state.suggestionsController?.abort();
        state.suggestionsController = null;
    }
    function removeFollowUpSection(run) {
        run?.view?.followUpSection?.remove();
        if (run?.view) run.view.followUpSection = null;
    }
    function renderFollowUpLoading(run) {
        if (!run?.view?.bubble || run.discarded) return;
        removeFollowUpSection(run);
        const section = document.createElement("section");
        section.className = "follow-up-section is-loading";
        section.setAttribute("aria-label", "推荐追问");
        const status = document.createElement("div");
        status.className = "follow-up-loading";
        status.textContent = "正在生成推荐追问…";
        section.append(status);
        run.view.bubble.append(section);
        run.view.followUpSection = section;
        scrollToBottom(false, run);
    }
    function renderFollowUpQuestions(run, questions) {
        if (!run?.view?.bubble || run.discarded) return;
        const list = sanitizeFollowUpQuestions(questions);
        removeFollowUpSection(run);
        if (!list.length) return;
        run.suggestedQuestions = list;
        const section = document.createElement("section");
        section.className = "follow-up-section";
        section.setAttribute("aria-label", "推荐追问");
        const heading = document.createElement("div");
        heading.className = "follow-up-heading";
        heading.append(icon("corner-down-right"), document.createTextNode("继续追问"));
        const group = document.createElement("div");
        group.className = "follow-up-list";
        const disabled = isCurrentConversationBusy() || state.conversationDetailLoading;
        for (const question of list) {
            const button = document.createElement("button");
            button.type = "button";
            button.className = "follow-up-item";
            button.dataset.question = question;
            button.disabled = disabled;
            const label = document.createElement("span");
            label.textContent = question;
            const arrow = document.createElement("span");
            arrow.className = "follow-up-arrow";
            arrow.innerHTML = FOLLOW_UP_ARROW_SVG;
            button.append(label, arrow);
            group.append(button);
        }
        section.append(heading, group);
        run.view.bubble.append(section);
        run.view.followUpSection = section;
        refreshIcons();
        scrollToBottom(false, run);
    }
    async function loadFollowUpSuggestions(run) {
        if (!run || run.replaying || run.discarded || !run.completed || !isRunVisible(run)) return;
        if (!run.conversationId || !(run.answerText || "").trim()) return;
        if (typeof window.fetch !== "function") return;
        cancelFollowUpSuggestions();
        const version = state.suggestionsVersion;
        const controller = new AbortController();
        state.suggestionsController = controller;
        const conversationId = run.conversationId;
        renderFollowUpLoading(run);
        try {
            const response = await fetch(`/agent/conversations/${encodeURIComponent(conversationId)}/suggestions`, {
                method: "POST",
                credentials: "same-origin",
                headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" },
                body: JSON.stringify(run.turnId ? { turn_id: run.turnId } : {}),
                signal: controller.signal,
            });
            if (!response.ok) { removeFollowUpSection(run); return; }
            const data = await response.json();
            if (run.discarded || version !== state.suggestionsVersion) { removeFollowUpSection(run); return; }
            if (state.conversationId !== conversationId) { removeFollowUpSection(run); return; }
            if (state.currentRun && state.currentRun !== run) { removeFollowUpSection(run); return; }
            const questions = sanitizeFollowUpQuestions(data?.questions);
            if (questions.length) renderFollowUpQuestions(run, questions);
            else removeFollowUpSection(run);
        } catch {
            removeFollowUpSection(run);
        } finally {
            if (state.suggestionsController === controller) state.suggestionsController = null;
        }
    }
    function finishAnswer(run) {
        if (run.finalized) return;
        run.finalized = true;
        run.renderScheduled = false;
        const text = run.answerText ?? run.view.answer.textContent;
        if (text) {
            renderStreamingAnswer(run, { final: true });
            const actions = document.createElement("div"); actions.className = "answer-actions";
            const copy = document.createElement("button"); copy.type = "button"; copy.className = "quiet-button";
            copy.append(icon("copy"), document.createTextNode("复制回答")); copy.addEventListener("click", () => copyAnswer(text)); actions.append(copy);
            run.view.bubble.append(actions);
        }
        run.view.progress.dataset.phase = "done";
        if (!run.view.evidenceTouched && !run.failed) run.view.evidenceDetails.open = false;
        for (const card of new Set(run.toolCards.values())) {
            if (card.details.dataset.running === "true") { card.details.dataset.running = "false"; card.status.textContent = "未完成"; }
        }
        refreshIcons(); scrollToBottom(false, run);
    }
    function handleEvent(run, event) {
        // 已放弃的请求不能覆盖新对话的状态，也不能写入新对话的 history。
        if (run.discarded) return;
        if (run.terminal && event.type !== "suggested_questions") return;
        const visible = isRunVisible(run);
        switch (event.type) {
            case "conversation":
                run.conversationId = event.conversation_id;
                run.title = event.title || run.title;
                run.titleGenerationDue = !!event.title_generation_due;
                if (run.tempBackgroundKey && state.backgroundRuns.get(run.tempBackgroundKey) === run) {
                    state.backgroundRuns.delete(run.tempBackgroundKey);
                    run.tempBackgroundKey = null;
                }
                if (visible) {
                    state.conversationId = event.conversation_id;
                    state.conversationLoadTarget = event.conversation_id;
                    setConversationTitle(event.title);
                } else {
                    state.backgroundRuns.set(run.conversationId, run);
                }
                renderConversationList(); loadConversations();
                if (run.titleGenerationDue) watchConversationTitle(run, event.title);
                break;
            case "conversation_title":
                run.titleUpdated = true;
                run.title = event.title || run.title;
                cancelTitleWatch(event.conversation_id);
                if (visible && event.conversation_id === state.conversationId) setConversationTitle(event.title);
                loadConversations();
                break;
            case "status":
                run.status = event.message || "正在理解问题";
                if (visible) setStatus("正在研究", "running");
                setRunPhase(run, run.status);
                break;
            case "context_ready": appendEvidenceNote(run, `已载入 ${event.files?.length || 0} 份文档的检索上下文`); setRunPhase(run, "正在查阅研究资料"); break;
            case "context_window": {
                const used = Number(event.estimated_request_tokens ?? event.estimated_tokens) || 0;
                const max = Number(event.max_tokens) || 0;
                if (max > 0) {
                    run.contextUsage = { ...event };
                    if (visible) {
                        updateContextMeter(used, max, run.replaying ? "最近请求" : "当前请求");
                        els["workspace-note"].textContent = "根据本次发送的完整消息用本地 tokenizer 计数，并计入工具定义和输出预留；与模型服务端统计可能略有差异。";
                    }
                }
                break;
            }
            case "context_compact": updateCompaction(run, event); break;
            case "thinking": appendThinking(run, event); setRunPhase(run, "正在分析文档与证据"); break;
            case "token": {
                const text = redactImageData(event.text || "");
                const round = event.round ?? null;
                if (run.answerText && round != null && run.answerRound != null && round !== run.answerRound && !run.answerText.endsWith("\n")) {
                    run.answerText += "\n\n";
                }
                run.answerText = (run.answerText || "") + text;
                if (round != null) run.answerRound = round;
                scheduleAnswerRender(run);
                setRunPhase(run, "正在整理回答"); scrollToBottom(false, run);
                break;
            }
            case "tool_call_delta": {
                archiveInterimAnswerToThinking(run, run.answerRound ?? event.round);
                const card = createToolCard(run, { ...event, name: event.name_delta || "" });
                if (event.name_delta) { card.name = (card.deltaName || "") + event.name_delta; card.deltaName = card.name; card.label.textContent = toolLabel(card.name); card.toolId.textContent = card.name; }
                card.argsPre.textContent += redactImageData(event.arguments_delta || ""); break;
            }
            case "tool_call": {
                archiveInterimAnswerToThinking(run, run.answerRound ?? event.round);
                const card = createToolCard(run, event); if (event.tool_call_id) run.toolCards.set(event.tool_call_id, card);
                card.label.textContent = toolLabel(event.name); card.toolId.textContent = event.name || ""; card.glyph.replaceChildren(icon(toolIcon(event.name)));
                card.details.title = event.name || ""; card.argsPre.textContent = JSON.stringify(sanitizeEventValue(event.arguments || {}), null, 2);
                markRunTool(run, event.name); setRunPhase(run, `正在${toolLabel(event.name)}`); refreshIcons(); break;
            }
            case "message": {
                const role = event.role === "assistant" ? "assistant" : "user";
                const text = redactImageData(event.text || "");
                if (role === "user") {
                    const { article } = createMessage("user", text);
                    const files = renderMessageFileRefs(article, event.files || []);
                    state.transcript.push({ role, text, files });
                    run.question = text;
                    if (!run.view) run.view = createAssistantMessage();
                } else {
                    const { bubble } = createMessage("assistant", text);
                    bubble.classList.add("answer-text", "rendered");
                    bubble.innerHTML = renderAnswer(text);
                    hydrateMermaidBlocks(bubble);
                    if (event.outcome) {
                        const outcome = document.createElement("div"); outcome.className = "saved-outcome";
                        outcome.textContent = redactImageData(event.outcome); bubble.append(outcome);
                    }
                    state.transcript.push({ role, text, ...(event.outcome ? { outcome: redactImageData(event.outcome) } : {}) });
                }
                run.transcript = state.transcript.map(item => ({ ...item }));
                break;
            }
            case "file_references": {
                const files = snapshotFiles(event.files || event.file_ids || []);
                if (files.length) {
                    const snapshot = document.createElement("section"); snapshot.className = "timeline-file-reference";
                    const heading = document.createElement("strong"); heading.textContent = "引用文档快照"; snapshot.append(heading);
                    renderMessageFileRefs(snapshot, files);
                    (run.view?.evidence || els["chat-inner"]).append(snapshot);
                }
                break;
            }
            case "context_usage": {
                const usage = event.usage && typeof event.usage === "object" ? event.usage : event;
                if (Number(usage.max_tokens) > 0) {
                    run.contextUsage = { ...usage };
                    if (visible) {
                        updateContextMeter(usage.estimated_request_tokens ?? usage.estimated_tokens, usage.max_tokens, "最近请求");
                        els["workspace-note"].textContent = usage.token_usage ? `上下文进度为本地估算；${tokenUsageSummary(usage.token_usage)}` : "上下文进度为本地 tokenizer 估算，服务端模型用量尚未记录。";
                    }
                }
                break;
            }
            case "tool_result": showToolResult(run, event); break;
            case "skill_activated": appendSkillActivation(run, event.skill); break;
            case "retry": appendEvidenceNote(run, event.message || "正在重新连接模型"); break;
            case "history_state":
            case "model_state":
                break;
            case "round_start": setRunPhase(run, `第 ${Number(event.round) || 1} 轮 · 正在研究`); break;
            case "synthesis_start": setRunPhase(run, "正在整合已收集的证据"); break;
            case "persistence_error":
                run.terminal = true; clearPendingCompaction(run);
                if (visible) setStatus("记录保存失败", "error");
                setRunPhase(run, "研究记录未能保存"); showError(run, event.message); finishAnswer(run);
                break;
            case "suggested_questions": {
                const questions = sanitizeFollowUpQuestions(event.questions);
                if (questions.length) run.suggestedQuestions = questions;
                if (!run.replaying && run.finalized && visible && questions.length) renderFollowUpQuestions(run, questions);
                break;
            }
            case "done": {
                const durationMs = resolveDurationMs(run, event);
                if (event.turn_id) run.turnId = String(event.turn_id);
                appendTokenUsage(run, event.token_usage, durationMs); run.terminal = true; run.completed = true;
                clearPendingCompaction(run);
                if (visible) setStatus("研究完成", "done");
                setRunPhase(run, "研究完成 · 证据可展开查看"); run.view.answer.dataset.complete = "true"; finishAnswer(run);
                recordReplayTranscript(run, "");
                if (!run.replaying && visible && run.conversationId && (run.answerText || "").trim()) {
                    loadFollowUpSuggestions(run);
                }
                break;
            }
            case "error": {
                const durationMs = resolveDurationMs(run, event);
                appendTokenUsage(run, event.token_usage, durationMs); run.terminal = true; clearPendingCompaction(run);
                if (visible) setStatus("研究中断", "error");
                setRunPhase(run, "研究暂时中断"); showError(run, event.message); finishAnswer(run);
                recordReplayTranscript(run, "研究中断");
                break;
            }
            case "cancelled":
                run.terminal = true; run.stopped = true; clearPendingCompaction(run);
                if (visible) setStatus("已停止");
                setRunPhase(run, "研究已停止"); finishAnswer(run);
                recordReplayTranscript(run, "研究已停止");
                break;
        }
    }
    function recordReplayTranscript(run, outcome) {
        if (!run.replaying || run.transcriptRecorded) return;
        state.transcript.push({
            role: "assistant", text: redactImageData(run.answerText || ""),
            ...(outcome ? { outcome } : {}),
        });
        run.transcript = state.transcript.map(item => ({ ...item }));
        run.transcriptRecorded = true;
    }
    function replayHistoryEvent(event, runs) {
        if (!event || event.type === "model_state") return;
        const turnId = String(event.turn_id || `legacy-${event.event_id || runs.size}`);
        let run = runs.get(turnId);
        if (!run) {
            run = {
                replaying: true, turnId, view: null, question: "", toolCards: new Map(), toolNames: new Set(),
                startedAt: Date.now(), answerText: "", conversationId: state.conversationId,
                title: state.conversationTitle, transcript: state.transcript, conversationFiles: state.conversationFiles,
                hasStarted: true,
            };
            runs.set(turnId, run);
        }
        const eventTime = event.created_at ? Date.parse(event.created_at) : NaN;
        if (Number.isFinite(eventTime) && run.firstEventAt == null) run.firstEventAt = eventTime;
        const payload = sanitizeEventValue(event.payload || {});
        if (event.type !== "message" && event.type !== "file_references" && !run.view) run.view = createAssistantMessage();
        state.currentRun = run;
        state.renderedRun = run;
        handleEvent(run, { ...payload, type: event.type, ...(Number.isFinite(eventTime) ? { _createdAt: eventTime } : {}) });
    }
    async function consumeStream(run, response) {
        if (!response.body) throw new Error("未收到响应内容，请重新尝试");
        const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = "";
        const dispatch = block => {
            const data = block.split(/\r?\n/).filter(line => line.startsWith("data:")).map(line => line.slice(5).trim()).join("\n");
            if (!data) return;
            let event;
            try { event = JSON.parse(data); } catch { throw new Error("响应格式异常，请重新尝试"); }
            handleEvent(run, event);
        };
        try {
            while (!run.terminal && !run.discarded) {
                const { value, done } = await reader.read(); if (done) break;
                buffer += decoder.decode(value, { stream: true });
                const blocks = buffer.split(/\r?\n\r?\n/); buffer = blocks.pop() || "";
                for (const block of blocks) dispatch(block);
            }
            buffer += decoder.decode(); if (buffer.trim() && !run.terminal) dispatch(buffer);
            if (!run.terminal && !run.discarded) throw new Error("连接提前结束，回答可能不完整。请重新尝试。");
        } finally { try { await reader.cancel(); } catch {} reader.releaseLock(); }
    }
    async function submit(event) {
        event.preventDefault();
        const originalDraft = els.question.value;
        const question = originalDraft.trim();
        if (!question || state.controller || state.conversationDetailLoading) return;
        if (activeBackgroundRunCount() >= MAX_BACKGROUND_RUNS) {
            toast(`当前已有 ${MAX_BACKGROUND_RUNS} 个后台对话在生成中，请等待完成或停止其中一个后再发起`);
            return;
        }
        if (!state.conversationFiles.length) { toast("先选择研究文档，问题会为你保留"); openPicker(); return; }
        cancelFollowUpSuggestions();
        const previousFollowUps = [...els["chat-inner"].querySelectorAll(".follow-up-section")];
        previousFollowUps.forEach(section => section.classList.add("hidden"));
        const fileIds = state.conversationFiles.map(file => file.file_id);
        const transcriptBeforeRequest = state.transcript.map(item => ({ ...item }));
        const hasStartedBeforeRequest = state.hasStarted;
        state.followOutput = true; state.hasStarted = true;
        const userMessage = createMessage("user", question);
        const fileSnapshot = state.conversationFiles.map(file => ({ file_id: file.file_id, file_name: redactImageData(file.file_name || file.file_id) }));
        renderMessageFileRefs(userMessage.article, fileSnapshot);
        const view = createAssistantMessage();
        state.transcript.push({ role: "user", text: redactImageData(question), files: fileSnapshot });
        const run = {
            view, question, toolCards: new Map(), toolNames: new Set(), startedAt: Date.now(), answerText: "",
            userMessage, originalDraft, transcriptBeforeRequest, hasStartedBeforeRequest,
            conversationId: state.conversationId, title: state.conversationTitle,
            transcript: state.transcript.map(item => ({ ...item })),
            conversationFiles: state.conversationFiles.map(file => ({ ...file })), hasStarted: true,
        };
        state.currentRun = run; state.renderedRun = run; state.controller = new AbortController();
        const controller = state.controller;
        run.controller = controller;
        els.question.value = ""; resizeQuestion(); renderReferences(); setStatus("正在研究", "running");
        const timer = setInterval(() => { view.elapsed.textContent = formatDuration(Math.floor((Date.now() - run.startedAt) / 1000) * 1000); }, 1000);
        try {
            const response = await fetch("/agent/stream", {
                method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" },
                body: JSON.stringify({
                    ...(state.conversationId ? { conversation_id: state.conversationId } : {}),
                    file_ids: fileIds,
                    question,
                    ...(state.thinkingEnabled ? { reasoning_effort: state.thinkingLevel } : {}),
                }), signal: controller.signal,
            });
            if (run.discarded) return;
            if (!response.ok) {
                let message = response.status === 401 ? "登录状态已失效，请返回工作台重新登录。" : `请求失败（${response.status}），请稍后重试。`;
                try { const body = await response.json(); if (typeof body.detail === "string") message = body.detail; } catch {}
                run.preflightFailure = true;
                throw new Error(message);
            }
            previousFollowUps.forEach(section => section.remove());
            await consumeStream(run, response);
        } catch (error) {
            if (run.discarded) return;
            if (error.name === "AbortError") {
                run.stopped = true;
                appendEvidenceNote(run, "本次研究已停止，已生成的内容保留在下方");
                if (isRunVisible(run)) setStatus("已停止", "idle");
                setRunPhase(run, "研究已停止");
            } else if (run.preflightFailure) {
                if (isRunVisible(run)) { setStatus("请求失败", "error"); toast(error.message); }
            } else {
                showError(run, error.message);
                if (isRunVisible(run)) setStatus("研究中断", "error");
                setRunPhase(run, "研究暂时中断");
            }
        } finally {
            clearInterval(timer);
            if (run.discarded) return;
            if (run.preflightFailure) {
                clearPendingCompaction(run);
                userMessage.article.remove(); view.article.remove();
                previousFollowUps.forEach(section => section.classList.remove("hidden"));
                run.transcript = transcriptBeforeRequest;
                run.hasStarted = hasStartedBeforeRequest;
                if (isRunVisible(run)) {
                    state.transcript = transcriptBeforeRequest.map(item => ({ ...item }));
                    state.hasStarted = hasStartedBeforeRequest;
                    els.question.value = originalDraft;
                    resizeQuestion();
                    els.welcome.classList.toggle("hidden", state.transcript.length > 0);
                }
                if (state.currentRun === run) { state.controller = null; state.currentRun = null; }
                if (state.renderedRun === run) state.renderedRun = null;
                syncComposer(); renderConversationList();
                return;
            }
            if (run.detached) {
                clearPendingCompaction(run);
                run.terminal = true;
                finishAnswer(run);
                view.elapsed.textContent = formatDuration(run.durationMs ?? Math.max(0, Date.now() - run.startedAt));
                if (!run.transcriptRecorded) {
                    run.transcript ||= [];
                    run.transcript.push({ role: "assistant", text: run.answerText || "", outcome: run.failed ? "研究中断" : run.stopped ? "研究已停止" : "" });
                    run.transcriptRecorded = true;
                }
                const conversationId = run.conversationId;
                run.finishedInBackground = true;
                if (conversationId && state.backgroundRuns.get(conversationId) === run) state.backgroundRuns.delete(conversationId);
                if (run.tempBackgroundKey && state.backgroundRuns.get(run.tempBackgroundKey) === run) {
                    state.backgroundRuns.delete(run.tempBackgroundKey);
                    run.tempBackgroundKey = null;
                }
                if (conversationId) await loadConversations();
                if (conversationId && state.conversationLoadTarget === conversationId && !state.conversationDetailLoading) {
                    await loadConversation(conversationId, true);
                }
                return;
            }
            clearPendingCompaction(run); finishAnswer(run);
            view.elapsed.textContent = formatDuration(run.durationMs ?? Math.max(0, Date.now() - run.startedAt));
            if (!run.transcriptRecorded) {
                const assistantMessage = { role: "assistant", text: run.answerText || "", outcome: run.failed ? "研究中断" : run.stopped ? "研究已停止" : "" };
                state.transcript.push(assistantMessage);
                run.transcript = state.transcript.map(item => ({ ...item }));
                run.transcriptRecorded = true;
            }
            if (state.currentRun === run) { state.controller = null; state.currentRun = null; }
            if (state.renderedRun === run) state.renderedRun = null;
            syncComposer(); renderConversationList();
            if (run.conversationId) await loadConversations();
        }
    }
    function clearConversation() {
        cancelFollowUpSuggestions();
        state.conversationLoadVersion += 1;
        state.conversationDetailLoading = false;
        state.conversationLoadTarget = null;
        if (state.currentRun) state.currentRun.discarded = true;
        cacheRenderedRun();
        state.controller?.abort(); state.controller = null; state.currentRun = null;
        state.renderedRun = null;
        state.transcript = []; state.conversationFiles = []; state.hasStarted = false; state.followOutput = true;
        state.conversationId = null; setConversationTitle("文档研究"); setTitleEditor(false);
        els["chat-inner"].replaceChildren(els.welcome); els.welcome.classList.remove("hidden");
        els.question.value = ""; resizeQuestion();
        els["tool-catalog"].querySelectorAll(".used").forEach(row => row.classList.remove("used"));
        els["context-usage"].textContent = "尚未开始"; els["context-fill"].style.transform = "scaleX(0)";
        els["context-meter"].hidden = false; els["context-meter"].setAttribute("aria-valuenow", "0"); els["context-meter"].removeAttribute("aria-valuetext");
        els["workspace-note"].textContent = "智能体按需检索章节、表格与原始页图，保留证据，连接上下文。";
        els["jump-latest"].classList.add("hidden"); renderReferences(); renderConversationList(); setStatus("准备就绪"); toggleRail(false); els.question.focus();
    }
    function selectedCount() {
        const count = state.pickerSelection.size;
        els["picker-count"].textContent = `已选 ${count} 份 · 本次研究已引用 ${state.conversationFiles.length} / 20`;
        els["add-picker"].textContent = count ? `加入 ${count} 份文档` : "加入研究";
        els["add-picker"].disabled = !count || count + state.conversationFiles.length > 20;
    }
    function formatDate(value) {
        if (!value) return "";
        const date = new Date(value); return Number.isNaN(date.getTime()) ? "" : date.toLocaleDateString("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit" });
    }
    function formatConversationTime(value) {
        if (!value) return "";
        const date = new Date(value);
        return Number.isNaN(date.getTime()) ? "" : date.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
    }
    function renderConversationList() {
        els["conversation-list"].replaceChildren();
        if (!state.conversations.length) {
            const empty = document.createElement("div"); empty.className = "conversation-list-empty";
            empty.textContent = state.conversationTotal ? "正在载入对话…" : "暂无历史对话";
            els["conversation-list"].append(empty);
        }
        for (const conversation of state.conversations) {
            const button = document.createElement("button"); button.type = "button"; button.className = "conversation-item";
            button.dataset.conversationId = conversation.conversation_id;
            button.setAttribute("aria-current", String(conversation.conversation_id === state.conversationId));
            const title = document.createElement("span"); title.className = "conversation-item-title";
            title.textContent = conversation.title || "新研究";
            const time = document.createElement("time"); time.dateTime = conversation.updated_at || conversation.created_at || "";
            time.textContent = formatConversationTime(conversation.updated_at || conversation.created_at);
            button.append(title, time);
            button.addEventListener("click", () => loadConversation(conversation.conversation_id));
            els["conversation-list"].append(button);
        }
        els["conversation-total"].textContent = state.conversationTotal ? String(state.conversationTotal) : "";
        const hasMore = state.conversationPage * 30 < state.conversationTotal;
        els["load-more-conversations"].classList.toggle("hidden", !hasMore);
        els["load-more-conversations"].disabled = state.conversationLoading;
        refreshIcons();
    }
    async function loadConversations(append = false) {
        if (state.conversationLoading && append) return;
        state.conversationController?.abort();
        state.conversationController = new AbortController();
        const controller = state.conversationController;
        const version = ++state.conversationVersion;
        const page = append ? state.conversationPage + 1 : 1;
        state.conversationLoading = true;
        els["conversation-list"].setAttribute("aria-busy", "true");
        els["load-more-conversations"].disabled = true;
        try {
            const response = await fetch(`/agent/conversations?page=${page}&page_size=30`, {
                credentials: "same-origin", signal: controller.signal,
            });
            if (!response.ok) throw new Error(`对话加载失败（${response.status}）`);
            const body = await response.json();
            if (version !== state.conversationVersion) return;
            state.conversationPage = page;
            state.conversationTotal = Number(body.total) || 0;
            state.conversations = append ? [...state.conversations, ...(body.items || [])] : (body.items || []);
            renderConversationList();
        } catch (error) {
            if (version !== state.conversationVersion || error.name === "AbortError") return;
            if (!state.conversations.length) {
                const empty = document.createElement("div"); empty.className = "conversation-list-empty";
                empty.textContent = "暂时无法载入对话"; els["conversation-list"].replaceChildren(empty);
            }
        } finally {
            if (version === state.conversationVersion) {
                state.conversationLoading = false;
                els["conversation-list"].setAttribute("aria-busy", "false");
                renderConversationList();
            }
        }
    }
    function restoreBackgroundRun(run, conversationId) {
        if (!run || run.discarded) return false;
        const isInCurrentDom = run.view.article?.parentNode === els["chat-inner"];
        if (!run.chatFragment && !isInCurrentDom) return false;
        run.detached = false;
        state.backgroundRuns.delete(conversationId);
        if (run.tempBackgroundKey && state.backgroundRuns.get(run.tempBackgroundKey) === run) {
            state.backgroundRuns.delete(run.tempBackgroundKey);
            run.tempBackgroundKey = null;
        }
        state.conversationDetailLoading = false;
        state.conversationLoadTarget = conversationId;
        state.conversationId = conversationId;
        state.conversationTitle = run.title || "文档研究";
        state.conversationFiles = (run.conversationFiles || []).map(file => ({ ...file }));
        state.transcript = (run.transcript || []).map(item => ({ ...item }));
        state.hasStarted = !!run.hasStarted;
        state.currentRun = run.finishedInBackground ? null : run;
        state.controller = run.finishedInBackground ? null : run.controller;
        state.renderedRun = run.finishedInBackground ? null : run;
        state.followOutput = run.followOutput ?? true;
        setTitleEditor(false);
        setConversationTitle(run.title);
        if (run.chatFragment) {
            els["chat-inner"].replaceChildren(run.chatFragment);
            run.chatFragment = null;
        }
        els.welcome.classList.toggle("hidden", state.transcript.length > 0);
        els["tool-catalog"].querySelectorAll(".used").forEach(row => row.classList.remove("used"));
        for (const name of run.toolNames || []) markTool(name);
        if (run.contextUsage && Number(run.contextUsage.max_tokens) > 0) {
            updateContextMeter(
                run.contextUsage.estimated_request_tokens ?? run.contextUsage.estimated_tokens,
                run.contextUsage.max_tokens,
                "当前请求",
            );
            els["workspace-note"].textContent = "根据本次发送的完整消息用本地 tokenizer 计数，并计入工具定义和输出预留；与模型服务端统计可能略有差异。";
        } else {
            els["context-usage"].textContent = "正在计算";
            els["context-meter"].hidden = true;
            els["context-meter"].removeAttribute("aria-valuenow");
            els["context-meter"].removeAttribute("aria-valuetext");
            els["context-fill"].style.transform = "scaleX(0)";
            els["workspace-note"].textContent = "正在生成回答；本轮上下文用量将在请求开始后显示。";
        }
        renderReferences();
        if (run.finishedInBackground) setStatus(run.failed ? "研究中断" : run.stopped ? "已停止" : "研究完成", run.failed ? "error" : run.stopped ? "idle" : "done");
        else setStatus("正在研究", "running");
        syncComposer(); renderConversationList(); toggleRail(false);
        if (state.followOutput) scrollToBottom(true);
        else els["chat-scroll"].scrollTop = run.scrollTop || 0;
        return true;
    }
    async function loadConversation(conversationId, force = false) {
        if (!force && conversationId === state.conversationId && !state.conversationDetailLoading) return;
        cancelFollowUpSuggestions();
        state.conversationLoadTarget = conversationId;
        const version = ++state.conversationLoadVersion;
        detachCurrentRun();
        const backgroundRun = backgroundRunFor(conversationId);
        if (backgroundRun) {
            if (state.renderedRun !== backgroundRun) cacheRenderedRun();
            if (restoreBackgroundRun(backgroundRun, conversationId)) return;
        }
        if (!force && conversationId === state.conversationId) {
            state.conversationLoadTarget = conversationId;
            state.conversationDetailLoading = false;
            syncComposer();
            return;
        }
        state.conversationDetailLoading = true;
        syncComposer();
        try {
            const response = await fetch(`/agent/conversations/${encodeURIComponent(conversationId)}`, { credentials: "same-origin" });
            if (!response.ok) throw new Error(response.status === 404 ? "对话不存在或已删除" : `对话载入失败（${response.status}）`);
            const data = await response.json();
            if (version !== state.conversationLoadVersion) return;
            if (backgroundRun?.finishedInBackground) return await loadConversation(conversationId, true);

            cacheRenderedRun();
            state.conversationId = data.conversation_id;
            state.conversationLoadTarget = data.conversation_id;
            state.conversationFiles = Array.isArray(data.files) ? data.files : [];
            state.transcript = [];
            state.hasStarted = false;
            state.followOutput = true;
            setConversationTitle(data.title);
            setTitleEditor(false);
            els["chat-inner"].replaceChildren(els.welcome);
            els.welcome.classList.remove("hidden");
            els["tool-catalog"].querySelectorAll(".used").forEach(row => row.classList.remove("used"));
            const events = Array.isArray(data.history) ? [...data.history].sort((a, b) => Number(a.event_id) - Number(b.event_id)) : [];
            const replayRuns = new Map();
            for (const item of events) replayHistoryEvent(item, replayRuns);
            for (const replayRun of replayRuns.values()) {
                if (!replayRun.finalized && replayRun.answerText) renderStreamingAnswer(replayRun, { final: true });
            }
            state.currentRun = null;
            state.renderedRun = null;
            state.controller = null;
            state.hasStarted = state.transcript.some(item => item.role === "user");
            els.welcome.classList.toggle("hidden", state.transcript.length > 0);
            const latestTurnId = events.at(-1)?.turn_id;
            const terminalEvent = [...events].reverse().find(item =>
                item.turn_id === latestTurnId && (item.type === "done" || item.type === "error" || item.type === "cancelled")
            );
            if (terminalEvent?.type === "done") {
                setStatus("研究完成", "done");
                const latestRun = replayRuns.get(String(latestTurnId));
                if (latestRun?.suggestedQuestions?.length) renderFollowUpQuestions(latestRun, latestRun.suggestedQuestions);
            }
            else if (terminalEvent?.type === "error") setStatus("研究中断", "error");
            else if (terminalEvent?.type === "cancelled") setStatus("已停止");
            else if (latestTurnId) {
                setStatus("研究未完成");
                const latestRun = replayRuns.get(String(latestTurnId));
                if (latestRun?.view?.progress) {
                    latestRun.view.progress.dataset.phase = "done";
                    setRunPhase(latestRun, "研究未完成");
                }
            } else setStatus("历史对话已载入");
            if (![...replayRuns.values()].some(run => run.contextUsage && Number(run.contextUsage.max_tokens) > 0)) {
                els["context-usage"].textContent = "暂无记录";
                els["context-meter"].hidden = true;
                els["context-meter"].removeAttribute("aria-valuenow");
                els["context-meter"].removeAttribute("aria-valuetext");
                els["context-fill"].style.transform = "scaleX(0)";
                els["workspace-note"].textContent = "该会话尚无运行时上下文记录，下一次运行后会保存实际请求上下文计数。";
            }
            if (backgroundRunFor(data.conversation_id)) {
                els["workspace-note"].textContent = "该对话仍在后台研究，完成后会自动载入回答。";
            }
            renderReferences();
            syncComposer(); renderConversationList(); toggleRail(false); scrollToBottom(true);
        } catch (error) {
            if (version === state.conversationLoadVersion) {
                if (backgroundRun && restoreBackgroundRun(backgroundRun, conversationId)) return;
                state.conversationLoadTarget = state.conversationId;
                toast(error.message || "对话载入失败");
            }
        } finally {
            if (version === state.conversationLoadVersion) {
                state.conversationDetailLoading = false;
                syncComposer();
            }
        }
    }
    function updateContextMeter(usedValue, maxValue, label = "") {
        const used = Math.max(0, Number(usedValue) || 0);
        const max = Math.max(0, Number(maxValue) || 0);
        if (!max) return;
        const percent = Math.max(0, Math.min(100, used / max * 100));
        els["context-meter"].hidden = false;
        els["context-usage"].textContent = `${label ? `${label} · ` : ""}约 ${Math.round(percent)}%`;
        els["context-meter"].setAttribute("aria-valuenow", String(Math.round(percent)));
        els["context-meter"].setAttribute("aria-valuetext", `本地 tokenizer 计算 ${used.toLocaleString()} / ${max.toLocaleString()} tokens`);
        els["context-fill"].style.transform = `scaleX(${percent / 100})`;
    }
    function formatDuration(durationMs) {
        const ms = Number(durationMs);
        if (!Number.isFinite(ms) || ms < 0) return "";
        const totalSeconds = ms / 1000;
        if (totalSeconds < 10) {
            const fixed = Number(totalSeconds.toFixed(1));
            return `${fixed} s`;
        }
        const rounded = Math.round(totalSeconds);
        if (rounded < 60) return `${rounded} s`;
        if (rounded < 3600) {
            const minutes = Math.floor(rounded / 60);
            const seconds = rounded % 60;
            return seconds ? `${minutes} min ${seconds} s` : `${minutes} min`;
        }
        const hours = Math.floor(rounded / 3600);
        const minutes = Math.floor((rounded % 3600) / 60);
        const seconds = rounded % 60;
        return [hours ? `${hours} h` : "", minutes ? `${minutes} min` : "", seconds ? `${seconds} s` : ""].filter(Boolean).join(" ");
    }
    function resolveDurationMs(run, event) {
        const explicit = Number(event?.duration_ms);
        if (Number.isFinite(explicit) && explicit >= 0) return explicit;
        if (run?.replaying) {
            if (Number.isFinite(event?._createdAt) && Number.isFinite(run.firstEventAt)) {
                return Math.max(0, event._createdAt - run.firstEventAt);
            }
            return null;
        }
        if (Number.isFinite(run?.startedAt)) return Math.max(0, Date.now() - run.startedAt);
        return null;
    }
    function formatUsageDetails(bucket, calls) {
        const details = [];
        const hasBreakdown = bucket && (bucket.prompt_tokens != null || bucket.completion_tokens != null);
        if (hasBreakdown) {
            details.push(`输入 ${Number(bucket.prompt_tokens || 0).toLocaleString()}`);
            details.push(`输出 ${Number(bucket.completion_tokens || 0).toLocaleString()}`);
        }
        details.push(`${calls} 次调用`);
        return details.join(" · ");
    }
    function tokenUsageSummary(usage, durationMs = null) {
        if (!usage) return "模型用量未采集";
        const actualCalls = Number(usage.actual_calls) || 0;
        const estimatedCalls = Number(usage.estimated_calls) || 0;
        if (!actualCalls && !estimatedCalls) return "本轮没有模型请求";
        const actualKnown = Number(usage.actual_total_known_calls) || 0;
        const estimatedKnown = Number(usage.estimated_total_known_calls) || 0;
        const parts = [];
        if (actualCalls) {
            if (actualKnown) {
                const label = estimatedCalls ? "实际 tokens" : "tokens";
                parts.push(`共 ${Number(usage.actual?.total_tokens || 0).toLocaleString()} ${label}（${formatUsageDetails(usage.actual, actualCalls)}）`);
            } else {
                parts.push(`服务端 usage ${actualCalls} 次（未返回总量）`);
            }
        }
        if (estimatedCalls) {
            if (estimatedKnown) {
                const prefix = actualCalls ? "含" : "约";
                parts.push(`${prefix} ${Number(usage.estimated?.total_tokens || 0).toLocaleString()} 估算 tokens（${formatUsageDetails(usage.estimated, estimatedCalls)}）`);
            } else {
                parts.push(`本地估算 ${estimatedCalls} 次（总量不可用）`);
            }
        }
        const duration = formatDuration(durationMs);
        if (duration) parts.push(`耗时 ${duration}`);
        return parts.join(" · ");
    }
    function appendTokenUsage(run, usage, durationMs = null) {
        if (durationMs != null) {
            run.durationMs = durationMs;
            const formatted = formatDuration(durationMs);
            if (formatted && run.view?.elapsed) run.view.elapsed.textContent = formatted;
        }
        if (!usage || run.view.bubble.querySelector(".agent-token-usage")) return;
        const summary = document.createElement("div"); summary.className = "agent-token-usage";
        summary.textContent = tokenUsageSummary(usage, durationMs); run.view.bubble.append(summary);
    }
    function cancelTitleWatch(conversationId) {
        const watcher = state.titleWatchers.get(conversationId);
        if (watcher) {
            watcher.cancelled = true;
            clearTimer(watcher.timer);
            watcher.timer = null;
            watcher.pausedByVisibility = false;
            if (typeof watcher.resolve === "function") {
                const resolve = watcher.resolve;
                watcher.resolve = null;
                resolve();
            }
        }
        state.titleWatchers.delete(conversationId);
    }
    function handleTitleWatchVisibilityChange() {
        if (isDocumentHidden()) {
            for (const watcher of state.titleWatchers.values()) {
                if (watcher.timer != null) {
                    clearTimer(watcher.timer);
                    watcher.timer = null;
                }
                watcher.pausedByVisibility = true;
            }
            return;
        }
        for (const watcher of [...state.titleWatchers.values()]) {
            if (!watcher.cancelled && watcher.pausedByVisibility && !watcher.inFlight) {
                watcher.pausedByVisibility = false;
                watcher.runCheck();
            }
        }
    }
    function watchConversationTitle(run, previousTitle) {
        const conversationId = run.conversationId;
        if (!conversationId || run.titleUpdated) return;
        cancelTitleWatch(conversationId);
        return new Promise(resolve => {
            const watcher = {
                cancelled: false,
                timer: null,
                attempts: 0,
                inFlight: false,
                pausedByVisibility: false,
                resolve,
                runCheck: null,
            };
            const finish = async (shouldRefreshList) => {
                if (watcher.cancelled) return;
                watcher.cancelled = true;
                clearTimer(watcher.timer);
                watcher.timer = null;
                if (state.titleWatchers.get(conversationId) === watcher) state.titleWatchers.delete(conversationId);
                if (shouldRefreshList) await loadConversations();
                if (typeof watcher.resolve === "function") {
                    const done = watcher.resolve;
                    watcher.resolve = null;
                    done();
                }
            };
            const scheduleNext = () => {
                if (watcher.cancelled) return;
                if (watcher.attempts >= TITLE_POLL_MAX_ATTEMPTS) {
                    finish(true);
                    return;
                }
                if (isDocumentHidden()) {
                    watcher.pausedByVisibility = true;
                    return;
                }
                clearTimer(watcher.timer);
                watcher.timer = scheduleTimer(() => {
                    watcher.timer = null;
                    watcher.runCheck();
                }, TITLE_POLL_INTERVAL_MS);
            };
            watcher.runCheck = async () => {
                if (watcher.cancelled || watcher.inFlight) return;
                if (isDocumentHidden()) {
                    watcher.pausedByVisibility = true;
                    clearTimer(watcher.timer);
                    watcher.timer = null;
                    return;
                }
                if (watcher.attempts >= TITLE_POLL_MAX_ATTEMPTS) {
                    await finish(true);
                    return;
                }
                watcher.attempts += 1;
                watcher.inFlight = true;
                try {
                    const response = await fetch(`/agent/conversations/${encodeURIComponent(conversationId)}`, { credentials: "same-origin" });
                    if (watcher.cancelled) return;
                    if (response.status === 401) {
                        cancelTitleWatch(conversationId);
                        return;
                    }
                    if (response.ok) {
                        const detail = await response.json();
                        if (watcher.cancelled) return;
                        if (detail.title_edited || (detail.title && detail.title !== previousTitle)) {
                            run.title = detail.title || run.title;
                            if (state.conversationId === conversationId) setConversationTitle(detail.title);
                            await finish(true);
                            return;
                        }
                    }
                } catch {}
                finally {
                    watcher.inFlight = false;
                }
                scheduleNext();
            };
            state.titleWatchers.set(conversationId, watcher);
            watcher.runCheck();
        });
    }
    async function saveConversationTitle() {
        const title = els["title-input"].value.trim();
        if (!title) { toast("标题不能为空"); els["title-input"].focus(); return; }
        const conversationId = state.conversationId;
        if (!conversationId) return;
        cancelTitleWatch(conversationId);
        els["save-title"].disabled = true;
        try {
            const response = await fetch(`/agent/conversations/${encodeURIComponent(conversationId)}`, {
                method: "PATCH", credentials: "same-origin",
                headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" },
                body: JSON.stringify({ title }),
            });
            if (!response.ok) throw new Error(`标题保存失败（${response.status}）`);
            const detail = await response.json();
            if (state.conversationId === conversationId) setConversationTitle(detail.title);
            setTitleEditor(false); await loadConversations(); toast("标题已保存");
        } catch (error) { toast(error.message || "标题保存失败"); }
        finally { els["save-title"].disabled = false; }
    }
    function renderFileList(items, { append = false } = {}) {
        if (append) els["file-list"].querySelector(".load-more")?.remove(); else els["file-list"].replaceChildren();
        if (!items.length && !append) {
            const empty = document.createElement("div"); empty.className = "picker-empty";
            const text = document.createElement("p"); text.textContent = els["file-search"].value.trim() ? "没有找到匹配的文档，换个关键词试试。" : "文档库中还没有处理完成的 PDF。";
            empty.append(text);
            if (!els["file-search"].value.trim()) { const link = document.createElement("a"); link.className = "quiet-button"; link.href = "/ui/"; link.textContent = "前往文档工作台上传"; empty.append(link); }
            els["file-list"].append(empty);
        }
        for (const file of items) {
            state.pickerFiles.set(file.file_id, file);
            const row = document.createElement("div"); row.className = "file-row";
            const input = document.createElement("input"); input.type = "checkbox"; input.id = `file-${file.file_id}`; input.dataset.fileId = file.file_id;
            const added = state.conversationFiles.some(item => item.file_id === file.file_id);
            input.checked = added || state.pickerSelection.has(file.file_id); input.disabled = added || (!input.checked && state.pickerSelection.size >= 20 - state.conversationFiles.length);
            input.addEventListener("change", () => {
                if (input.checked) state.pickerSelection.add(file.file_id); else state.pickerSelection.delete(file.file_id);
                els["file-list"].querySelectorAll('input[type="checkbox"]').forEach(box => {
                    const inConversation = state.conversationFiles.some(item => item.file_id === box.dataset.fileId);
                    box.disabled = inConversation || (!box.checked && state.pickerSelection.size >= 20 - state.conversationFiles.length);
                }); selectedCount();
            });
            const label = document.createElement("label"); label.htmlFor = input.id;
            const name = document.createElement("strong"); name.textContent = file.file_name || file.file_id;
            const detail = document.createElement("span"); detail.textContent = `PDF · ${file.file_id}`;
            label.append(name, detail); const time = document.createElement("time"); time.textContent = added ? "已加入研究" : formatDate(file.create_time);
            row.append(input, icon("file-text"), label, time); els["file-list"].append(row);
        }
        if (state.pickerPage * 50 < state.pickerTotal) {
            const more = document.createElement("button"); more.className = "load-more"; more.type = "button"; more.textContent = "加载更多文档";
            more.addEventListener("click", () => loadFiles(true)); els["file-list"].append(more);
        }
        selectedCount(); refreshIcons();
    }
    async function loadFiles(append = false) {
        if (append && state.pickerLoading) return;
        state.pickerController?.abort(); state.pickerController = new AbortController();
        const version = ++state.pickerVersion;
        const page = append ? state.pickerPage + 1 : 1;
        if (!append) {
            state.pickerFiles = new Map([...state.pickerFiles].filter(([id]) => state.pickerSelection.has(id)));
            els["file-list"].innerHTML = '<div class="picker-empty">正在查找研究资料…</div>';
        } else { const more = els["file-list"].querySelector(".load-more"); if (more) more.disabled = true; }
        state.pickerLoading = true; els["file-list"].setAttribute("aria-busy", "true"); els["picker-total"].textContent = "正在载入";
        try {
            const params = new URLSearchParams({ q: els["file-search"].value.trim(), page: String(page), page_size: "50" });
            const response = await fetch(`/agent/files?${params}`, { credentials: "same-origin", signal: state.pickerController.signal });
            if (!response.ok) throw new Error(response.status === 401 ? "登录状态已失效，请返回工作台重新登录。" : `文档加载失败（${response.status}）`);
            const body = await response.json(); if (version !== state.pickerVersion) return;
            state.pickerPage = page; state.pickerTotal = body.total || 0;
            els["picker-total"].textContent = `共 ${state.pickerTotal} 份文档`; renderFileList(body.items || [], { append });
        } catch (error) {
            if (version !== state.pickerVersion || error.name === "AbortError") return;
            const empty = document.createElement("div"); empty.className = "picker-empty";
            const text = document.createElement("p"); text.textContent = error.message || "暂时无法加载文档";
            const retry = document.createElement("button"); retry.type = "button"; retry.className = "quiet-button"; retry.textContent = "重新加载";
            retry.addEventListener("click", () => { empty.remove(); loadFiles(append); }); empty.append(text, retry);
            if (!append) els["file-list"].replaceChildren(empty); else els["file-list"].append(empty);
            els["picker-total"].textContent = "加载失败";
        } finally {
            if (version === state.pickerVersion) {
                state.pickerLoading = false; els["file-list"].setAttribute("aria-busy", "false");
                const more = els["file-list"].querySelector(".load-more"); if (more) more.disabled = false;
            }
        }
    }
    function closeDialog(dialog) {
        if (!dialog.open || dialog.classList.contains("is-closing")) return;
        if (dialog === els["mermaid-preview-dialog"] && document.fullscreenElement === dialog && typeof document.exitFullscreen === "function") {
            Promise.resolve(document.exitFullscreen()).catch(() => {});
        }
        if (reducedMotion()) { dialog.close(); return; }
        dialog.classList.add("is-closing");
        setTimeout(() => { dialog.close(); dialog.classList.remove("is-closing"); }, 180);
    }
    function openPicker() {
        if (state.controller || els["file-picker"].open) return;
        clearTimeout(state.searchTimer); toggleRail(false);
        state.pickerSelection = new Set(); state.pickerFiles = new Map(); els["file-search"].value = "";
        els["file-picker"].classList.remove("is-closing"); els["file-picker"].showModal(); selectedCount(); loadFiles(); els["file-search"].focus();
    }
    function addSelectedFiles() {
        if (!state.pickerSelection.size || state.controller || state.conversationFiles.length + state.pickerSelection.size > 20) return;
        const existing = new Set(state.conversationFiles.map(file => file.file_id));
        const added = [...state.pickerSelection].map(id => state.pickerFiles.get(id)).filter(file => file && !existing.has(file.file_id));
        state.conversationFiles.push(...added); renderReferences(); closeDialog(els["file-picker"]);
        toast(`已加入 ${added.length} 份文档，可以开始提问了`);
    }
    function toggleRail(open) {
        document.body.classList.toggle("rail-open", open); els["toggle-rail"].setAttribute("aria-expanded", String(open));
        const small = window.matchMedia?.("(max-width: 860px)").matches ?? false;
        els.conversation.inert = open && small;
        els["reference-panel"].inert = !open && small;
        if (open && small) els["close-rail"].focus();
    }
    function exportConversation() {
        if (state.controller || !state.transcript.length) return;
        const refs = state.conversationFiles.map(file => `- ${redactImageData(file.file_name || file.file_id)}（${redactImageData(file.file_id)}）`).join("\n");
        const messages = state.transcript.map(item => {
            const refs = Array.isArray(item.files) && item.files.length
                ? `\n\n引用文档：${item.files.map(file => redactImageData(file.file_name || file.file_id)).join("、")}`
                : "";
            return `## ${item.role === "user" ? "研究问题" : "析卷回答"}\n\n${redactImageData(item.text)}${refs}${item.outcome ? `\n\n> ${redactImageData(item.outcome)}` : ""}`;
        }).join("\n\n---\n\n");
        const blob = new Blob([`# 析卷 AI · 文档研究\n\n## 引用文档\n\n${refs}\n\n${messages}\n`], { type: "text/markdown;charset=utf-8" });
        const url = URL.createObjectURL(blob); const link = document.createElement("a"); link.href = url; link.download = "析卷-研究记录.md";
        document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000); toast("研究记录已导出");
    }
    els.composer.addEventListener("submit", submit);
    els.question.addEventListener("input", () => { resizeQuestion(); syncComposer(); });
    els.question.addEventListener("keydown", event => {
        if (!event.isComposing && (event.ctrlKey || event.metaKey) && event.key === "Enter") { event.preventDefault(); els.composer.requestSubmit(); }
    });
    for (const id of ["attach-files", "rail-add-files", "welcome-add-files"]) els[id].addEventListener("click", openPicker);
    els["thinking-toggle"]?.addEventListener("click", () => setThinkingPanelOpen(!state.thinkingPanelOpen));
    document.addEventListener("pointerdown", event => {
        if (!state.thinkingPanelOpen) return;
        if (!els["thinking-control"]?.contains(event.target)) {
            setThinkingPanelOpen(false);
        }
    });
    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && state.thinkingPanelOpen) {
            setThinkingPanelOpen(false);
            els["thinking-toggle"]?.focus();
        }
    });
    (() => {
        const panel = els["thinking-slider-panel"];
        if (!panel) return;
        const ticks = [...panel.querySelectorAll(".thinking-tick")];
        const count = REASONING_LEVELS.length;
        let dragState = null;
        let suppressClick = false;
        const currentIdx = () => Math.max(0, REASONING_LEVELS.findIndex(item => item.value === state.thinkingLevel));
        const posFromClientX = clientX => {
            const rect = panel.getBoundingClientRect();
            const pad = 2;
            const innerW = Math.max(1, rect.width - pad * 2);
            const segW = innerW / count;
            return Math.max(0, Math.min(count - 1, (clientX - rect.left - pad - segW / 2) / segW));
        };
        panel.addEventListener("pointerdown", event => {
            if (!state.thinkingPanelOpen || isCurrentConversationBusy() || event.button > 0) return;
            dragState = { pointerId: event.pointerId, startX: event.clientX, moved: false, captured: false, floatPos: posFromClientX(event.clientX) };
        });
        panel.addEventListener("pointermove", event => {
            if (!dragState || event.pointerId !== dragState.pointerId) return;
            if (!dragState.moved && Math.abs(event.clientX - dragState.startX) < 4) return;
            if (!dragState.captured) {
                dragState.captured = true;
                try { panel.setPointerCapture(event.pointerId); } catch {}
            }
            dragState.moved = true;
            els["thinking-control"].dataset.selected = "true";
            panel.classList.add("is-dragging");
            const floatPos = posFromClientX(event.clientX);
            dragState.floatPos = floatPos;
            panel.style.setProperty("--seg-pos", floatPos.toFixed(4));
            const nearest = Math.round(floatPos);
            ticks.forEach(btn => btn.classList.toggle("is-active", Number(btn.dataset.levelIndex) === nearest));
        });
        const finishDrag = (event, cancelled = false) => {
            if (!dragState || event.pointerId !== dragState.pointerId) return;
            const wasMoved = dragState.moved;
            const wasCaptured = dragState.captured;
            const targetIdx = Math.round(dragState.floatPos);
            if (wasCaptured) {
                try { panel.releasePointerCapture(event.pointerId); } catch {}
            }
            dragState = null;
            panel.classList.remove("is-dragging");
            if (wasMoved) {
                suppressClick = true;
                setTimeout(() => { suppressClick = false; }, 0);
                if (cancelled) renderThinkingControl();
                else setThinkingPreference(true, REASONING_LEVELS[targetIdx]?.value || "none");
            }
        };
        panel.addEventListener("pointerup", e => finishDrag(e, false));
        panel.addEventListener("pointercancel", e => finishDrag(e, true));
        ticks.forEach(button => {
            button.addEventListener("click", () => {
                if (suppressClick || button.disabled) return;
                setThinkingPreference(true, button.dataset.level || "none");
            });
            button.addEventListener("keydown", event => {
                if (button.disabled) return;
                if (event.key === "ArrowRight" || event.key === "ArrowDown") {
                    event.preventDefault();
                    const next = Math.min(count - 1, currentIdx() + 1);
                    setThinkingPreference(true, REASONING_LEVELS[next].value);
                    ticks[next]?.focus();
                } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
                    event.preventDefault();
                    const prev = Math.max(0, currentIdx() - 1);
                    setThinkingPreference(true, REASONING_LEVELS[prev].value);
                    ticks[prev]?.focus();
                }
            });
        });
    })();
    for (const id of ["close-picker", "cancel-picker"]) els[id].addEventListener("click", () => closeDialog(els["file-picker"]));
    els["add-picker"].addEventListener("click", addSelectedFiles);
    els["load-more-conversations"].addEventListener("click", () => loadConversations(true));
    els["edit-title"].addEventListener("click", () => { if (state.conversationId && !state.controller) setTitleEditor(true); });
    els["save-title"].addEventListener("click", saveConversationTitle);
    els["cancel-title"].addEventListener("click", () => setTitleEditor(false));
    els["title-input"].addEventListener("keydown", event => {
        if (event.key === "Enter") { event.preventDefault(); saveConversationTitle(); }
        if (event.key === "Escape") { event.preventDefault(); setTitleEditor(false); }
    });
    els["file-search"].addEventListener("input", () => {
        clearTimeout(state.searchTimer); state.pickerController?.abort(); ++state.pickerVersion;
        state.searchTimer = setTimeout(() => loadFiles(), 220);
    });
    els["file-picker"].addEventListener("close", () => {
        clearTimeout(state.searchTimer); state.pickerController?.abort(); ++state.pickerVersion; state.pickerLoading = false;
        els.question.focus();
    });
    for (const dialog of [els["file-picker"], els["new-chat-dialog"], els["mermaid-preview-dialog"]]) {
        if (!dialog) continue;
        dialog.addEventListener("cancel", event => {
            if (dialog === els["mermaid-preview-dialog"] && state.mermaidPreview.fullscreen) {
                event.preventDefault();
                setMermaidPreviewFullscreen(false);
                return;
            }
            event.preventDefault();
            closeDialog(dialog);
        });
        dialog.addEventListener("click", event => { if (event.target === dialog) { const r = dialog.getBoundingClientRect(); if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) closeDialog(dialog); } });
    }
    els["mermaid-preview-dialog"]?.addEventListener("close", () => setMermaidPreviewFullscreen(false));
    els["close-mermaid-preview"]?.addEventListener("click", () => closeDialog(els["mermaid-preview-dialog"]));
    els["mermaid-zoom-out"]?.addEventListener("click", () => applyMermaidPreviewZoom(state.mermaidPreview.zoom - 0.25));
    els["mermaid-zoom-in"]?.addEventListener("click", () => applyMermaidPreviewZoom(state.mermaidPreview.zoom + 0.25));
    els["mermaid-zoom-reset"]?.addEventListener("click", () => applyMermaidPreviewZoom(1));
    els["mermaid-preview-fullscreen"]?.addEventListener("click", () => setMermaidPreviewFullscreen(!state.mermaidPreview.fullscreen));
    document.addEventListener("fullscreenchange", () => {
        const dialog = els["mermaid-preview-dialog"];
        if (!dialog) return;
        if (document.fullscreenElement === dialog) {
            state.mermaidPreview.nativeFullscreen = true;
            applyMermaidPreviewFullscreen(true);
        } else if (state.mermaidPreview.nativeFullscreen) {
            state.mermaidPreview.nativeFullscreen = false;
            applyMermaidPreviewFullscreen(false);
        }
    });
    els["mermaid-preview-download"]?.addEventListener("click", () => {
        const svg = els["mermaid-preview-canvas"]?.querySelector("svg");
        if (svg) downloadMermaidSvg(svg);
    });
    els["mermaid-preview-copy"]?.addEventListener("click", () => {
        if (state.mermaidPreview.source) copyCodeBlock(state.mermaidPreview.source, els["mermaid-preview-copy"]);
    });
    els["mermaid-preview-canvas"]?.addEventListener("wheel", event => {
        if (!event.ctrlKey && !event.metaKey) return;
        event.preventDefault();
        applyMermaidPreviewZoom(state.mermaidPreview.zoom + (event.deltaY < 0 ? 0.2 : -0.2));
    }, { passive: false });
    els["new-chat"].addEventListener("click", () => {
        if (!state.hasStarted && !els.question.value.trim() && !state.conversationFiles.length) { clearConversation(); return; }
        els["new-chat-dialog"].showModal();
    });
    els["cancel-new-chat"].addEventListener("click", () => closeDialog(els["new-chat-dialog"]));
    els["confirm-new-chat"].addEventListener("click", () => { els["new-chat-dialog"].close(); clearConversation(); });
    els["stop-button"].addEventListener("click", () => state.controller?.abort());
    els["toggle-rail"].addEventListener("click", () => toggleRail(!document.body.classList.contains("rail-open")));
    for (const id of ["close-rail", "rail-backdrop"]) els[id].addEventListener("click", () => { toggleRail(false); els["toggle-rail"].focus(); });
    document.addEventListener("keydown", event => {
        if (!document.body.classList.contains("rail-open") || els["file-picker"].open || els["new-chat-dialog"].open || els["mermaid-preview-dialog"]?.open) return;
        if (event.key === "Escape") { toggleRail(false); els["toggle-rail"].focus(); }
        if (event.key === "Tab") {
            const focusable = [...els["reference-panel"].querySelectorAll('button:not(:disabled), a[href], summary')].filter(el => el.getClientRects().length);
            const first = focusable[0], last = focusable.at(-1);
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
            else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
        }
    });
    window.matchMedia?.("(max-width: 860px)").addEventListener("change", () => toggleRail(false));
    els["chat-scroll"].addEventListener("scroll", () => {
        const el = els["chat-scroll"]; state.followOutput = el.scrollHeight - el.scrollTop - el.clientHeight < 70;
        els["jump-latest"].classList.toggle("hidden", state.followOutput);
    }, { passive: true });
    els["jump-latest"].addEventListener("click", () => { scrollToBottom(true); els["jump-latest"].classList.add("hidden"); });
    document.querySelectorAll(".prompt-card").forEach(button => button.addEventListener("click", () => {
        els.question.value = button.dataset.prompt; resizeQuestion(); syncComposer(); els.question.focus();
        if (!state.conversationFiles.length) openPicker();
    }));
    els["export-chat"].addEventListener("click", exportConversation);
    els["chat-inner"].addEventListener("click", event => {
        const mermaidButton = event.target?.closest?.("[data-mermaid-action]");
        if (mermaidButton) {
            const block = mermaidButton.closest(".mermaid-block");
            if (!block) return;
            const action = mermaidButton.dataset.mermaidAction;
            if (action === "toggle") toggleMermaidView(block);
            else if (action === "zoom") openMermaidPreview(block);
            else if (action === "download") downloadMermaidSvg(block.querySelector("[data-mermaid-stage] svg"));
            else if (action === "copy") {
                const source = block.querySelector(".mermaid-source pre code")?.textContent || "";
                copyCodeBlock(source, mermaidButton);
            }
            return;
        }
        const mermaidStage = event.target?.closest?.("[data-mermaid-stage]");
        if (mermaidStage) {
            const block = mermaidStage.closest(".mermaid-block");
            if (block?.dataset.state === "ready") openMermaidPreview(block);
            return;
        }
        const copyButton = event.target?.closest?.(".code-copy-button");
        if (copyButton) {
            const code = copyButton.closest(".code-block")?.querySelector("pre code");
            if (code) copyCodeBlock(code.textContent || "", copyButton);
            return;
        }
        const followUpButton = event.target?.closest?.(".follow-up-item");
        if (followUpButton) {
            if (followUpButton.disabled || isCurrentConversationBusy() || state.conversationDetailLoading) return;
            const question = (followUpButton.dataset.question || "").trim();
            if (!question) return;
            els.question.value = question;
            resizeQuestion();
            syncComposer();
            submit({ preventDefault() {} });
        }
    });
    document.addEventListener("visibilitychange", handleTitleWatchVisibilityChange);
    loadThinkingPreference(); renderThinkingControl();
    renderCatalog(); renderReferences(); toggleRail(false); refreshIcons();
    if (typeof window.fetch === "function") { loadConversations(); loadSkillCatalog(); }
})();
