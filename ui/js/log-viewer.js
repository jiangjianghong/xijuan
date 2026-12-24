const HIDDEN_DISCONNECT_DELAY_MS = 30000;
const RECONNECT_BASE_DELAY_MS = 1000;
const RECONNECT_MAX_DELAY_MS = 30000;
const RECONNECT_JITTER_RATIO = 0.2;
const MAX_RECONNECT_ATTEMPTS = 10;

/**
 * 实时日志查看器：通过 EventSource 订阅 /log/stream。
 */
const LogViewer = {
    source: null,
    active: false,
    paused: false,
    bufferedLines: [],
    _pendingEntries: [],
    _rafId: null,
    renderedCount: 0,
    visibleCount: 0,
    maxEntries: 5000,
    filters: { fileId: '', typeId: '' },
    els: {},
    reconnectTimer: null,
    reconnectAttempts: 0,
    hiddenDisconnectTimer: null,
    disconnectedByHidden: false,
    authBlocked: false,
    manualDisconnect: false,
    visibilityBound: false,

    init() {
        this.cacheElements();
        if (!this.els.container) return;

        this.bindEvents();
        this.loadFiles();
    },

    cacheElements() {
        this.els = {
            fileSelect: document.getElementById('runtime-log-file'),
            levelSelect: document.getElementById('runtime-log-level'),
            tailSelect: document.getElementById('runtime-log-tail'),
            connectBtn: document.getElementById('runtime-log-connect'),
            pauseBtn: document.getElementById('runtime-log-pause'),
            clearBtn: document.getElementById('runtime-log-clear'),
            copyBtn: document.getElementById('runtime-log-copy'),
            refreshBtn: document.getElementById('runtime-log-refresh'),
            status: document.getElementById('runtime-log-status'),
            currentFile: document.getElementById('runtime-log-current-file'),
            count: document.getElementById('runtime-log-count'),
            filterBar: document.getElementById('runtime-log-filters'),
            container: document.getElementById('runtime-log-container'),
        };
    },

    bindEvents() {
        this.bindVisibilityEvents();

        this.els.connectBtn?.addEventListener('click', () => {
            if (this.source || this.reconnectTimer) {
                this.disconnect();
            } else {
                this.connect();
            }
        });

        this.els.pauseBtn?.addEventListener('click', () => this.togglePause());
        this.els.clearBtn?.addEventListener('click', () => this.clear());
        this.els.copyBtn?.addEventListener('click', () => this.copyVisibleLogs());
        this.els.refreshBtn?.addEventListener('click', () => this.loadFiles());

        [this.els.fileSelect, this.els.levelSelect, this.els.tailSelect].forEach(el => {
            el?.addEventListener('change', () => {
                if (this.source || this.reconnectTimer) this.connect();
            });
        });

        // 状态文本在重连超上限后可点击重连
        this.els.status?.addEventListener('click', () => {
            if (this.els.status?.dataset?.reconnectReady === 'true') {
                this.connect();
            }
        });
        this.els.status?.addEventListener('keydown', event => {
            if ((event.key === 'Enter' || event.key === ' ') && this.els.status?.dataset?.reconnectReady === 'true') {
                event.preventDefault();
                this.connect();
            }
        });

        // 点击行内 file_id / type_id 激活筛选，或点击重连提示按钮（事件委托）
        this.els.container?.addEventListener('click', event => {
            const reconnectBtn = event.target.closest('[data-log-action="reconnect"]');
            if (reconnectBtn) {
                this.connect();
                return;
            }
            const target = event.target.closest('[data-filter-key]');
            if (!target) return;
            this.toggleFilter(target.dataset.filterKey, target.dataset.filterValue || '');
        });

        // 筛选栏内的移除按钮
        this.els.filterBar?.addEventListener('click', event => {
            const chip = event.target.closest('[data-filter-clear]');
            if (!chip) return;
            this.clearFilter(chip.dataset.filterClear);
        });
    },

    async loadFiles() {
        if (!this.els.fileSelect) return;

        try {
            const response = await fetch('/log/files');
            const result = await response.json();
            if (!response.ok || result.code !== 200) {
                throw new Error(result.message || '加载日志文件失败');
            }

            const files = result.data?.items || [];
            const current = result.data?.current || '';
            const options = ['<option value="">当前最新</option>'];
            files.forEach(file => {
                options.push(`<option value="${this.escapeHtml(file.name)}">${this.escapeHtml(file.name)}</option>`);
            });
            if (files.length === 0) {
                options.push('<option value="" disabled>暂无日志文件</option>');
            }
            this.els.fileSelect.innerHTML = options.join('');
            this.setCurrentFile(current || '-');
        } catch (error) {
            this.setStatus('error', '加载失败');
            Toast?.error?.(error.message || '加载日志文件失败');
        }
    },

    bindVisibilityEvents() {
        if (this.visibilityBound || typeof document === 'undefined' || typeof document.addEventListener !== 'function') {
            return;
        }
        document.addEventListener('visibilitychange', () => this.handleVisibilityChange());
        this.visibilityBound = true;
    },

    isDocumentHidden() {
        return typeof document !== 'undefined' && (document.visibilityState === 'hidden' || document.hidden === true);
    },

    clearReconnectTimer() {
        if (this.reconnectTimer != null) {
            clearTimeout(this.reconnectTimer);
            this.reconnectTimer = null;
        }
    },

    clearHiddenDisconnectTimer() {
        if (this.hiddenDisconnectTimer != null) {
            clearTimeout(this.hiddenDisconnectTimer);
            this.hiddenDisconnectTimer = null;
        }
    },

    closeSource() {
        const oldSource = this.source;
        this.source = null;
        if (!oldSource) return;
        oldSource.onerror = null;
        try {
            oldSource.close();
        } catch (error) {
            // 忽略已关闭实例的重复关闭异常
        }
    },

    computeReconnectDelay(attemptIndex) {
        const exponent = Math.max(0, Number(attemptIndex) || 0);
        const base = Math.min(RECONNECT_MAX_DELAY_MS, RECONNECT_BASE_DELAY_MS * Math.pow(2, exponent));
        const jitter = 1 + (Math.random() * 2 - 1) * RECONNECT_JITTER_RATIO;
        return Math.max(100, Math.round(base * jitter));
    },

    handleVisibilityChange() {
        if (this.isDocumentHidden()) {
            if (!this.source && this.reconnectTimer == null) return;
            this.clearHiddenDisconnectTimer();
            this.hiddenDisconnectTimer = setTimeout(() => {
                this.hiddenDisconnectTimer = null;
                if (!this.isDocumentHidden()) return;
                if (!this.source && this.reconnectTimer == null) return;
                this.disconnectedByHidden = true;
                this.clearReconnectTimer();
                this._cancelPendingFlush();
                this.closeSource();
                this.setConnectButton(false);
                this.setStatus('disconnected', '后台已暂停');
            }, HIDDEN_DISCONNECT_DELAY_MS);
            return;
        }

        this.clearHiddenDisconnectTimer();
        if (this.active && this.disconnectedByHidden && !this.manualDisconnect && !this.authBlocked) {
            this.disconnectedByHidden = false;
            this.connect();
        }
    },

    scheduleReconnect() {
        this.clearReconnectTimer();
        if (this.authBlocked || this.manualDisconnect || this.disconnectedByHidden) return;
        if (this.reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
            this.showReconnectPrompt();
            return;
        }
        const delay = this.computeReconnectDelay(this.reconnectAttempts);
        this.reconnectAttempts += 1;
        this.setStatus('reconnecting', `重连中 (${this.reconnectAttempts}/${MAX_RECONNECT_ATTEMPTS})`);
        this.reconnectTimer = setTimeout(() => {
            this.reconnectTimer = null;
            if (this.authBlocked || this.manualDisconnect || this.disconnectedByHidden) return;
            this.connect({ resetAttempts: false });
        }, delay);
    },

    showReconnectPrompt() {
        this.clearReconnectTimer();
        this.closeSource();
        this.setConnectButton(false);
        this.setStatus('disconnected', '连接已断开，点击重连');
        if (this.els.status) {
            if (this.els.status.dataset) this.els.status.dataset.reconnectReady = 'true';
            this.els.status.setAttribute?.('role', 'button');
            this.els.status.setAttribute?.('tabindex', '0');
            this.els.status.title = '点击重新连接日志流';
        }
        if (this.els.container) {
            this.els.container.querySelector('.runtime-log-reconnect-prompt')?.remove();
            const prompt = document.createElement('div');
            prompt.className = 'runtime-log-reconnect-prompt';
            prompt.innerHTML = '<button type="button" class="runtime-log-btn primary" data-log-action="reconnect">连接已断开，点击重连</button>';
            this.els.container.appendChild(prompt);
        }
    },

    clearReconnectPrompt() {
        if (this.els.status) {
            if (this.els.status.dataset) delete this.els.status.dataset.reconnectReady;
            this.els.status.removeAttribute?.('role');
            this.els.status.removeAttribute?.('tabindex');
            if (this.els.status.title === '点击重新连接日志流') this.els.status.title = '';
        }
        this.els.container?.querySelector('.runtime-log-reconnect-prompt')?.remove();
    },

    activate() {
        this.bindVisibilityEvents();
        this.active = true;
        this.loadFiles().finally(() => {
            if (this.active && !this.source && !this.authBlocked) this.connect();
        });
    },

    deactivate() {
        this.active = false;
        this.clearHiddenDisconnectTimer();
        this.disconnectedByHidden = false;
        this.disconnect(false);
    },

    connect(options = {}) {
        const resetAttempts = options.resetAttempts !== false;
        // 重连前清理旧定时器与旧 EventSource，避免快速切页产生双连接
        this.clearReconnectTimer();
        this.clearHiddenDisconnectTimer();
        this.closeSource();
        this.clearReconnectPrompt();
        this.disconnectedByHidden = false;
        this.manualDisconnect = false;
        this.authBlocked = false;
        if (resetAttempts) this.reconnectAttempts = 0;

        this.clear();

        const params = new URLSearchParams();
        params.set('tail', this.els.tailSelect?.value || '200');

        const file = this.els.fileSelect?.value || '';
        if (file) params.set('file', file);

        const level = this.els.levelSelect?.value || '';
        if (level) params.set('level', level);

        this.setStatus('reconnecting', '连接中');
        const source = new EventSource(`/log/stream?${params.toString()}`);
        this.source = source;
        source.addEventListener('auth_required', () => {
            if (this.source !== source) return;
            this.authBlocked = true;
            this.reconnectAttempts = 0;
            this.disconnect(false);
            this.setStatus('disconnected', '登录已失效');
            if (typeof Auth !== 'undefined' && typeof Auth.lock === 'function') Auth.lock();
        });
        this.setConnectButton(true);

        source.addEventListener('ready', event => {
            if (this.source !== source) return;
            const data = this.parseEvent(event);
            this.reconnectAttempts = 0;
            this.setStatus('connected', '已连接');
            this.setCurrentFile(data.file || '当前最新');
        });

        source.addEventListener('rotated', event => {
            if (this.source !== source) return;
            const data = this.parseEvent(event);
            this.setCurrentFile(data.file || '当前最新');
            this.appendSystemLine(data.message || '日志文件已切换');
        });

        source.addEventListener('line', event => {
            if (this.source !== source) return;
            this.handleLine(this.parseEvent(event));
        });

        source.addEventListener('heartbeat', event => {
            if (this.source !== source) return;
            const data = this.parseEvent(event);
            if (data.file) this.setCurrentFile(data.file);
            this.reconnectAttempts = 0;
            if (this.source === source) this.setStatus('connected', '已连接');
        });

        // 禁用原生 EventSource 3s 无限重连：主动 close 并改用手动指数退避
        source.onerror = () => {
            if (this.source !== source) return;
            this.closeSource();
            this.setConnectButton(false);
            if (this.authBlocked || this.manualDisconnect) return;
            this.scheduleReconnect();
        };
    },

    disconnect(showStatus = true) {
        this.manualDisconnect = true;
        this.clearReconnectTimer();
        this.clearHiddenDisconnectTimer();
        this._cancelPendingFlush();
        this.disconnectedByHidden = false;
        this.closeSource();
        this.clearReconnectPrompt();
        this.setConnectButton(false);
        if (showStatus) this.setStatus('disconnected', '已断开');
    },

    handleLine(data) {
        if (!data || !data.line) return;

        if (this.paused) {
            this.bufferedLines.push(data);
            if (this.bufferedLines.length > this.maxEntries) {
                this.bufferedLines.splice(0, this.bufferedLines.length - this.maxEntries);
            }
            this.updatePauseButton();
            return;
        }

        this.appendLine(data);
    },

    appendSystemLine(message) {
        this.appendLine({
            level: 'INFO',
            line: message,
            file: this.els.currentFile?.textContent || '',
        });
    },

    _cancelPendingFlush() {
        if (this._rafId !== null) {
            if (typeof cancelAnimationFrame === 'function') {
                cancelAnimationFrame(this._rafId);
            } else {
                clearTimeout(this._rafId);
            }
            this._rafId = null;
        }
        this._pendingEntries = [];
    },

    _scheduleFlush() {
        if (!this.els.container || this._rafId !== null) return;
        const run = () => this._flushPendingEntries();
        if (typeof requestAnimationFrame === 'function') {
            this._rafId = requestAnimationFrame(run);
        } else {
            this._rafId = setTimeout(run, 0);
        }
    },

    _buildEntryElement(data) {
        const rawLine = data.line || '';
        const parsed = this.parseLogLine(rawLine, data);
        const level = (parsed.level || 'INFO').toLowerCase();

        const entry = document.createElement('div');
        entry.className = `runtime-log-entry level-${level}`;
        entry.dataset.raw = rawLine;
        entry.dataset.typeId = parsed.typeId;
        entry.dataset.fileId = parsed.fileId;

        const typeCell = parsed.typeId && parsed.typeId !== '-'
            ? `<span class="runtime-log-type is-clickable" role="button" tabindex="-1" data-filter-key="typeId" data-filter-value="${this.escapeAttr(parsed.typeId)}" title="按此 type_id 筛选：${this.escapeAttr(parsed.typeId)}">${this.escapeHtml(parsed.typeId)}</span>`
            : `<span class="runtime-log-type" title="${this.escapeAttr(parsed.typeId)}">${this.escapeHtml(parsed.typeId)}</span>`;
        const fileCell = parsed.fileId && parsed.fileId !== '-'
            ? `<span class="runtime-log-file is-clickable" role="button" tabindex="-1" data-filter-key="fileId" data-filter-value="${this.escapeAttr(parsed.fileId)}" title="按此 file_id 筛选：${this.escapeAttr(parsed.fileId)}">${this.escapeHtml(parsed.fileId)}</span>`
            : `<span class="runtime-log-file" title="${this.escapeAttr(parsed.fileId)}">${this.escapeHtml(parsed.fileId)}</span>`;

        entry.innerHTML = `
            <span class="runtime-log-time">${this.escapeHtml(parsed.timestamp)}</span>
            <span class="runtime-log-level">${this.escapeHtml(parsed.level)}</span>
            ${typeCell}
            ${fileCell}
            <span class="runtime-log-text">${this.escapeHtml(parsed.message)}</span>
        `;

        const hidden = !this.matchesFilter(entry);
        if (hidden) entry.classList.add('is-filtered');
        return { entry, hidden };
    },

    appendLine(data) {
        if (!this.els.container || !data) return;
        this._pendingEntries.push(data);
        if (this._pendingEntries.length > this.maxEntries) {
            this._pendingEntries.splice(0, this._pendingEntries.length - this.maxEntries);
        }
        this._scheduleFlush();
    },

    _flushPendingEntries() {
        this._rafId = null;
        const container = this.els.container;
        if (!container || this._pendingEntries.length === 0) return;

        const batch = this._pendingEntries.splice(0);
        const items = batch.length > this.maxEntries
            ? batch.slice(batch.length - this.maxEntries)
            : batch;

        // 单帧内仅在批量插入前读取 1 次滚动位置，消除逐行强制同步回流
        const scrollTop = container.scrollTop || 0;
        const clientHeight = container.clientHeight || 0;
        const scrollHeight = container.scrollHeight || 0;
        const isAtBottom = clientHeight <= 0 || (scrollHeight - scrollTop - clientHeight) <= 24;

        const empty = container.querySelector('.runtime-log-empty');
        if (empty) empty.remove();

        const fragment = document.createDocumentFragment();
        let hasVisible = false;
        for (let i = 0; i < items.length; i += 1) {
            const { entry, hidden } = this._buildEntryElement(items[i]);
            fragment.appendChild(entry);
            this.renderedCount += 1;
            if (!hidden) {
                this.visibleCount += 1;
                hasVisible = true;
            }
        }

        container.appendChild(fragment);
        this.pruneEntries();
        this.updateCount();
        if (isAtBottom && hasVisible) {
            container.scrollTop = container.scrollHeight;
        }
    },

    pruneEntries() {
        const container = this.els.container;
        if (!container) return;
        while (container.childElementCount > this.maxEntries) {
            const first = container.firstElementChild;
            if (!first) break;
            if (first.classList?.contains('runtime-log-entry')) {
                if (!first.classList.contains('is-filtered')) {
                    this.visibleCount = Math.max(0, this.visibleCount - 1);
                }
                this.renderedCount = Math.max(0, this.renderedCount - 1);
            }
            first.remove();
        }
    },

    matchesFilter(entry) {
        const { fileId, typeId } = this.filters;
        if (fileId && entry.dataset.fileId !== fileId) return false;
        if (typeId && entry.dataset.typeId !== typeId) return false;
        return true;
    },

    toggleFilter(key, value) {
        if (key !== 'fileId' && key !== 'typeId') return;
        this.filters[key] = this.filters[key] === value ? '' : value;
        this.applyFilters();
    },

    clearFilter(key) {
        if (key === 'all') {
            this.filters = { fileId: '', typeId: '' };
        } else if (key === 'fileId' || key === 'typeId') {
            this.filters[key] = '';
        }
        this.applyFilters();
    },

    applyFilters() {
        const entries = this.els.container.querySelectorAll('.runtime-log-entry');
        let visible = 0;
        entries.forEach(entry => {
            const match = this.matchesFilter(entry);
            entry.classList.toggle('is-filtered', !match);
            if (match) visible += 1;
        });
        this.visibleCount = visible;
        this.renderFilterBar();
        this.updateCount();
        this.els.container.scrollTop = this.els.container.scrollHeight;
    },

    renderFilterBar() {
        if (!this.els.filterBar) return;
        const { fileId, typeId } = this.filters;
        const chips = [];
        if (typeId) {
            chips.push(`<span class="runtime-log-filter-chip" data-filter-clear="typeId" title="点击移除">type_id: ${this.escapeHtml(typeId)} <i data-lucide="x" class="w-3 h-3"></i></span>`);
        }
        if (fileId) {
            chips.push(`<span class="runtime-log-filter-chip" data-filter-clear="fileId" title="点击移除">file_id: ${this.escapeHtml(fileId)} <i data-lucide="x" class="w-3 h-3"></i></span>`);
        }
        if (chips.length === 0) {
            this.els.filterBar.innerHTML = '';
            this.els.filterBar.classList.remove('active');
            return;
        }
        chips.push('<button type="button" class="runtime-log-filter-clear-all" data-filter-clear="all">清除筛选</button>');
        this.els.filterBar.innerHTML = `<span class="runtime-log-filter-label">筛选</span>${chips.join('')}`;
        this.els.filterBar.classList.add('active');
        this.refreshIcons();
    },

    togglePause() {
        this.paused = !this.paused;
        if (!this.paused && this.bufferedLines.length > 0) {
            const pending = this.bufferedLines.splice(0);
            pending.forEach(line => this.appendLine(line));
        }
        this.updatePauseButton();
    },

    updatePauseButton() {
        if (!this.els.pauseBtn) return;
        const pending = this.bufferedLines.length;
        if (this.paused) {
            this.els.pauseBtn.classList.add('active');
            this.els.pauseBtn.innerHTML = `
                <i data-lucide="play" class="w-4 h-4"></i>
                <span>${pending ? `继续 ${pending}` : '继续'}</span>
            `;
        } else {
            this.els.pauseBtn.classList.remove('active');
            this.els.pauseBtn.innerHTML = `
                <i data-lucide="pause" class="w-4 h-4"></i>
                <span>暂停</span>
            `;
        }
        this.refreshIcons();
    },

    clear() {
        this._cancelPendingFlush();
        if (!this.els.container) return;
        this.renderedCount = 0;
        this.visibleCount = 0;
        this.bufferedLines = [];
        this.els.container.innerHTML = '<div class="runtime-log-empty">等待日志连接...</div>';
        this.updateCount();
        this.updatePauseButton();
    },

    async copyVisibleLogs() {
        // 存在筛选时只复制可见（未被筛掉）的行
        const lines = Array.from(this.els.container.querySelectorAll('.runtime-log-entry'))
            .filter(entry => !entry.classList.contains('is-filtered'))
            .map(entry => entry.dataset.raw || '')
            .filter(Boolean);

        if (lines.length === 0) {
            Toast?.info?.('当前没有可复制的日志');
            return;
        }

        try {
            await navigator.clipboard.writeText(lines.join('\n'));
            Toast?.success?.(`已复制 ${lines.length} 行日志`);
        } catch (error) {
            Toast?.error?.('复制失败');
        }
    },

    parseEvent(event) {
        try {
            return JSON.parse(event.data || '{}');
        } catch (error) {
            return {};
        }
    },

    extractTimestamp(line) {
        const matched = String(line || '').match(/^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})/);
        if (matched) return matched[1];
        return new Date().toLocaleTimeString('zh-CN', { hour12: false });
    },

    parseLogLine(line, data = {}) {
        const rawLine = String(line || '');
        const parts = rawLine.split(' | ');
        const hasStructuredLine = parts.length >= 5 && /^[A-Z]+$/.test(parts[1].trim());
        return {
            timestamp: data.timestamp || (hasStructuredLine ? parts[0].trim() : this.extractTimestamp(rawLine)),
            level: (data.level || (hasStructuredLine ? parts[1].trim() : 'INFO')).toUpperCase(),
            typeId: data.type_id || (hasStructuredLine ? parts[2].trim() : '-') || '-',
            fileId: data.file_id || (hasStructuredLine ? parts[3].trim() : '-') || '-',
            message: data.message || (hasStructuredLine ? parts.slice(4).join(' | ') : rawLine),
        };
    },

    setStatus(state, text) {
        if (!this.els.status) return;
        this.els.status.className = `runtime-log-status ${state}`;
        this.els.status.textContent = text;
        if (text !== '连接已断开，点击重连') {
            if (this.els.status.dataset) delete this.els.status.dataset.reconnectReady;
            this.els.status.removeAttribute?.('role');
            this.els.status.removeAttribute?.('tabindex');
        }
    },

    setCurrentFile(fileName) {
        if (this.els.currentFile) {
            this.els.currentFile.textContent = fileName || '-';
        }
    },

    updateCount() {
        if (!this.els.count) return;
        const total = Math.max(0, this.renderedCount);
        const hasFilter = this.filters.fileId || this.filters.typeId;
        this.els.count.textContent = hasFilter
            ? `${Math.max(0, this.visibleCount)} / ${total} 行`
            : `${total} 行`;
    },

    setConnectButton(connected) {
        if (!this.els.connectBtn) return;
        this.els.connectBtn.innerHTML = connected
            ? '<i data-lucide="unplug" class="w-4 h-4"></i><span>断开</span>'
            : '<i data-lucide="plug-zap" class="w-4 h-4"></i><span>连接</span>';
        this.els.connectBtn.classList.toggle('primary', !connected);
        this.refreshIcons();
    },

    refreshIcons() {
        if (typeof lucide !== 'undefined') {
            lucide.createIcons();
        }
    },

    escapeHtml(text) {
        if (typeof Utils !== 'undefined' && Utils.escapeHtml) {
            return Utils.escapeHtml(text);
        }
        const div = document.createElement('div');
        div.textContent = text || '';
        return div.innerHTML;
    },

    escapeAttr(text) {
        return this.escapeHtml(text).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    },
};

window.LogViewer = LogViewer;

document.addEventListener('DOMContentLoaded', () => {
    LogViewer.init();
});
