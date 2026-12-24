/**
 * 主应用模块
 * 上传和重试均使用异步接口，队列进度通过轮询 /file/processing 更新（出队时查 /file/{id}/status 定最终态）
 */

const MAX_CONCURRENT_UPLOADS = 3;
const MAX_DEQUEUE_STATUS_CONCURRENCY = 4;
const FILE_LIST_DEBOUNCE_MS = 300;

const App = {
    // 有界上传并发池状态（排队任务锁定入队瞬间的 typeId/params/parser）
    uploadQueue: [],
    activeUploads: 0,
    _uploadTasks: new Map(),

    // 全部处理中队列弹窗防竞态与防重入状态
    allQueueModalOpen: false,
    allQueueModalToken: 0,
    allQueueInFlight: false,
    allQueueTimer: null,
    _allQueueAbortController: null,
    _queuePollAbortController: null,

    // 状态
    state: {
        currentPage: 1,
        pageSize: 20,
        statusFilter: '',
        selectedIds: new Set(),
        queue: new Map(), // id -> { fileName, stage, progress, file?, uploadProgress?, error? }
        pollingInterval: null,
        pollingInFlight: false,
        pollingRequested: false,
        pollingEventsBound: false,
        queueRequestGeneration: 0,
        allQueuePolling: null, // 「全部队列」弹窗打开时的独立轮询句柄
        currentFileId: null,
    },

    // DOM 元素引用
    els: {},

    init() {
        this.cacheElements();
        this.bindEvents();
        Toast.init();
        RuleConfig.init();
        this.loadFileList();
        this.restoreProcessingQueue();
        this.startPolling();
        if (typeof lucide !== 'undefined') lucide.createIcons();

        const requestedPage = new URLSearchParams(window.location.search).get('page');
        if (requestedPage && document.getElementById(`page-${requestedPage}`)) {
            this.switchPage(requestedPage, { history: 'replace' });
        }

        // 初始化导航滑动指示器位置
        const activeBtn = document.querySelector('.nav-btn.active');
        if (activeBtn) {
            // 延迟一帧，确保布局已计算完成
            requestAnimationFrame(() => this.updateNavIndicator(activeBtn));
        }
    },

    /**
     * 恢复正在处理中的文件到队列。仅拉取「当前类型」的处理中文件。
     * 重建时保留正在「上传中」的临时项（尚无真实 file_id）。
     */
    async restoreProcessingQueue() {
        const typeId = API.getCurrentTypeId();
        const generation = ++this.state.queueRequestGeneration;
        try {
            const items = await API.getProcessing(typeId);
            if (generation !== this.state.queueRequestGeneration || API.getCurrentTypeId() !== typeId) return;
            const processingIds = new Set(items.map(item => item.file_id));
            // 只重建当前类型；保留本页正在等待/上传及切换类型前已跟踪的管线任务。
            for (const [id, it] of Array.from(this.state.queue.entries())) {
                if (!this._isUploadStage(it.stage) && it.typeId === typeId && !processingIds.has(id)) {
                    this.state.queue.delete(id);
                }
            }
            items.forEach(item => {
                this.state.queue.set(item.file_id, {
                    fileName: item.file_name,
                    stage: item.progress,
                    progress: Utils.getStageProgress(item.progress),
                    typeId,
                });
            });
            this.renderQueue();
        } catch (e) { /* 静默失败 */ }
    },

    cacheElements() {
        this.els = {
            uploadArea: document.getElementById('upload-area'),
            fileInput: document.getElementById('file-input'),
            queueContainer: document.getElementById('queue-container'),
            statusFilter: document.getElementById('status-filter'),
            batchDeleteBtn: document.getElementById('batch-delete-btn'),
            selectAll: document.getElementById('select-all'),
            fileListBody: document.getElementById('file-list-body'),
            pagination: document.getElementById('pagination'),
            drawerOverlay: document.getElementById('drawer-overlay'),
            detailDrawer: document.getElementById('detail-drawer'),
            drawerClose: document.getElementById('drawer-close'),
            drawerFilename: document.getElementById('drawer-filename'),
            drawerFilesize: document.getElementById('drawer-filesize'),
            timeline: document.getElementById('timeline'),
            errorSection: document.getElementById('error-section'),
            errorMessage: document.getElementById('error-message'),
            retryBtn: document.getElementById('retry-btn'),
            tabContent: document.getElementById('tab-content'),
        };
    },

    bindEvents() {
        // 上传区域
        this.els.uploadArea.addEventListener('click', () => this.els.fileInput.click());
        this.els.fileInput.addEventListener('change', (e) => {
            const files = Array.from(e.target.files);
            e.target.value = ''; // 同一份文件再次选择时仍然触发上传。
            this.handleFiles(files);
        });
        this.els.uploadArea.addEventListener('keydown', (e) => {
            if (e.target === this.els.uploadArea && (e.key === 'Enter' || e.key === ' ')) {
                e.preventDefault();
                this.els.fileInput.click();
            }
        });

        // 全页面分屏拖拽上传：拖至页面任意处，上传框左右拆分为「精准 / 快速」
        let dragDepth = 0;
        const uploadArea = this.els.uploadArea;
        const splitZones = Array.from(uploadArea.querySelectorAll('.upload-split-zone[data-drop-parser]'));
        const hasDraggedFiles = (e) => {
            const dt = e.dataTransfer;
            if (!dt) return false;
            if (Array.from(dt.types || []).includes('Files')) return true;
            if (dt.items && Array.from(dt.items).some(item => item.kind === 'file')) return true;
            return false;
        };
        const canSplitDrag = () => {
            const filesPage = (typeof uploadArea.closest === 'function' ? uploadArea.closest('.page-container') : null)
                || document.getElementById('page-file-processing');
            const modalOpen = document.querySelector('dialog[open], .rule-modal-overlay.active, #drawer-overlay.active');
            return !!(filesPage && filesPage.classList.contains('active') && !modalOpen);
        };
        const setHoveredZone = (parser) => {
            uploadArea.classList.toggle('has-zone-hover', !!parser);
            splitZones.forEach(z => z.classList.toggle('zone-hover', !!parser && z.dataset.dropParser === parser));
        };
        const resolveDropParser = (e) => {
            const directZone = e.target && e.target.closest ? e.target.closest('.upload-split-zone[data-drop-parser]') : null;
            if (directZone && uploadArea.contains(directZone)) {
                return directZone.dataset.dropParser;
            }
            const rect = uploadArea.getBoundingClientRect();
            if (rect.width > 0 && e.clientX >= rect.left && e.clientX <= rect.right && e.clientY >= rect.top && e.clientY <= rect.bottom) {
                return e.clientX < (rect.left + rect.width / 2) ? 'mineru' : 'pymupdf';
            }
            return null;
        };
        const clearSplitDrag = () => {
            dragDepth = 0;
            uploadArea.classList.remove('drag-split-active', 'drag-over', 'has-zone-hover');
            setHoveredZone(null);
        };

        window.addEventListener('dragenter', (e) => {
            if (!hasDraggedFiles(e)) return;
            e.preventDefault();
            dragDepth += 1;
            if (canSplitDrag()) {
                uploadArea.classList.add('drag-split-active');
                setHoveredZone(resolveDropParser(e));
            }
        });
        window.addEventListener('dragover', (e) => {
            if (!hasDraggedFiles(e)) return;
            e.preventDefault();
            if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
            if (canSplitDrag()) {
                uploadArea.classList.add('drag-split-active');
                setHoveredZone(resolveDropParser(e));
            } else {
                clearSplitDrag();
            }
        });
        window.addEventListener('dragleave', (e) => {
            if (!hasDraggedFiles(e) && dragDepth === 0) return;
            dragDepth = Math.max(0, dragDepth - 1);
            const leftWindow = !e.relatedTarget && (
                e.clientX <= 0 || e.clientY <= 0
                || e.clientX >= window.innerWidth || e.clientY >= window.innerHeight
            );
            if (dragDepth === 0 || leftWindow) clearSplitDrag();
        });
        window.addEventListener('drop', (e) => {
            if (!hasDraggedFiles(e)) return;
            e.preventDefault();
            const canDrop = canSplitDrag();
            const dropParser = canDrop ? resolveDropParser(e) : null;
            const droppedFiles = e.dataTransfer ? e.dataTransfer.files : null;
            clearSplitDrag();
            if (dropParser && droppedFiles && droppedFiles.length > 0) {
                this.handleFiles(droppedFiles, { presetParser: dropParser, fromDrop: true });
            }
        });
        window.addEventListener('blur', clearSplitDrag);
        window.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && dragDepth > 0) clearSplitDrag();
        });

        // 筛选
        this.els.statusFilter.addEventListener('change', () => {
            this.state.statusFilter = this.els.statusFilter.value;
            this.state.currentPage = 1;
            this.cancelScheduledLoadFileList();
            this.loadFileList();
        });

        // 全选
        this.els.selectAll.addEventListener('change', (e) => {
            this.toggleSelectAll(e.target.checked);
        });

        // 批量删除
        this.els.batchDeleteBtn.addEventListener('click', () => this.batchDelete());

        // 弹框关闭
        this.els.drawerClose.addEventListener('click', () => this.closeDrawer());
        this.els.drawerOverlay.addEventListener('click', (e) => {
            if (e.target === this.els.drawerOverlay) this.closeDrawer();
        });

        // 重试按钮
        this.els.retryBtn.addEventListener('click', () => this.retryCurrentFile());

        // 行操作 ⋯ 菜单：点击空白 / 滚动 / 缩放时关闭
        document.addEventListener('click', (e) => {
            const menu = document.getElementById('file-action-menu');
            if (menu && menu.classList.contains('open') && !menu.contains(e.target)) {
                this.closeActionMenu();
            }
        });
        window.addEventListener('scroll', () => this.closeActionMenu(), true);
        window.addEventListener('resize', () => this.closeActionMenu());

        // Tab 切换
        document.querySelectorAll('.tab-btn').forEach(btn => {
            btn.addEventListener('click', (e) => this.switchTab(e.currentTarget.dataset.tab));
        });

        // 上传队列卡片操作（等待中/上传中取消、失败重试与移除）
        this.els.queueContainer.addEventListener('click', (e) => {
            const button = e.target.closest('[data-queue-action]');
            if (!button) return;
            const card = button.closest('[data-id]');
            if (!card) return;
            if (button.dataset.queueAction === 'retry-upload') this.retryUpload(card.dataset.id);
            if (button.dataset.queueAction === 'cancel-upload') this.cancelUpload(card.dataset.id);
            if (button.dataset.queueAction === 'remove-upload') this.removeFromQueue(card.dataset.id);
        });
    },

    // ─────────────────────────────────────────────────────────
    // 上传处理（异步接口 + 轮询）
    // ─────────────────────────────────────────────────────────

    async handleFiles(files, options = {}) {
        const pdfFiles = Array.from(files).filter(f => f.name.toLowerCase().endsWith('.pdf'));
        if (pdfFiles.length === 0) {
            Toast.error('请选择 PDF 文件');
            return;
        }

        // 点击上传按钮选文件时，始终弹窗选择解析方式（有入参则一起收集）；
        // 通过分屏拖拽松手时，若无入参则直接按所选解析器发起上传，有入参则带入预设解析器弹窗确认。
        const typeId = API.getCurrentTypeId();
        const selection = await TypeParams.promptForUpload(typeId, {
            files: pdfFiles,
            presetParser: options.presetParser || null,
            requireParserChoice: !options.fromDrop,
        });
        if (selection === null) {
            Toast.info('已取消上传');
            return;
        }

        // 锁定入队瞬间的 typeId、入参与解析器，防止排队期间切换类型导致上传错目标
        const lockedParams = { ...(selection.params || {}) };
        const lockedParser = selection.parser || null;
        this._ensureUploadScheduler();
        pdfFiles.forEach(file => {
            const queueId = Utils.generateId();
            const task = {
                queueId,
                file,
                typeId,
                params: { ...lockedParams },
                parser: lockedParser,
                cancelled: false,
                started: false,
                xhr: null,
            };
            this._uploadTasks.set(queueId, task);
            this.uploadQueue.push(task);
            this.state.queue.set(queueId, {
                fileName: file.name,
                stage: 'waiting_upload',
                progress: 0,
                file,
                typeId,
                parser: task.parser,
                params: task.params,
                uploadProgress: 0,
                error: null,
            });
        });
        this.renderQueue();
        this._ensureQueuePollingActive();
        this._pumpUploadQueue();
    },

    _ensureUploadScheduler() {
        if (!Array.isArray(this.uploadQueue)) this.uploadQueue = [];
        if (typeof this.activeUploads !== 'number' || !Number.isFinite(this.activeUploads)) this.activeUploads = 0;
        if (!(this._uploadTasks instanceof Map)) this._uploadTasks = new Map();
    },

    _isUploadStage(stage) {
        return typeof stage === 'string' && (stage === 'waiting_upload' || stage.startsWith('upload'));
    },

    _pumpUploadQueue() {
        this._ensureUploadScheduler();
        while (this.activeUploads < MAX_CONCURRENT_UPLOADS && this.uploadQueue.length > 0) {
            const task = this.uploadQueue.shift();
            if (!task || task.cancelled) continue;
            if (!this.state.queue.has(task.queueId)) {
                task.cancelled = true;
                this._uploadTasks.delete(task.queueId);
                continue;
            }
            task.started = true;
            this.activeUploads += 1;
            this._startSingleUpload(task).finally(() => {
                task.xhr = null;
                this._uploadTasks.delete(task.queueId);
                this.activeUploads = Math.max(0, this.activeUploads - 1);
                this._pumpUploadQueue();
            });
        }
    },

    _uploadFileWithXhr(task, onProgress) {
        if (typeof XMLHttpRequest !== 'function') {
            return API.uploadFileAsync(task.file, task.typeId, onProgress, task.params || {}, task.parser || null);
        }
        return new Promise((resolve, reject) => {
            if (task.cancelled) {
                reject(new Error('上传已取消'));
                return;
            }
            const formData = new FormData();
            formData.append('file', task.file);
            if (task.params && Object.keys(task.params).length > 0) {
                formData.append('params', JSON.stringify(task.params));
            }
            const baseUrl = (typeof API !== 'undefined' && API.baseUrl) ? API.baseUrl : '';
            const tid = encodeURIComponent(task.typeId);
            const parserQuery = task.parser ? `&parser=${encodeURIComponent(task.parser)}` : '';
            const formatError = (typeof API !== 'undefined' && typeof API._formatError === 'function')
                ? (detail) => API._formatError(detail)
                : (detail) => (typeof detail === 'string' ? detail : '');
            const xhr = new XMLHttpRequest();
            task.xhr = xhr;
            xhr.open('POST', `${baseUrl}/file/parse?mode=async&type_id=${tid}${parserQuery}`);
            xhr.timeout = (typeof UPLOAD_TIMEOUT_MS === 'number' && UPLOAD_TIMEOUT_MS > 0)
                ? UPLOAD_TIMEOUT_MS
                : ((typeof API !== 'undefined' && typeof API.UPLOAD_TIMEOUT_MS === 'number' && API.UPLOAD_TIMEOUT_MS > 0)
                    ? API.UPLOAD_TIMEOUT_MS
                    : 120000);
            xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');

            xhr.upload.onprogress = event => {
                if (typeof onProgress !== 'function') return;
                onProgress(event.lengthComputable && event.total > 0
                    ? event.loaded / event.total * 100
                    : null);
            };

            xhr.onload = () => {
                if (xhr.status === 401 && typeof Auth !== 'undefined' && typeof Auth.lock === 'function') {
                    Auth.lock();
                }
                let payload = {};
                try {
                    payload = xhr.responseText ? JSON.parse(xhr.responseText) : {};
                } catch (error) {
                    reject(new Error('上传响应格式错误'));
                    return;
                }
                if (xhr.status >= 200 && xhr.status < 300) {
                    if (typeof onProgress === 'function') onProgress(100);
                    resolve(payload);
                    return;
                }
                reject(new Error(formatError(payload.detail) || `上传失败: ${xhr.status}`));
            };
            xhr.onerror = () => reject(new Error('上传失败: 网络连接异常'));
            xhr.ontimeout = () => {
                const err = new Error('上传超时，请检查网络后重试');
                err.name = 'TimeoutError';
                err.isTimeout = true;
                reject(err);
            };
            xhr.onabort = () => {
                const err = new Error('上传已取消');
                err.name = 'AbortError';
                err.isAbort = true;
                reject(err);
            };
            xhr.send(formData);
        });
    },

    async _startSingleUpload(task) {
        if (task.cancelled || !this.state.queue.has(task.queueId)) return;
        const tempId = task.queueId;
        const file = task.file;
        const typeId = task.typeId;

        this.addToQueue(tempId, file.name, 'uploading', 0, {
            file,
            typeId,
            parser: task.parser || null,
            // 入队时把参数与解析器存下来，重试上传直接复用，不再弹窗
            params: task.params || {},
            uploadProgress: 0,
            error: null,
        });

        try {
            const result = await this._uploadFileWithXhr(task, percent => {
                this.updateUploadProgress(tempId, percent);
            });
            if (task.cancelled || !this.state.queue.has(tempId)) return;
            const fileId = result.data && result.data.file_id;

            if (fileId) {
                // 原位切换为真实文件 ID，后续由轮询驱动管线进度。
                // 上传完成时后端状态是 queued（等 global_pipeline 令牌），
                // 乐观显示成 parsing 会让排队中的文件看起来已经在解析
                this.replaceQueueId(tempId, fileId, {
                    fileName: file.name,
                    stage: 'queued',
                    progress: Utils.getStageProgress('queued'),
                    typeId,
                });
                Toast.info(`${file.name} 已提交处理`);
            } else {
                this.removeFromQueue(tempId);
                Toast.info(result.message || `${file.name} 已提交`);
            }

            this.scheduleLoadFileList();
        } catch (error) {
            if (task.cancelled) return;
            const item = this.state.queue.get(tempId);
            if (item) {
                this.updateQueueItem(tempId, {
                    stage: 'upload_failed',
                    error: error.message,
                    progress: 0,
                });
            }
            Toast.error(`上传失败: ${error.message}`);
        } finally {
            if (this.els.fileInput) this.els.fileInput.value = '';
        }
    },

    uploadFile(file, retryId = null, uploadTypeId = null, params = null, parser = null) {
        this._ensureUploadScheduler();
        const tempId = retryId || Utils.generateId();
        const existing = this._uploadTasks.get(tempId);
        if (existing && !existing.cancelled) return;
        const typeId = uploadTypeId || API.getCurrentTypeId();
        const task = {
            queueId: tempId,
            file,
            typeId,
            params: { ...(params || {}) },
            parser: parser || null,
            cancelled: false,
            started: false,
            xhr: null,
        };
        this._uploadTasks.set(tempId, task);
        this.uploadQueue.push(task);
        this.addToQueue(tempId, file.name, 'waiting_upload', 0, {
            file,
            typeId,
            parser: task.parser,
            params: task.params,
            uploadProgress: 0,
            error: null,
        });
        this._ensureQueuePollingActive();
        this._pumpUploadQueue();
    },

    cancelUpload(id, options = {}) {
        this._ensureUploadScheduler();
        const task = this._uploadTasks.get(id);
        if (task) {
            task.cancelled = true;
            if (!task.started) {
                this.uploadQueue = this.uploadQueue.filter(item => item.queueId !== id);
                this._uploadTasks.delete(id);
            } else if (task.xhr && typeof task.xhr.abort === 'function') {
                task.xhr.abort();
            }
        }
        this.state.queue.delete(id);
        if (!options.skipRender) this.renderQueue();
    },

    // ─────────────────────────────────────────────────────────
    // 队列管理
    // ─────────────────────────────────────────────────────────

    _ensureQueueRenderState() {
        if (!(this._queueCardSnapshots instanceof Map)) {
            this._queueCardSnapshots = new Map();
        }
        if (typeof this._queueRenderGeneration !== 'number') {
            this._queueRenderGeneration = 0;
        }
    },

    _isQueueUploadCardStage(stage) {
        return stage === 'waiting_upload' || stage === 'uploading' || stage === 'upload_failed';
    },

    _buildQueueSnapshot(item) {
        const isUpload = this._isQueueUploadCardStage(item.stage);
        const stageText = isUpload
            ? (item.stage === 'waiting_upload' ? '等待上传' : (item.stage === 'upload_failed' ? '上传失败' : '上传中'))
            : Utils.getStatusText(item.stage);
        return {
            kind: isUpload ? 'upload' : 'pipeline',
            stage: item.stage,
            progress: Number(item.progress) || 0,
            fileName: String(item.fileName ?? ''),
            error: isUpload && item.stage === 'upload_failed' ? String(item.error || '') : '',
            uploadProgress: item.stage === 'upload_failed'
                ? 100
                : (item.stage === 'uploading' ? item.uploadProgress : null),
            text: stageText,
        };
    },

    _buildUploadActionsHtml(stage) {
        if (stage === 'upload_failed') {
            return '<button type="button" class="queue-upload-action" data-queue-action="retry-upload" title="重试上传"><i data-lucide="rotate-ccw"></i><span>重试</span></button><button type="button" class="queue-upload-action" data-queue-action="remove-upload" title="移除"><i data-lucide="x"></i><span>移除</span></button>';
        }
        if (stage === 'waiting_upload') {
            return '<button type="button" class="queue-upload-action" data-queue-action="cancel-upload" title="取消等待上传"><i data-lucide="x"></i><span>取消</span></button>';
        }
        return '<span class="queue-upload-percent" data-upload-percent>上传中</span><button type="button" class="queue-upload-action" data-queue-action="cancel-upload" title="取消上传"><i data-lucide="x"></i><span>取消</span></button>';
    },

    _buildQueueCardHtml(id, snapshot) {
        const safeId = Utils.escapeHtml(id);
        const safeName = Utils.escapeHtml(snapshot.fileName);
        if (snapshot.kind === 'upload') {
            const waiting = snapshot.stage === 'waiting_upload';
            const failed = snapshot.stage === 'upload_failed';
            const errorHtml = failed && snapshot.error
                ? `<div class="queue-upload-error" title="${Utils.escapeHtml(snapshot.error)}">${Utils.escapeHtml(snapshot.error)}</div>`
                : '';
            return `
                <div class="queue-upload-card${failed ? ' is-upload-failed' : ''}${waiting ? ' is-waiting-upload' : ''}" data-id="${safeId}">
                    <svg class="queue-upload-outline" viewBox="0 0 266 108" aria-hidden="true">
                        <path data-upload-progress-guide d="M133 2 H246 A18 18 0 0 1 264 20 V88 A18 18 0 0 1 246 106 H20 A18 18 0 0 1 2 88 V20 A18 18 0 0 1 20 2 H133" fill="none" stroke="none"></path>
                        <path data-upload-progress-path d="" fill="none"></path>
                    </svg>
                    <div class="queue-upload-main">
                        <div class="queue-upload-icon"><i data-lucide="${waiting ? 'clock' : 'upload-cloud'}"></i></div>
                        <div class="queue-upload-copy">
                            <div class="queue-card-name" title="${safeName}">${safeName}</div>
                            <div class="queue-card-stage">${snapshot.text}</div>
                            ${errorHtml}
                        </div>
                    </div>
                    <div class="queue-upload-actions">${this._buildUploadActionsHtml(snapshot.stage)}</div>
                </div>
            `;
        }
        return `
            <div class="queue-card" data-id="${safeId}">
                <div class="queue-card-name" title="${safeName}">${safeName}</div>
                <div class="queue-progress">
                    <div class="queue-progress-bar" style="width: ${snapshot.progress}%"></div>
                </div>
                <div class="queue-card-stage">${Utils.escapeHtml(snapshot.text)}</div>
            </div>
        `;
    },

    _createQueueCardElement(id, snapshot) {
        const wrapper = document.createElement('div');
        wrapper.innerHTML = this._buildQueueCardHtml(id, snapshot).trim();
        return wrapper.firstElementChild || (wrapper.children && wrapper.children[0]) || null;
    },

    _createEmptyQueueElement() {
        const el = document.createElement('div');
        el.className = 'queue-empty';
        const title = document.createElement('span');
        title.textContent = '队列已就绪';
        const desc = document.createElement('small');
        desc.textContent = '上传文件后，可在这里跟踪处理进度';
        el.appendChild(title);
        el.appendChild(desc);
        return el;
    },

    _hydrateQueueIcons(rootEl) {
        if (!rootEl || typeof lucide === 'undefined' || typeof lucide.createIcons !== 'function') return;
        if (typeof rootEl.querySelectorAll !== 'function') return;
        if (rootEl.querySelectorAll('[data-lucide]').length === 0) return;
        // 当前引入的 lucide 版本支持 root 参数，仅扫描新增/变更的局部节点
        lucide.createIcons({ root: rootEl });
    },

    _patchQueueCard(card, prev, next) {
        if (next.kind === 'upload') {
            if (!prev || prev.stage !== next.stage) {
                const waiting = next.stage === 'waiting_upload';
                const failed = next.stage === 'upload_failed';
                const nextClass = `queue-upload-card${failed ? ' is-upload-failed' : ''}${waiting ? ' is-waiting-upload' : ''}`;
                if (card.className !== nextClass) card.className = nextClass;

                const prevWaiting = prev && prev.stage === 'waiting_upload';
                if (!prev || prevWaiting !== waiting) {
                    const iconWrap = card.querySelector('.queue-upload-icon');
                    if (iconWrap) {
                        iconWrap.innerHTML = `<i data-lucide="${waiting ? 'clock' : 'upload-cloud'}"></i>`;
                        this._hydrateQueueIcons(iconWrap);
                    }
                }

                const actionsEl = card.querySelector('.queue-upload-actions');
                if (actionsEl) {
                    actionsEl.innerHTML = this._buildUploadActionsHtml(next.stage);
                    this._hydrateQueueIcons(actionsEl);
                }
            }

            if (!prev || prev.fileName !== next.fileName) {
                const nameEl = card.querySelector('.queue-card-name');
                if (nameEl) {
                    nameEl.textContent = next.fileName;
                    nameEl.setAttribute('title', next.fileName);
                }
            }

            if (!prev || prev.text !== next.text) {
                const stageEl = card.querySelector('.queue-card-stage');
                if (stageEl) stageEl.textContent = next.text;
            }

            if (!prev || prev.error !== next.error) {
                const copyEl = card.querySelector('.queue-upload-copy');
                let errorEl = card.querySelector('.queue-upload-error');
                if (next.error) {
                    if (!errorEl && copyEl) {
                        errorEl = document.createElement('div');
                        errorEl.className = 'queue-upload-error';
                        copyEl.appendChild(errorEl);
                    }
                    if (errorEl) {
                        errorEl.textContent = next.error;
                        errorEl.setAttribute('title', next.error);
                    }
                } else if (errorEl && errorEl.parentNode) {
                    errorEl.parentNode.removeChild(errorEl);
                }
            }

            if ((next.stage === 'uploading' || next.stage === 'upload_failed')
                && (!prev || prev.stage !== next.stage || prev.uploadProgress !== next.uploadProgress)
                && typeof QueueProgress !== 'undefined') {
                QueueProgress.updateCard(card, next.uploadProgress);
            }
            return;
        }

        if (!prev || prev.fileName !== next.fileName) {
            const nameEl = card.querySelector('.queue-card-name');
            if (nameEl) {
                nameEl.textContent = next.fileName;
                nameEl.setAttribute('title', next.fileName);
            }
        }
        if (!prev || prev.progress !== next.progress) {
            const barEl = card.querySelector('.queue-progress-bar');
            if (barEl && barEl.style) {
                barEl.style.width = `${next.progress}%`;
            }
        }
        if (!prev || prev.text !== next.text) {
            const stageEl = card.querySelector('.queue-card-stage');
            if (stageEl) stageEl.textContent = next.text;
        }
    },

    addToQueue(id, fileName, stage, progress, extra = {}, options = {}) {
        const current = this.state.queue.get(id) || {};
        this.state.queue.set(id, { ...current, ...extra, fileName, stage, progress });
        if (!options.skipRender) this.renderQueue();
    },

    replaceQueueId(oldId, newId, nextItem) {
        const nextQueue = new Map();
        for (const [id, item] of this.state.queue.entries()) {
            nextQueue.set(id === oldId ? newId : id, id === oldId ? nextItem : item);
        }
        this.state.queue = nextQueue;
        this.state.queueRequestGeneration += 1;
        if (this.state.pollingInFlight) this.state.pollingRequested = true;
        this.renderQueue();
    },

    updateUploadProgress(id, percent) {
        const item = this.state.queue.get(id);
        if (!item) return;
        item.uploadProgress = percent;
        this._ensureQueueRenderState();
        const snap = this._queueCardSnapshots.get(id);
        if (snap && snap.stage === 'uploading') snap.uploadProgress = percent;
        const safeId = typeof CSS !== 'undefined' && CSS.escape
            ? CSS.escape(id)
            : String(id).replace(/(["\\])/g, '\\$1');
        const card = this.els.queueContainer.querySelector(`[data-id="${safeId}"]`);
        if (card && typeof QueueProgress !== 'undefined') QueueProgress.updateCard(card, percent);
    },

    async retryUpload(id) {
        const item = this.state.queue.get(id);
        if (!item || !item.file || item.stage !== 'upload_failed') return;
        // 复用入队时存下的入参和解析方式，不再弹窗——重试的是同一次上传意图
        await this.uploadFile(item.file, id, item.typeId, item.params || {}, item.parser || null);
    },

    updateQueueItem(id, patchOrStage, progressOrOptions, maybeOptions) {
        const item = this.state.queue.get(id);
        if (!item) return false;

        let patch;
        let options;
        if (patchOrStage && typeof patchOrStage === 'object') {
            patch = patchOrStage;
            options = progressOrOptions || {};
        } else {
            patch = { stage: patchOrStage, progress: progressOrOptions };
            options = maybeOptions || {};
        }

        let changed = false;
        const allowedKeys = ['fileName', 'stage', 'progress', 'error', 'uploadProgress', 'typeId', 'parser', 'params', 'file'];
        for (const key of allowedKeys) {
            if (!Object.prototype.hasOwnProperty.call(patch, key)) continue;
            const nextVal = patch[key];
            if (item[key] !== nextVal) {
                item[key] = nextVal;
                changed = true;
            }
        }

        if (changed && !options.skipRender) {
            this.renderQueue();
        }
        return changed;
    },

    removeFromQueue(id, options = {}) {
        this._ensureUploadScheduler();
        const task = this._uploadTasks.get(id);
        if (task && !task.cancelled) {
            this.cancelUpload(id, options);
            return;
        }
        const existed = this.state.queue.delete(id);
        if (existed && !options.skipRender) this.renderQueue();
    },

    renderQueue() {
        this._ensureQueueRenderState();
        this._queueRenderGeneration += 1;
        document.dispatchEvent(new CustomEvent('workbench:queue', { detail: { items: [...this.state.queue.values()] } }));

        const container = this.els && this.els.queueContainer;
        if (!container) return;

        if (this.state.queue.size === 0) {
            this._queueCardSnapshots.clear();
            const children = Array.from(container.children || []);
            const alreadyEmpty = children.length === 1
                && children[0].classList
                && children[0].classList.contains('queue-empty');
            if (alreadyEmpty) return;
            for (const child of children) {
                container.removeChild(child);
            }
            container.appendChild(this._createEmptyQueueElement());
            return;
        }

        // 1) 索引现存卡片并移除已出队/占位/重复节点
        const existingCards = new Map();
        const children = Array.from(container.children || []);
        for (const child of children) {
            const cardId = typeof child.getAttribute === 'function'
                ? child.getAttribute('data-id')
                : (child.dataset ? child.dataset.id : null);
            if (!cardId || !this.state.queue.has(cardId) || existingCards.has(cardId)) {
                container.removeChild(child);
                if (cardId && !this.state.queue.has(cardId)) {
                    this._queueCardSnapshots.delete(cardId);
                }
            } else {
                existingCards.set(cardId, child);
            }
        }
        for (const cachedId of Array.from(this._queueCardSnapshots.keys())) {
            if (!this.state.queue.has(cachedId)) {
                this._queueCardSnapshots.delete(cachedId);
            }
        }

        // 2) 按队列顺序增量新增/差异更新/按需重排，绝不整容器覆写 innerHTML
        let cursor = container.firstElementChild || null;
        this.state.queue.forEach((item, id) => {
            const nextSnap = this._buildQueueSnapshot(item);
            const prevSnap = this._queueCardSnapshots.get(id);
            let card = existingCards.get(id);

            const cardIsUpload = card && card.classList && typeof card.classList.contains === 'function'
                ? card.classList.contains('queue-upload-card')
                : (prevSnap ? prevSnap.kind === 'upload' : nextSnap.kind === 'upload');
            const kindChanged = !!card && ((cardIsUpload ? 'upload' : 'pipeline') !== nextSnap.kind);

            if (!card || kindChanged) {
                const newCard = this._createQueueCardElement(id, nextSnap);
                if (!newCard) return;
                if (card) {
                    if (card === cursor) {
                        container.replaceChild(newCard, card);
                    } else {
                        container.removeChild(card);
                        container.insertBefore(newCard, cursor);
                    }
                } else {
                    container.insertBefore(newCard, cursor);
                }
                card = newCard;
                existingCards.set(id, card);
                this._hydrateQueueIcons(card);
                if ((nextSnap.stage === 'uploading' || nextSnap.stage === 'upload_failed')
                    && typeof QueueProgress !== 'undefined') {
                    QueueProgress.updateCard(card, nextSnap.uploadProgress);
                }
                this._queueCardSnapshots.set(id, nextSnap);
            } else {
                if (card !== cursor) {
                    container.insertBefore(card, cursor);
                }
                const isSame = prevSnap
                    && prevSnap.kind === nextSnap.kind
                    && prevSnap.stage === nextSnap.stage
                    && prevSnap.progress === nextSnap.progress
                    && prevSnap.fileName === nextSnap.fileName
                    && prevSnap.error === nextSnap.error
                    && prevSnap.text === nextSnap.text
                    && prevSnap.uploadProgress === nextSnap.uploadProgress;
                if (!isSame) {
                    this._patchQueueCard(card, prevSnap, nextSnap);
                    this._queueCardSnapshots.set(id, nextSnap);
                }
            }

            cursor = card.nextElementSibling || null;
        });
    },

    // ─────────────────────────────────────────────────────────
    // 全部处理中队列弹窗（跨类型）
    // ─────────────────────────────────────────────────────────

    async openAllQueueModal() {
        if (this._isAuthLocked()) return;
        this.closeAllQueueModal();
        const overlay = document.getElementById('allqueue-modal-overlay');
        if (overlay) overlay.classList.add('active');
        const list = document.getElementById('allqueue-list');
        if (list && !list._clickBound) {
            list.addEventListener('click', (e) => this.onAllQueueClick(e));
            list._clickBound = true;
        }
        this.allQueueModalOpen = true;
        const token = ++this.allQueueModalToken;
        await this.refreshAllQueue(token);
        if (!this.allQueueModalOpen || token !== this.allQueueModalToken || this._isAuthLocked()) return;
        // 打开期间独立轮询（数据量小，一次请求拿全部处理中）
        this.allQueueTimer = setInterval(() => {
            if (!this.allQueueModalOpen || token !== this.allQueueModalToken || this._isAuthLocked()) {
                this.closeAllQueueModal();
                return;
            }
            this.refreshAllQueue(token);
        }, 3000);
        this.state.allQueuePolling = this.allQueueTimer;
    },

    closeAllQueueModal() {
        this.allQueueModalOpen = false;
        this.allQueueModalToken = (this.allQueueModalToken || 0) + 1;
        if (this._allQueueAbortController) {
            try { this._allQueueAbortController.abort(); } catch (_) {}
            this._allQueueAbortController = null;
        }
        const overlay = document.getElementById('allqueue-modal-overlay');
        if (overlay) overlay.classList.remove('active');
        if (this.allQueueTimer) {
            clearInterval(this.allQueueTimer);
            this.allQueueTimer = null;
        }
        if (this.state.allQueuePolling) {
            clearInterval(this.state.allQueuePolling);
            this.state.allQueuePolling = null;
        }
    },

    async refreshAllQueue(token = this.allQueueModalToken) {
        if (!this.allQueueModalOpen || token !== this.allQueueModalToken || this._isAuthLocked()) return;
        if (this.allQueueInFlight) return;
        const list = document.getElementById('allqueue-list');
        if (!list) return;
        this.allQueueInFlight = true;
        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        this._allQueueAbortController = controller;
        let items;
        try {
            items = await API.getProcessing(undefined, controller ? { signal: controller.signal } : undefined); // 不传 type_id = 全部类型
        } catch (e) {
            if (this._isAuthLocked() || (controller && controller.signal.aborted)) return;
            console.warn(e);
            return;
        } finally {
            if (this._allQueueAbortController === controller) this._allQueueAbortController = null;
            this.allQueueInFlight = false;
        }
        if (!this.allQueueModalOpen || token !== this.allQueueModalToken || this._isAuthLocked()) return;
        if (!items.length) {
            list.innerHTML = '<div class="allqueue-empty">暂无处理任务</div>';
            return;
        }
        // 跳转所需的值经 data-* 属性传递并由事件委托读取，避免把用户自由文本
        // （类型名等）拼进内联 onclick 造成引号截断 / XSS。escapeAttr 转义含引号。
        const escapeAttr = (s) => Utils.escapeHtml(s == null ? '' : String(s))
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
        list.innerHTML = items.map(item => {
            const typeName = item.type_name || item.type_id || 'default';
            const stageText = Utils.getStatusText(item.progress);
            const pct = Utils.getStageProgress(item.progress);
            const projectId = item.project_id == null ? '' : item.project_id;
            return `
                <div class="allqueue-item"
                     data-file-id="${escapeAttr(item.file_id)}"
                     data-type-id="${escapeAttr(item.type_id)}"
                     data-type-name="${escapeAttr(typeName)}"
                     data-project-id="${escapeAttr(projectId)}">
                    <div class="allqueue-item-main">
                        <div class="allqueue-item-name" title="${escapeAttr(item.file_name)}">${Utils.escapeHtml(item.file_name)}</div>
                        <span class="allqueue-item-type">${Utils.escapeHtml(typeName)}</span>
                        <div class="queue-progress">
                            <div class="queue-progress-bar" style="width: ${pct}%"></div>
                        </div>
                    </div>
                    <div class="allqueue-item-stage">${stageText}</div>
                </div>
            `;
        }).join('');
    },

    // 从「全部队列」点击某项：切到该类型/项目并打开其详情。
    // 事件委托：从被点击项的 data-* 读取参数（值已在渲染时转义）。
    async onAllQueueClick(e) {
        const el = e.target.closest('.allqueue-item');
        if (!el) return;
        const fileId = el.dataset.fileId;
        const typeId = el.dataset.typeId;
        const typeName = el.dataset.typeName;
        const projectId = el.dataset.projectId || null;
        this.closeAllQueueModal();
        if (typeof DocTypeManager !== 'undefined' && DocTypeManager.switchTo) {
            try {
                await DocTypeManager.switchTo(typeId, typeName, projectId);
            } catch (err) { console.warn(err); }
        }
        this.openDrawer(fileId);
    },

    // ─────────────────────────────────────────────────────────
    // 文件列表
    // ─────────────────────────────────────────────────────────

    cancelScheduledLoadFileList() {
        if (this._loadFileListTimer) {
            clearTimeout(this._loadFileListTimer);
            this._loadFileListTimer = null;
        }
    },

    scheduleLoadFileList(delay = FILE_LIST_DEBOUNCE_MS) {
        const waitMs = Math.max(0, Number(delay) || 0);
        this.cancelScheduledLoadFileList();
        if (this._isAuthLocked()) return;
        this._loadFileListTimer = setTimeout(() => {
            this._loadFileListTimer = null;
            if (this._isAuthLocked()) return;
            this.loadFileList();
        }, waitMs);
    },

    async loadFileList() {
        // 主动刷新立即取消待决防抖，防止旧请求定时器紧跟其后再发一次或覆盖新筛选视图
        this.cancelScheduledLoadFileList();
        const generation = this._fileListGeneration = (this._fileListGeneration || 0) + 1;
        const typeId = API.getCurrentTypeId();
        const section = document.querySelector('.file-list-section');
        section?.setAttribute('aria-busy', 'true');
        try {
            const data = await API.getFileList(
                this.state.currentPage,
                this.state.pageSize,
                this.state.statusFilter
            );
            // 切换类型、筛选或分页后，较晚返回的旧请求不得覆盖当前视图。
            if (generation !== this._fileListGeneration || typeId !== API.getCurrentTypeId()) return;
            const viewKey = `${typeId}:${this.state.currentPage}:${this.state.statusFilter}`;
            if (this._fileListViewKey !== viewKey) this.state.selectedIds.clear();
            this._fileListViewKey = viewKey;
            const visibleIds = new Set(data.items.map(item => item.file_id));
            this.state.selectedIds.forEach(id => { if (!visibleIds.has(id)) this.state.selectedIds.delete(id); });
            this.renderFileList(data);
            this.updateSelectAllState();
            this.renderPagination(data);
            document.dispatchEvent(new CustomEvent('workbench:files', { detail: { total: data.total, page: data.page, count: data.items.length } }));
        } catch (error) {
            if (generation !== this._fileListGeneration) return;
            if (!this.els.fileListBody.children.length) {
                this.els.fileListBody.innerHTML = '<tr><td colspan="7"><div class="workspace-empty"><strong>暂时无法加载文档库</strong><p>请检查连接后重试。</p><button class="btn btn-secondary" type="button" onclick="App.loadFileList()">重新加载</button></div></td></tr>';
            }
            Toast.error('加载文件列表失败');
            document.dispatchEvent(new CustomEvent('workbench:files', { detail: { error: true } }));
        } finally {
            if (generation === this._fileListGeneration) section?.setAttribute('aria-busy', 'false');
        }
    },

    renderFileList(data) {
        this._fileItems = {};
        if (data.items.length === 0) {
            this.els.fileListBody.innerHTML = `
                <tr><td colspan="7">
                    <div class="workspace-empty"><strong>${this.state.statusFilter ? '没有符合此状态的文件' : '文档库等待第一份文件'}</strong>
                    <p>${this.state.statusFilter ? '试试其他处理状态，或清除筛选。' : '上传 PDF 后，解析结果、提取字段与分析结论将在这里汇集。'}</p>
                    <button class="btn btn-secondary" type="button" onclick="${this.state.statusFilter ? "App.clearFileFilter()" : "document.getElementById('file-input').click()"}">${this.state.statusFilter ? '清除筛选' : '选择 PDF 文件'}</button></div>
                </td></tr>
            `;
            this.updateBatchDeleteBtn();
            return;
        }

        let html = '';
        this._fileItems = {};
        data.items.forEach((item, index) => {
            this._fileItems[item.file_id] = item;
            const statusClass = Utils.getStatusClass(item.progress);
            const statusText = Utils.getStatusText(item.progress);
            const parserBadge = Utils.formatParserBadge(item.parser);
            const isSelected = this.state.selectedIds.has(item.file_id);
            const safeName = Utils.escapeHtml(item.file_name).replace(/"/g, '&quot;');

            html += `
                <tr data-id="${item.file_id}" class="${isSelected ? 'selected' : ''}">
                    <td class="col-checkbox" onclick="event.stopPropagation()">
                        <input type="checkbox" aria-label="选择文件 ${safeName}" ${isSelected ? 'checked' : ''} onchange="App.toggleSelect('${item.file_id}', this.checked)">
                    </td>
                    <td class="col-name" onclick="App.openDrawer('${item.file_id}')">
                        <button type="button" class="file-name-cell" title="${safeName}">${Utils.escapeHtml(item.file_name)}</button>
                    </td>
                    <td class="col-size">${Utils.formatFileSize(item.file_size)}</td>
                    <td class="col-time">${Utils.formatDateTime(item.create_time)}</td>
                    <td class="col-parser"><span class="${parserBadge.className}" title="${Utils.escapeHtml(parserBadge.fullLabel)}">${parserBadge.text}</span></td>
                    <td class="col-status">
                        <span class="status-badge ${statusClass}">${statusText}</span>
                    </td>
                    <td class="col-actions" onclick="event.stopPropagation()">
                        <div class="action-btns">
                            <button class="action-btn" onclick="App.openDrawer('${item.file_id}')" title="查看详情">
                                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                    <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path>
                                    <circle cx="12" cy="12" r="3"></circle>
                                </svg>
                            </button>
                            <button class="action-btn" onclick="App.toggleActionMenu(event, '${item.file_id}')" title="更多操作">
                                <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                                    <circle cx="12" cy="5" r="2"></circle>
                                    <circle cx="12" cy="12" r="2"></circle>
                                    <circle cx="12" cy="19" r="2"></circle>
                                </svg>
                            </button>
                        </div>
                    </td>
                </tr>
            `;
        });
        this.els.fileListBody.innerHTML = html;
        this.updateBatchDeleteBtn();
    },

    /**
     * 原地同步文件列表对应行的状态与解析方式，避免等待出队才刷新阶段。
     */
    syncFileListRow(fileId, progress, parser = null) {
        const item = this._fileItems && this._fileItems[fileId];
        if (!item) return false;
        const nextParser = parser || null;
        if (item.progress === progress && (!nextParser || item.parser === nextParser)) {
            return false;
        }
        item.progress = progress;
        if (nextParser) item.parser = nextParser;

        const body = this.els && this.els.fileListBody;
        if (!body || typeof body.querySelector !== 'function') return true;
        const safeId = typeof CSS !== 'undefined' && CSS.escape
            ? CSS.escape(fileId)
            : String(fileId).replace(/(["\\])/g, '\\$1');
        const row = body.querySelector(`tr[data-id="${safeId}"]`);
        if (!row) return true;

        const badge = row.querySelector('.col-status .status-badge');
        if (badge) {
            badge.className = `status-badge ${Utils.getStatusClass(progress)}`;
            badge.textContent = Utils.getStatusText(progress);
        }
        if (nextParser) {
            const parserBadgeEl = row.querySelector('.col-parser .parser-badge');
            if (parserBadgeEl) {
                const parserBadge = Utils.formatParserBadge(nextParser);
                parserBadgeEl.className = parserBadge.className;
                parserBadgeEl.textContent = parserBadge.text;
                parserBadgeEl.title = parserBadge.fullLabel;
            }
        }
        return true;
    },

    renderPagination(data) {
        const { page, total_pages } = data;
        if (total_pages <= 1) {
            this.els.pagination.innerHTML = '';
            return;
        }

        let html = '';
        html += `<button class="page-btn" ${page <= 1 ? 'disabled' : ''} onclick="App.goToPage(${page - 1})">&lt;</button>`;

        const start = Math.max(1, page - 2);
        const end = Math.min(total_pages, page + 2);

        if (start > 1) {
            html += `<button class="page-btn" onclick="App.goToPage(1)">1</button>`;
            if (start > 2) html += `<span style="padding: 0 4px">...</span>`;
        }

        for (let i = start; i <= end; i++) {
            html += `<button class="page-btn ${i === page ? 'active' : ''}" onclick="App.goToPage(${i})">${i}</button>`;
        }

        if (end < total_pages) {
            if (end < total_pages - 1) html += `<span style="padding: 0 4px">...</span>`;
            html += `<button class="page-btn" onclick="App.goToPage(${total_pages})">${total_pages}</button>`;
        }

        html += `<button class="page-btn" ${page >= total_pages ? 'disabled' : ''} onclick="App.goToPage(${page + 1})">&gt;</button>`;
        this.els.pagination.innerHTML = html;
    },

    clearFileFilter() {
        this.els.statusFilter.value = '';
        this.els.statusFilter.dispatchEvent(new Event('change', { bubbles: true }));
    },

    goToPage(page) {
        this.state.currentPage = page;
        this.state.selectedIds.clear();
        this.els.selectAll.checked = false;
        this.cancelScheduledLoadFileList();
        this.loadFileList();
    },

    // ─────────────────────────────────────────────────────────
    // 选择与删除
    // ─────────────────────────────────────────────────────────

    toggleSelect(fileId, checked) {
        if (checked) {
            this.state.selectedIds.add(fileId);
        } else {
            this.state.selectedIds.delete(fileId);
        }
        this.updateRowSelection(fileId, checked);
        this.updateBatchDeleteBtn();
        this.updateSelectAllState();
    },

    toggleSelectAll(checked) {
        const rows = this.els.fileListBody.querySelectorAll('tr[data-id]');
        rows.forEach(row => {
            const fileId = row.dataset.id;
            if (checked) {
                this.state.selectedIds.add(fileId);
            } else {
                this.state.selectedIds.delete(fileId);
            }
            row.classList.toggle('selected', checked);
            row.querySelector('input[type="checkbox"]').checked = checked;
        });
        this.updateBatchDeleteBtn();
        this.updateSelectAllState();
    },

    updateRowSelection(fileId, checked) {
        const row = this.els.fileListBody.querySelector(`tr[data-id="${fileId}"]`);
        if (row) row.classList.toggle('selected', checked);
    },

    updateSelectAllState() {
        const rows = this.els.fileListBody.querySelectorAll('tr[data-id]');
        this.els.selectAll.checked = rows.length > 0 && this.state.selectedIds.size === rows.length;
        this.els.selectAll.indeterminate = this.state.selectedIds.size > 0 && this.state.selectedIds.size < rows.length;
    },

    updateBatchDeleteBtn() {
        this.els.batchDeleteBtn.disabled = this.state.selectedIds.size === 0;
    },

    async deleteFile(fileId) {
        if (!confirm('确定要删除此文件吗？')) return;
        try {
            await API.deleteFile(fileId);
            Toast.success('文件已删除');
            this.state.selectedIds.delete(fileId);
            this.removeFromQueue(fileId);
            this.loadFileList();
        } catch (error) {
            Toast.error(`删除失败: ${error.message}`);
        }
    },

    async batchDelete() {
        if (this.state.selectedIds.size === 0) return;
        if (!confirm(`确定要删除选中的 ${this.state.selectedIds.size} 个文件吗？`)) return;
        try {
            const result = await API.batchDeleteFiles(Array.from(this.state.selectedIds));
            Toast.success(`成功删除 ${result.deleted_count} 个文件`);
            if (result.failed_ids.length > 0) {
                Toast.error(`${result.failed_ids.length} 个文件删除失败`);
            }
            this.state.selectedIds.clear();
            this.els.selectAll.checked = false;
            this.loadFileList();
        } catch (error) {
            Toast.error(`批量删除失败: ${error.message}`);
        }
    },

    // ─────────────────────────────────────────────────────────
    // 重试（异步接口 + 轮询）
    // ─────────────────────────────────────────────────────────

    async retryFile(fileId, progress, fileDetail = null) {
        const stage = Utils.getRetryStage(progress);
        if (!stage) {
            Toast.error(`当前状态不支持重试: ${progress || 'unknown'}`);
            return;
        }

        const row = this.els.fileListBody.querySelector(`tr[data-id="${fileId}"]`);
        const fileName = row ? row.querySelector('.file-name-cell').textContent : 'unknown';

        this.addToQueue(fileId, fileName, stage, Utils.getStageProgress(stage));

        try {
            await API.retryFileAsync(fileId, stage);
            Toast.info(`${fileName} 已开始重试`);
            this.loadFileList();
        } catch (error) {
            this.removeFromQueue(fileId);
            Toast.error(`重试失败: ${error.message}`);
        }
    },

    async retryCurrentFile() {
        if (!this.state.currentFileId) return;
        try {
            const detail = await API.getFileDetail(this.state.currentFileId);
            if (Utils.isFailed(detail.progress)) {
                this.closeDrawer();
                await this.retryFile(this.state.currentFileId, detail.progress, detail);
            }
        } catch (error) {
            Toast.error(`重试失败: ${error.message}`);
        }
    },

    // ─────────────────────────────────────────────────────────
    // 详情抽屉
    // ─────────────────────────────────────────────────────────

    async openDrawer(fileId) {
        this._drawerReturnFocus = document.activeElement;
        this.state.currentFileId = fileId;
        this.els.drawerOverlay.classList.add('active');
        this.els.detailDrawer.setAttribute('role', 'dialog');
        this.els.detailDrawer.setAttribute('aria-modal', 'true');
        this.els.detailDrawer.setAttribute('aria-labelledby', 'drawer-filename');
        this.els.drawerClose.focus({ preventScroll: true });
        await this.loadDrawerContent(fileId);
    },

    closeDrawer() {
        this.els.drawerOverlay.classList.remove('active');
        this.state.currentFileId = null;
        if (typeof PdfViewer !== 'undefined' && typeof PdfViewer._destroyDoc === 'function') {
            PdfViewer._destroyDoc();
        }
        if (this._drawerReturnFocus?.isConnected) this._drawerReturnFocus.focus({ preventScroll: true });
    },

    async loadDrawerContent(fileId) {
        try {
            const detail = await API.getFileDetail(fileId);
            if (this.state.currentFileId !== fileId) return;
            this.els.drawerFilename.textContent = detail.file_name;
            this.els.drawerFilesize.textContent = Utils.formatFileSize(detail.file_size);
            const parserBadgeEl = document.getElementById('drawer-parser-badge');
            if (parserBadgeEl) {
                const parserBadge = Utils.formatParserBadge(detail.parser);
                parserBadgeEl.className = `${parserBadge.className} drawer-parser-badge`;
                parserBadgeEl.textContent = parserBadge.fullLabel;
                parserBadgeEl.title = parserBadge.fullLabel;
            }
            // 入参标签页复用这份详情，避免切标签时重复请求
            this.state.currentFileDetail = detail;
            this.renderTimeline(detail);
            this.renderErrorSection(detail);
            this.switchTab('outline');
        } catch (error) {
            Toast.error('加载详情失败');
        }
    },

    renderTimeline(detail) {
        const stages = [
            { key: 'parsing', label: '解析', start: 'start_parsing_time', end: 'end_parsing_time' },
            { key: 'tableing', label: 'AI校验表格名', start: 'start_tableing_time', end: 'end_tableing_time' },
            { key: 'chunking', label: '分块', start: 'start_chunking_time', end: 'end_chunking_time' },
            { key: 'embedding', label: '向量化', start: 'start_embedding_time', end: 'end_embedding_time' },
            { key: 'extracting', label: '提取', start: 'start_extracting_time', end: 'end_extracting_time' },
            { key: 'analyzing', label: '分析', start: 'start_analyzing_time', end: 'end_analyzing_time' },
        ];

        let currentStage = (detail.progress || '').replace('_failed', '');
        if (currentStage === 'table_name_validating') {
            currentStage = 'tableing';
        }
        const isFailed = Utils.isFailed(detail.progress);
        const currentStageIndex = stages.findIndex(s => s.key === currentStage);
        let prevEndTime = detail.start_parsing_time;
        let html = '';

        stages.forEach((stage, index) => {
            let status = 'pending';
            let duration = null;
            // 存量老数据无 start_extracting/analyzing_time，回退用上一阶段结束时间近似
            const startTime = detail[stage.start] || prevEndTime;
            const endTime = stage.end ? detail[stage.end] : null;

            // 失败状态优先于结束时间：解析结果可能已写入 end_*_time，随后
            // 在同一阶段的落库/提交过程中断开数据库连接并被标记为 *_failed。
            if (isFailed && currentStage === stage.key) {
                status = 'failed';
                if (endTime) {
                    duration = Utils.calcDuration(startTime, endTime);
                    prevEndTime = endTime;
                }
            } else if (endTime) {
                status = 'completed';
                duration = Utils.calcDuration(startTime, endTime);
                prevEndTime = endTime;
            } else if (!isFailed && currentStage === stage.key) {
                status = 'processing';
            } else if (currentStageIndex !== -1 && index < currentStageIndex) {
                status = 'completed';
            }

            html += `
                <div class="timeline-item ${status}">
                    <div class="timeline-dot ${status}"></div>
                    <span class="timeline-label">${stage.label}</span>
                    <span class="timeline-duration">${Utils.formatDuration(duration)}</span>
                </div>
            `;
        });

        this.els.timeline.innerHTML = html;
    },

    renderErrorSection(detail) {
        if (Utils.isFailed(detail.progress) && detail.error) {
            this.els.errorSection.style.display = 'block';
            this.els.errorMessage.textContent = detail.error;
        } else {
            this.els.errorSection.style.display = 'none';
        }
    },

    // 行操作 ⋯ 菜单：根据文件状态构造菜单项（重试 / 重解析切换 / 重新提取 / 重新分析 / 删除）
    buildActionMenu(item) {
        const id = item.file_id;
        const isFailed = Utils.isFailed(item.progress);
        const isComplete = item.progress === 'complete';
        let html = '';
        if (isFailed) {
            html += `<button onclick="App.closeActionMenu(); App.retryFile('${id}', '${item.progress}')">重试</button>`;
        }
        if (isComplete || isFailed) {
            html += `<button onclick="App.closeActionMenu(); App.rerunParsing('${id}', 'mineru')">使用精准解析 (MinerU) 重跑</button>`;
            html += `<button onclick="App.closeActionMenu(); App.rerunParsing('${id}', 'pymupdf')">使用快速解析 (PyMuPDF) 重跑</button>`;
        }
        if (isComplete) {
            html += `<button onclick="App.closeActionMenu(); App.rerunStage('extracting', '${id}')">重新提取</button>`;
            html += `<button onclick="App.closeActionMenu(); App.rerunStage('analyzing', '${id}')">重新分析</button>`;
        }
        html += `<button class="danger" onclick="App.closeActionMenu(); App.deleteFile('${id}')">删除</button>`;
        return html;
    },

    toggleActionMenu(event, fileId) {
        event.stopPropagation();
        const menu = document.getElementById('file-action-menu');
        if (!menu) return;
        // 再次点击同一按钮 → 关闭
        if (menu.classList.contains('open') && menu.dataset.fileId === fileId) {
            this.closeActionMenu();
            return;
        }
        const item = this._fileItems && this._fileItems[fileId];
        if (!item) return;
        menu.innerHTML = this.buildActionMenu(item);
        menu.dataset.fileId = fileId;
        menu.classList.add('open');
        // 显示后测量尺寸再定位：右对齐 ⋯ 按钮，底部空间不足则向上弹
        const rect = event.currentTarget.getBoundingClientRect();
        const menuRect = menu.getBoundingClientRect();
        let top = rect.bottom + 4;
        if (top + menuRect.height > window.innerHeight - 8) {
            top = Math.max(8, rect.top - menuRect.height - 4);
        }
        let left = rect.right - menuRect.width;
        if (left < 8) left = 8;
        menu.style.top = top + 'px';
        menu.style.left = left + 'px';
    },

    closeActionMenu() {
        const menu = document.getElementById('file-action-menu');
        if (menu) {
            menu.classList.remove('open');
            delete menu.dataset.fileId;
        }
    },

    async rerunParsing(fileId, parser = null) {
        fileId = fileId || this.state.currentFileId;
        if (!fileId) return;

        const targetLabel = parser === 'pymupdf' ? '快速解析（PyMuPDF）' : '精准解析（MinerU）';
        if (!confirm(`确定使用「${targetLabel}」从头重新解析吗？\n\n这会清空现有解析文本、表格、分块、向量化、提取及分析结果。`)) {
            return;
        }

        const item = this._fileItems && this._fileItems[fileId];
        const fileName = (item && item.file_name) || this.els.drawerFilename.textContent || 'unknown';
        this.closeDrawer();
        this.addToQueue(fileId, fileName, 'parsing', Utils.getStageProgress('parsing'), { parser });

        try {
            await API.retryFileAsync(fileId, 'parsing', parser);
            Toast.info(`${fileName} 已开始使用${targetLabel}重跑`);
            this.loadFileList();
        } catch (error) {
            this.removeFromQueue(fileId);
            Toast.error(`重新解析失败: ${error.message}`);
        }
    },

    async rerunStage(stage, fileId) {
        fileId = fileId || this.state.currentFileId;
        if (!fileId) return;

        const isExtract = stage === 'extracting';
        const label = isExtract ? '重新提取' : '重新分析';
        const confirmMsg = isExtract
            ? '重新提取会清空现有「提取结果」和「分析结果」，并重新执行提取 → 分析，确定继续？'
            : '重新分析会清空现有「分析结果」并重新执行分析，确定继续？';
        if (!confirm(confirmMsg)) return;

        const item = this._fileItems && this._fileItems[fileId];
        const fileName = (item && item.file_name) || this.els.drawerFilename.textContent || 'unknown';
        this.closeDrawer();
        this.addToQueue(fileId, fileName, stage, Utils.getStageProgress(stage));

        try {
            await API.retryFileAsync(fileId, stage);
            Toast.info(`${fileName} 已开始${label}`);
            this.loadFileList();
        } catch (error) {
            this.removeFromQueue(fileId);
            Toast.error(`${label}失败: ${error.message}`);
        }
    },

    async switchTab(tab) {
        document.querySelectorAll('.tab-btn').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.tab === tab);
        });

        if (!this.state.currentFileId) return;

        const fileId = this.state.currentFileId;
        this.els.tabContent.innerHTML = '<div class="tab-content-empty"><span class="spinner"></span></div>';

        try {
            let data;
            let html = '';

            switch (tab) {
                case 'params': {
                    // 该文件提交时的入参快照（files.input_params）。取自 detail 接口，
                    // 是**落库的那一份**而非该类型当前的参数定义——参数定义之后改了、
                    // 或参数被删了，这里显示的仍是这次跑用的值。
                    const detail = (this.state.currentFileDetail
                        && this.state.currentFileDetail.file_id === fileId)
                        ? this.state.currentFileDetail
                        : await API.getFileDetail(fileId);
                    const params = (detail && detail.input_params) || {};
                    const keys = Object.keys(params);
                    if (keys.length === 0) {
                        html = '<div class="tab-content-empty">本次上传未传入参数</div>';
                    } else {
                        const rows = keys.map(k => `
                            <tr>
                                <td><code>${this.escapeHtml(k)}</code></td>
                                <td>${params[k] ? this.escapeHtml(params[k]) : '<span class="type-param-muted">（空）</span>'}</td>
                            </tr>
                        `).join('');
                        html = `
                            <div class="data-card">
                                <div class="data-card-title">提交时传入的参数（共 ${keys.length} 项）</div>
                                <table class="rule-table" style="margin-top:8px;">
                                    <thead><tr><th style="width:36%;">参数标识</th><th>值</th></tr></thead>
                                    <tbody>${rows}</tbody>
                                </table>
                                <div class="form-hint" style="margin-top:8px;">
                                    这是落库的快照，重试该文件会沿用这份值；之后改了参数默认值也不影响它。
                                </div>
                            </div>
                        `;
                    }
                    break;
                }

                case 'outline':
                    data = await API.getFileOutline(fileId);
                    if (data.length === 0) {
                        html = '<div class="tab-content-empty">暂无章节(文档无标题)</div>';
                    } else {
                        // 用后端子树边界计算真实祖先数量，保持深层和无编号子节的缩进。
                        const ancestorEnds = [];
                        let sidebar = '';
                        data.forEach((item, idx) => {
                            const label = item.number ? `${item.number} ${item.title}` : item.title;
                            while (ancestorEnds.length && item.start_pos >= ancestorEnds[ancestorEnds.length - 1]) {
                                ancestorEnds.pop();
                            }
                            const depth = ancestorEnds.length;
                            ancestorEnds.push(item.tree_end_pos);
                            const numHtml = item.number
                                ? `<span class="outline-num">${this.escapeHtml(item.number)}</span> `
                                : '';
                            const pageBadge = this.formatOutlinePageBadge(item.start_page, item.end_page);
                            const pageHtml = pageBadge
                                ? `<span class="table-split-page outline-page">${pageBadge}</span>`
                                : '';
                            const tooltip = pageBadge ? `${label} (${pageBadge})` : label;
                            sidebar += `<div class="table-split-name outline-item${idx === 0 ? ' active' : ''}" data-oidx="${idx}" style="padding-left:${8 + depth * 16}px" title="${this.escapeHtml(tooltip)}"><span class="outline-title">${numHtml}${this.escapeHtml(item.title)}</span>${pageHtml}</div>`;
                        });
                        html = `
                            <div class="table-split">
                                <div class="table-split-sidebar">${sidebar}</div>
                                <div class="split-resizer" title="拖动调整宽度"></div>
                                <div class="table-split-content">
                                    ${this.renderOutlineCard(data[0])}
                                </div>
                            </div>
                        `;
                        this._outlineData = data;
                    }
                    break;

                case 'tables':
                    data = await API.getFileTables(fileId);
                    if (data.length === 0) {
                        html = '<div class="tab-content-empty">暂无表格数据</div>';
                    } else {
                        let sidebar = '';
                        data.forEach((item, idx) => {
                            const name = item.table_name || `表格 ${item.table_index}`;
                            const page = item.page_num ? `<span class="table-split-page">P${item.page_num}</span>` : '';
                            sidebar += `<div class="table-split-name${idx === 0 ? ' active' : ''}" data-tidx="${idx}" title="${this.escapeHtml(name)}">${this.escapeHtml(name)}${page}</div>`;
                        });
                        const first = data[0];
                        const firstPage = first.page_num ? `<span class="data-card-page">第 ${first.page_num} 页</span>` : '';
                        html = `
                            <div class="table-split">
                                <div class="table-split-sidebar">${sidebar}</div>
                                <div class="split-resizer" title="拖动调整宽度"></div>
                                <div class="table-split-content">
                                    <div class="data-card">
                                        <div class="data-card-title">${this.escapeHtml(first.table_name || `表格 ${first.table_index}`)}${firstPage}</div>
                                        <div class="data-card-content table-rendered">${Utils.sanitizeTableHtml(first.table_content)}</div>
                                    </div>
                                </div>
                            </div>
                        `;
                        // Store table data for click switching
                        this._tablesData = data;
                    }
                    break;

                case 'extraction':
                    data = await API.getExtractionResults(fileId);
                    if (data.length === 0) {
                        html = '<div class="tab-content-empty">暂无提取结果</div>';
                    } else {
                        let cards = '';
                        data.forEach((item, idx) => {
                            const title = item.field_name || item.field_id;
                            const subtitle = item.field_name ? item.field_id : '';
                            const versionBadge = `<span class="config-version-summary">V${Number(item.version) || 1}</span>`;
                            const hasHits = Object.keys(this.collectLocateHits(item)).length > 0;
                            const locateBtn = `<button class="pdf-locate-btn" data-fidx="${idx}"${hasHits ? '' : ' disabled title="该字段无定位信息"'}>📍 定位</button>`;
                            cards += `
                                <div class="data-card">
                                    <div class="data-card-title">${this.escapeHtml(title)}${subtitle ? `<span class="data-card-subtitle">${this.escapeHtml(subtitle)}</span>` : ''}${versionBadge}${locateBtn}</div>
                                    <div class="data-card-field">
                                        <span class="data-card-field-label">值:</span>
                                        <span class="data-card-field-value">${this.escapeHtml(item.extracted_value) || '-'}</span>
                                    </div>
                                    ${Utils.tokenUsageHtml(item.token_usage)}
                                    ${item.reason ? `
                                        <div class="data-card-field">
                                            <span class="data-card-field-label">原因:</span>
                                            <span class="data-card-field-value">${this.escapeHtml(item.reason)}</span>
                                        </div>
                                    ` : ''}
                                    ${this.renderModelPages(item)}
                                    ${this.renderSourceRefs(item.source_refs)}
                                </div>
                            `;
                        });
                        html = `
                            <div class="pdf-split">
                                <div class="pdf-split-left">${cards}</div>
                                <div class="split-resizer" title="拖动调整宽度"></div>
                                <div class="pdf-split-right" id="pdf-panel"></div>
                            </div>
                        `;
                        this._extractionData = data;
                    }
                    break;

                case 'analysis':
                    data = await API.getAnalysisResults(fileId);
                    if (data.length === 0) {
                        html = '<div class="tab-content-empty">暂无分析结果</div>';
                    } else {
                        data.forEach(item => {
                            const title = item.rule_name || item.rule_id;
                            const subtitle = item.rule_name ? item.rule_id : '';
                            const versionBadge = `<span class="config-version-summary">V${Number(item.version) || 1}</span>`;
                            html += `
                                <div class="data-card">
                                    <div class="data-card-title">${this.escapeHtml(title)}${subtitle ? `<span class="data-card-subtitle">${this.escapeHtml(subtitle)}</span>` : ''}${versionBadge}</div>
                                    <div class="data-card-field">
                                        <span class="data-card-field-label">结果:</span>
                                        <span class="data-card-field-value">${this.escapeHtml(item.result_value) || '-'}</span>
                                    </div>
                                    ${Utils.tokenUsageHtml(item.token_usage)}
                                    ${item.input_values ? `
                                        <div class="data-card-field">
                                            <span class="data-card-field-label">输入:</span>
                                            <span class="data-card-field-value">${this.escapeHtml(JSON.stringify(item.input_values))}</span>
                                        </div>
                                    ` : ''}
                                    ${item.reason ? `
                                        <div class="data-card-field">
                                            <span class="data-card-field-label">原因:</span>
                                            <span class="data-card-field-value">${this.escapeHtml(item.reason)}</span>
                                        </div>
                                    ` : ''}
                                    ${this.renderWebSearchRefs(item.source_refs)}
                                </div>
                            `;
                        });
                    }
                    break;
            }

            this.els.tabContent.innerHTML = html;

            // 绑定分栏拖拽条（大纲 / 表格 / 提取 PDF 均为左右分栏）
            this.initSplitResizers();

            // Bind table sidebar click events
            if (tab === 'tables' && this._tablesData && this._tablesData.length > 0) {
                this.els.tabContent.querySelectorAll('.table-split-name').forEach(el => {
                    el.addEventListener('click', () => {
                        const idx = parseInt(el.dataset.tidx);
                        const item = this._tablesData[idx];
                        if (!item) return;
                        this.els.tabContent.querySelectorAll('.table-split-name').forEach(n => n.classList.remove('active'));
                        el.classList.add('active');
                        const contentArea = this.els.tabContent.querySelector('.table-split-content');
                        const pageTag = item.page_num ? `<span class="data-card-page">第 ${item.page_num} 页</span>` : '';
                        contentArea.innerHTML = `
                            <div class="data-card">
                                <div class="data-card-title">${this.escapeHtml(item.table_name || `表格 ${item.table_index}`)}${pageTag}</div>
                                <div class="data-card-content table-rendered">${Utils.sanitizeTableHtml(item.table_content)}</div>
                            </div>
                        `;
                    });
                });
            }

            // Bind extraction locate buttons
            if (tab === 'extraction' && this._extractionData && this._extractionData.length > 0) {
                const panel = this.els.tabContent.querySelector('#pdf-panel');
                if (panel) PdfViewer.init(panel);
                this.els.tabContent.querySelectorAll('.pdf-locate-btn:not([disabled])').forEach(btn => {
                    btn.addEventListener('click', () => {
                        const item = this._extractionData[parseInt(btn.dataset.fidx)];
                        if (!item || !panel) return;
                        const hits = this.collectLocateHits(item);
                        const preferPage = this.preferredLocatePage(item);
                        PdfViewer.openAndLocate(`/file/${fileId}/pdf`, hits, preferPage);
                    });
                });
            }

            if (tab === 'outline' && this._outlineData && this._outlineData.length > 0) {
                this.els.tabContent.querySelectorAll('.table-split-name').forEach(el => {
                    el.addEventListener('click', () => {
                        const idx = parseInt(el.dataset.oidx);
                        const item = this._outlineData[idx];
                        if (!item) return;
                        this.els.tabContent.querySelectorAll('.table-split-name').forEach(n => n.classList.remove('active'));
                        el.classList.add('active');
                        const contentArea = this.els.tabContent.querySelector('.table-split-content');
                        contentArea.innerHTML = this.renderOutlineCard(item);
                    });
                });
            }
        } catch (error) {
            this.els.tabContent.innerHTML = '<div class="tab-content-empty">加载失败</div>';
        }
    },

    escapeHtml(text) {
        return Utils.escapeHtml(text);
    },

    formatOutlinePageBadge(startPage, endPage) {
        const s = Number(startPage);
        const e = Number(endPage);
        if (!Number.isInteger(s) || s <= 0) return '';
        if (!Number.isInteger(e) || e <= s) return `P${s}`;
        return `P${s}-P${e}`;
    },

    formatOutlineCardPageTag(item) {
        const treeBadge = this.formatOutlinePageBadge(item.start_page, item.end_page);
        if (!treeBadge) return '';
        const s = Number(item.start_page);
        const e = Number(item.end_page);
        const cs = Number(item.content_start_page);
        const ce = Number(item.content_end_page);
        const normEnd = (Number.isInteger(e) && e > s) ? e : s;
        const hasOwn = Number.isInteger(cs) && cs > 0;
        const ownEnd = (Number.isInteger(ce) && ce > cs) ? ce : cs;
        if (!hasOwn || (cs === s && ownEnd === normEnd)) {
            const label = normEnd > s ? `第 ${s}-${normEnd} 页` : `第 ${s} 页`;
            return `<span class="data-card-page">${label}</span>`;
        }
        const ownLabel = ownEnd > cs ? `第 ${cs}-${ownEnd} 页` : `第 ${cs} 页`;
        return `<span class="data-card-page" title="右侧展示当前章节自身正文，左侧大纲页码涵盖其全部子章节">本节 ${ownLabel} · 整章 ${treeBadge}</span>`;
    },

    renderOutlineCard(item) {
        const label = item.number ? `${item.number} ${item.title}` : item.title;
        const pageTag = this.formatOutlineCardPageTag(item);
        return `
            <div class="data-card">
                <div class="data-card-title">${this.escapeHtml(label)}${pageTag}</div>
                <div class="data-card-content">${this.escapeHtml(item.content)}</div>
            </div>
        `;
    },

    // 分栏左侧栏拖拽调宽：拖动 .split-resizer 改变其前一个兄弟（侧栏/左栏）的宽度
    initSplitResizers() {
        this.els.tabContent.querySelectorAll('.split-resizer').forEach(resizer => {
            const sidebar = resizer.previousElementSibling;
            if (!sidebar) return;
            const isPdf = sidebar.classList.contains('pdf-split-left');
            resizer.addEventListener('mousedown', (e) => {
                e.preventDefault();
                const startX = e.clientX;
                const startW = sidebar.getBoundingClientRect().width;
                const parentW = resizer.parentElement.getBoundingClientRect().width;
                const maxW = Math.max(200, parentW - 260);  // 给右侧内容留出最小空间
                const onMove = (ev) => {
                    let w = startW + (ev.clientX - startX);
                    w = Math.max(140, Math.min(w, maxW));
                    sidebar.style.width = w + 'px';
                    sidebar.style.minWidth = w + 'px';
                    if (isPdf) sidebar.style.flex = 'none';  // pdf-split-left 原本 width:42%，改为固定宽
                };
                const onUp = () => {
                    document.removeEventListener('mousemove', onMove);
                    document.removeEventListener('mouseup', onUp);
                    document.body.style.userSelect = '';
                    document.body.style.cursor = '';
                    // PDF 预览按容器宽渲染，拖动后重绘当前页以适配新宽度
                    if (isPdf && PdfViewer.pdfDoc) PdfViewer.gotoPage(PdfViewer.currentPage);
                };
                document.addEventListener('mousemove', onMove);
                document.addEventListener('mouseup', onUp);
                document.body.style.userSelect = 'none';
                document.body.style.cursor = 'col-resize';
            });
        });
    },

    // 把页码数组渲染成一排药丸标签的一行（空数组返回空串）。chipClass 区分两类页码配色。
    _renderPageRow(label, pages, chipClass) {
        const items = (pages || [])
            .map(p => parseInt(p))
            .filter(n => Number.isInteger(n) && n >= 1)
            .map(n => `<li class="model-page-item ${chipClass}">第 ${n} 页</li>`)
            .join('');
        if (!items) return '';
        return `
            <div class="data-card-field">
                <span class="data-card-field-label">${label}:</span>
                <ul class="model-pages">${items}</ul>
            </div>
        `;
    },

    // 渲染页码区块：模型自报页码（顶层 pages）+ 实际参考页码（顶层 source_pages）。
    // 两者都空则返回空串。source_pages 由后端 derive_source_pages 算好（模型自报
    // 优先、程序命中页兜底、区间已展开为 int），故第二行几乎总能渲染出来。
    renderModelPages(item) {
        if (!item || typeof item !== 'object') return '';
        const modelPages = Array.isArray(item.pages) ? item.pages : [];
        const sourcePages = Array.isArray(item.source_pages) ? item.source_pages : [];
        return this._renderPageRow('模型自报页码', modelPages, 'model-page-reported')
             + this._renderPageRow('实际参考页码', sourcePages, 'model-page-actual');
    },

    // 渲染 source_refs 的「检索原文」折叠区块（老数据无 text/_texts 时返回空串）
    renderSourceRefs(sourceRefs) {
        if (!sourceRefs || typeof sourceRefs !== 'object') return '';
        const segs = [];
        for (const [label, refs] of Object.entries(sourceRefs)) {
            if (label === '_texts' || label === '_vl' || label === '_model_pages' || !Array.isArray(refs)) continue;
            refs.forEach(ref => {
                if (!ref || !ref.text) return;
                segs.push({ label, type: ref.type || '', page: ref.page_num || '', text: ref.text });
            });
        }
        if (segs.length === 0) return '';
        let inner = '';
        segs.forEach(seg => {
            const labelText = seg.label && seg.label !== '_tables' ? seg.label : '';
            const meta = [labelText, seg.type, seg.page ? `第 ${seg.page} 页` : '']
                .filter(Boolean).map(m => this.escapeHtml(m)).join(' · ');
            inner += `
                <div class="source-ref-seg">
                    <div class="source-ref-meta">${meta}</div>
                    <div class="source-ref-text">${this.escapeHtml(seg.text)}</div>
                </div>
            `;
        });
        return `
            <details class="source-refs">
                <summary>检索原文（${segs.length} 段）</summary>
                ${inner}
            </details>
        `;
    },

    // 取「最佳定位页」：直接用后端算好的 source_pages 首项——「模型自报页优先、
    // 命中页兜底」的判断已在后端 derive_source_pages 完成，前端不再重复一套。
    // 返回 null 表示无可用页码，调用方回退到最小命中页。
    preferredLocatePage(item) {
        if (!item || typeof item !== 'object') return null;
        const pages = Array.isArray(item.source_pages) ? item.source_pages : [];
        for (const p of pages) {
            const n = parseInt(p);
            if (n >= 1) return n;
        }
        return null;
    },

    // 从 source_refs 收集定位命中：{页码int: [{bbox, page_size}...]}
    // 有 bboxes 的 ref 进框列表；仅有 page_num 的老数据 ref 只登记页码（空数组=跳页无框）；
    // vl 类读 _vl.key_pages 登记跳页（vl_progressive 无 key_pages 仍不可定位）；
    // 顶层 source_pages 也登记为「跳页但无框」，保证后端算出的页一定可跳
    collectLocateHits(item) {
        const hits = {};
        if (!item || typeof item !== 'object') return hits;
        (Array.isArray(item.source_pages) ? item.source_pages : []).forEach(p => {
            const n = parseInt(p);
            if (n >= 1) hits[n] = hits[n] || [];
        });
        const sourceRefs = item.source_refs;
        if (!sourceRefs || typeof sourceRefs !== 'object') return hits;
        for (const [label, refs] of Object.entries(sourceRefs)) {
            if (label === '_vl') {
                const keyPages = refs && Array.isArray(refs.key_pages) ? refs.key_pages : [];
                keyPages.forEach(p => {
                    const n = parseInt(p);
                    if (n >= 1) hits[n] = hits[n] || [];
                });
                continue;
            }
            // _empty_refs 是字符串数组、_resolved_refs 是对象，都不是 ref 列表
            if (label === '_texts' || label === '_empty_refs' || label === '_resolved_refs'
                || !Array.isArray(refs)) continue;
            refs.forEach(ref => {
                if (!ref) return;
                if (Array.isArray(ref.bboxes) && ref.bboxes.length > 0) {
                    ref.bboxes.forEach(b => {
                        if (!b || !Array.isArray(b.bbox)) return;
                        (hits[b.page_num] = hits[b.page_num] || []).push({ bbox: b.bbox, page_size: b.page_size });
                    });
                } else if (ref.page_num) {
                    const m = String(ref.page_num).match(/^(\d+)/);
                    if (m) {
                        const p = parseInt(m[1]);
                        hits[p] = hits[p] || [];
                    }
                }
            });
        }
        return hits;
    },

    // 渲染分析结果 source_refs._web_search 的「网络搜索」折叠区块（无搜索数据返回空串）
    renderWebSearchRefs(sourceRefs) {
        if (!sourceRefs || typeof sourceRefs !== 'object') return '';
        const ws = sourceRefs._web_search;
        if (!ws || !ws.query) return '';
        const results = ws.results || [];
        let inner = `
            <div class="source-ref-seg">
                <div class="source-ref-meta">搜索词${ws.error ? ' · 搜索失败' : ''}</div>
                <div class="source-ref-text">${this.escapeHtml(ws.query)}</div>
            </div>
        `;
        results.forEach((r, i) => {
            const date = (r.datePublished || '').slice(0, 10);
            const meta = [`[${i + 1}] ${r.name || ''}`, r.siteName || '', date]
                .filter(Boolean).map(m => this.escapeHtml(m)).join(' · ');
            inner += `
                <div class="source-ref-seg">
                    <div class="source-ref-meta">${meta}</div>
                    <div class="source-ref-text">${this.escapeHtml(r.summary || '')}</div>
                </div>
            `;
        });
        return `
            <details class="source-refs">
                <summary>网络搜索（${results.length} 条）</summary>
                ${inner}
            </details>
        `;
    },

    // ─────────────────────────────────────────────────────────
    // 页面切换
    // ─────────────────────────────────────────────────────────

    switchPage(page, options = {}) {
        const target = document.getElementById('page-' + page);
        if (!target || !target.classList.contains('page-container')) return;
        const previous = document.querySelector('.page-container.active')?.id.replace('page-', '');
        if (this.state.currentView === page && options.history !== 'none') return;
        if (previous === 'settings' && page !== previous) SettingsManager.deactivate();
        this._pageScroll = this._pageScroll || {};
        if (previous) this._pageScroll[previous] = window.scrollY;
        this.state.currentView = page;
        if (window.history && window.history.replaceState) {
            const url = new URL(window.location.href);
            if (page === 'file-processing') url.searchParams.delete('page');
            else url.searchParams.set('page', page);
            if (options.history !== 'none' && url.href !== window.location.href) {
                window.history[options.history === 'replace' ? 'replaceState' : 'pushState'](null, '', url.pathname + url.search + url.hash);
            }
        }

        // 切换导航按钮
        let targetBtn = null;
        document.querySelectorAll('.nav-btn').forEach(btn => {
            const match = btn.dataset.page === page;
            btn.classList.toggle('active', match);
            if (match) btn.setAttribute('aria-current', 'page');
            else btn.removeAttribute('aria-current');
            if (match) targetBtn = btn;
        });

        // 导航滑动底板与当前模块同步，非导航页面不保留误导性的选中态。
        const indicator = document.querySelector('.nav-indicator');
        if (targetBtn) {
            if (indicator) indicator.style.opacity = '';
            this.updateNavIndicator(targetBtn);
        } else if (indicator) {
            indicator.style.opacity = '0';
        }

        // 切换页面容器
        document.querySelectorAll('.page-container').forEach(el => {
            el.classList.remove('active');
        });
        if (target) target.classList.add('active');
        if (page === 'file-processing' && page !== previous) {
            if (!this._isAuthLocked() && !this._isPageHidden()) {
                this.loadFileList();
                if (this.state.pollingInFlight) this.state.pollingRequested = true;
                else this.runQueuePoll();
            }
        } else if (page !== 'file-processing' && !this._shouldPollQueue()) {
            this.stopPolling();
        }
        if (page === 'settings' && page !== previous) SettingsManager.activate();

        // 首次进入规则配置时加载数据
        if (page === 'rule-config' && !RuleConfig.state.loaded.fields) {
            RuleConfig.loadFields();
        }

        // 配置变更探测只在配置页可见时轮询，切走即停
        if (typeof RuleConfig !== 'undefined') {
            if (page === 'rule-config') {
                RuleConfig.activate();
            } else {
                RuleConfig.deactivate();
            }
        }

        if (typeof LogViewer !== 'undefined') {
            if (page === 'runtime-logs') {
                LogViewer.activate();
            } else {
                LogViewer.deactivate();
            }
        }

        if (typeof InvocationLogs !== 'undefined') {
            if (page === 'invocations') InvocationLogs.activate();
            else InvocationLogs.deactivate();
        }

        if (typeof RuntimeMonitor !== 'undefined') {
            if (page === 'runtime-monitor') {
                RuntimeMonitor.activate();
            } else {
                RuntimeMonitor.deactivate();
            }
        }

        if (page === 'api-docs' && typeof ApiDocs !== 'undefined') {
            ApiDocs.activate();
        }

        // 统计页的图表必须在容器可见（尺寸非 0）后才能初始化，
        // 因此 activate 放在 page-container 加上 active 之后。
        if (typeof Statistics !== 'undefined') {
            if (page === 'statistics') {
                Statistics.activate();
            } else {
                Statistics.deactivate();
            }
        }
        window.scrollTo({ top: this._pageScroll[page] || 0, behavior: 'instant' });
        document.dispatchEvent(new CustomEvent('workbench:page', { detail: { page, previous, animate: previous !== page } }));
    },

    updateNavIndicator(btn) {
        const indicator = document.querySelector('.nav-indicator');
        const nav = document.querySelector('.header-nav');
        if (!indicator || !nav || !btn) return;
        const navRect = nav.getBoundingClientRect();
        const btnRect = btn.getBoundingClientRect();
        const left = btnRect.left - navRect.left;
        const top = btnRect.top - navRect.top + nav.scrollTop;
        indicator.style.width = btnRect.width + 'px';
        indicator.style.height = btnRect.height + 'px';
        indicator.style.transform = `translate(${left}px, ${top}px)`;
    },

    // ─────────────────────────────────────────────────────────
    // 轮询（统一驱动队列状态更新）
    // ─────────────────────────────────────────────────────────

    _isAuthLocked() {
        return typeof Auth !== 'undefined' && Boolean(Auth.locked);
    },

    _isPageHidden() {
        return typeof document !== 'undefined' && Boolean(document.hidden);
    },

    _isFileProcessingView() {
        return !this.state.currentView || this.state.currentView === 'file-processing';
    },

    _shouldPollQueue() {
        if (this._isAuthLocked() || this._isPageHidden()) return false;
        if (!this._isFileProcessingView() && (!this.state.queue || this.state.queue.size === 0)) {
            return false;
        }
        return true;
    },

    _ensureQueuePollingActive() {
        if (!this.state.pollingEventsBound) return;
        if (!this._shouldPollQueue()) return;
        if (!this.state.pollingInterval && !this.state.pollingInFlight) {
            this.scheduleQueuePoll();
        }
    },

    startPolling() {
        if (!this.state.pollingEventsBound) {
            if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
                window.addEventListener('focus', () => {
                    if (!this._shouldPollQueue()) return;
                    if (this.state.pollingInterval) {
                        clearTimeout(this.state.pollingInterval);
                        this.state.pollingInterval = null;
                    }
                    if (this.state.pollingInFlight) {
                        this.state.pollingRequested = true;
                        return;
                    }
                    this.runQueuePoll();
                });
                window.addEventListener('blur', () => {
                    if (!this.state.pollingInFlight && this._shouldPollQueue()) this.scheduleQueuePoll();
                });
                window.addEventListener('auth:locked', () => {
                    this.stopPolling();
                    this.cancelScheduledLoadFileList();
                    this.closeAllQueueModal();
                });
                window.addEventListener('auth:unlocked', () => {
                    if (!this._shouldPollQueue()) return;
                    if (this.state.pollingInFlight) {
                        this.state.pollingRequested = true;
                        return;
                    }
                    this.runQueuePoll();
                });
            }
            if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
                document.addEventListener('visibilitychange', () => {
                    if (this._isPageHidden()) {
                        this.stopPolling();
                    } else if (this._shouldPollQueue()) {
                        if (this.state.pollingInFlight) {
                            this.state.pollingRequested = true;
                            return;
                        }
                        this.runQueuePoll();
                    }
                });
            }
            this.state.pollingEventsBound = true;
        }
        if (this._shouldPollQueue()) {
            this.scheduleQueuePoll();
        } else {
            this.stopPolling();
        }
    },

    stopPolling() {
        this.state.pollingRequested = false;
        if (this.state.pollingInterval) {
            clearTimeout(this.state.pollingInterval);
            this.state.pollingInterval = null;
        }
        if (this._queuePollAbortController) {
            try { this._queuePollAbortController.abort(); } catch (_) {}
            this._queuePollAbortController = null;
        }
    },

    getQueuePollingDelay() {
        return typeof document.hasFocus === 'function' && document.hasFocus() ? 2000 : 5000;
    },

    scheduleQueuePoll(delay = this.getQueuePollingDelay()) {
        if (this.state.pollingInterval) {
            clearTimeout(this.state.pollingInterval);
            this.state.pollingInterval = null;
        }
        if (!this._shouldPollQueue()) return;
        this.state.pollingInterval = setTimeout(() => {
            this.state.pollingInterval = null;
            this.runQueuePoll();
        }, delay);
    },

    async runQueuePoll() {
        if (!this._shouldPollQueue()) {
            this.stopPolling();
            return;
        }
        if (this.state.pollingInFlight) return;
        if (this.state.pollingInterval) {
            clearTimeout(this.state.pollingInterval);
            this.state.pollingInterval = null;
        }
        this.state.pollingInFlight = true;
        try {
            await this.pollQueueStatus();
        } finally {
            this.state.pollingInFlight = false;
            if (this.state.pollingRequested && this._shouldPollQueue()) {
                this.state.pollingRequested = false;
                await this.runQueuePoll();
            } else if (this._shouldPollQueue()) {
                this.scheduleQueuePoll();
            } else {
                this.state.pollingRequested = false;
            }
        }
    },

    async pollQueueStatus() {
        if (this._isAuthLocked()) return;
        const currentTypeId = API.getCurrentTypeId();
        const generation = ++this.state.queueRequestGeneration;
        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        this._queuePollAbortController = controller;
        const requestOptions = controller ? { signal: controller.signal } : undefined;
        // 跟踪队列里的真实文件（跳过等待上传/上传中的临时项）
        const tracked = Array.from(this.state.queue.entries()).filter(
            ([id, item]) => !this._isUploadStage(item.stage)
        );

        // 当前类型始终参与对账，用来发现其他浏览器新建的任务。
        const groups = new Map([[currentTypeId, []]]);
        tracked.forEach(entry => {
            const typeId = entry[1].typeId || API.getCurrentTypeId();
            if (!groups.has(typeId)) groups.set(typeId, []);
            groups.get(typeId).push(entry);
        });

        let listNeedsRefresh = false;
        let queueDirty = false;
        const dequeuedItems = [];

        try {
            for (const [typeId, group] of groups.entries()) {
                if (this._isAuthLocked() || (controller && controller.signal.aborted)) return;
                let processing;
                try {
                    processing = await API.getProcessing(typeId, requestOptions);
                } catch (e) {
                    if (this._isAuthLocked() || (controller && controller.signal.aborted)) return;
                    continue; // 本类型本轮失败，下轮再试
                }
                if (generation !== this.state.queueRequestGeneration || this._isAuthLocked() || (controller && controller.signal.aborted)) return;
                const stillIds = new Set(processing.map(p => p.file_id));
                const canDiscover = typeId === currentTypeId && API.getCurrentTypeId() === currentTypeId;

                // 1) 当前类型可发现新任务；循环内仅标记脏位，避免无变化或逐项全量重绘
                processing.forEach(p => {
                    if (this.state.queue.has(p.file_id)) {
                        const changed = this.updateQueueItem(
                            p.file_id,
                            { stage: p.progress, progress: Utils.getStageProgress(p.progress) },
                            { skipRender: true },
                        );
                        if (changed) queueDirty = true;
                    } else if (canDiscover) {
                        this.state.queue.set(p.file_id, {
                            fileName: p.file_name,
                            stage: p.progress,
                            progress: Utils.getStageProgress(p.progress),
                            typeId: p.type_id || typeId,
                        });
                        queueDirty = true;
                    }

                    if (canDiscover) {
                        const rowExists = Boolean(this._fileItems && this._fileItems[p.file_id]);
                        if (rowExists) {
                            const changed = this.syncFileListRow(p.file_id, p.progress, p.parser || null);
                            if (changed && this.state.statusFilter) listNeedsRefresh = true;
                        } else if (
                            this.state.currentPage === 1
                            && (!this.state.statusFilter || this.state.statusFilter === p.progress)
                        ) {
                            listNeedsRefresh = true;
                        }
                    }
                });

                // 表格里仍呈「处理中」却已不在 /file/processing 的漏网记录（例如快解析秒完成或跨页恢复），触发刷新对齐终态
                if (canDiscover && this._fileItems) {
                    const hasStaleProcessingRow = Object.values(this._fileItems).some(
                        row => Utils.isProcessing(row.progress) && !stillIds.has(row.file_id)
                    );
                    if (hasStaleProcessingRow) listNeedsRefresh = true;
                }

                // 2) 先统一移出已出队卡片，合并为本轮至多 1 次渲染
                for (const [fileId, item] of group) {
                    if (stillIds.has(fileId)) continue;
                    const liveItem = this.state.queue.get(fileId);
                    if (!liveItem || this._isUploadStage(liveItem.stage)) continue;
                    this.removeFromQueue(fileId, { skipRender: true });
                    queueDirty = true;
                    listNeedsRefresh = true;
                    dequeuedItems.push({ fileId, item });
                }
            }

            if (queueDirty) this.renderQueue();

            // 3) 出队终态查询采用有界并发池，避免同批完成时串行等待
            if (dequeuedItems.length > 0 && !this._isAuthLocked() && !(controller && controller.signal.aborted)) {
                let cursor = 0;
                const workerCount = Math.min(MAX_DEQUEUE_STATUS_CONCURRENCY, dequeuedItems.length);
                const workers = Array.from({ length: workerCount }, async () => {
                    while (cursor < dequeuedItems.length) {
                        if (this._isAuthLocked() || (controller && controller.signal.aborted)) return;
                        const current = dequeuedItems[cursor++];
                        try {
                            const status = await API.getFileStatus(current.fileId, requestOptions);
                            if (this._isAuthLocked() || (controller && controller.signal.aborted)) return;
                            this.syncFileListRow(current.fileId, status.progress);
                            if (status.progress === 'complete') {
                                Toast.success(`${current.item.fileName} 处理完成`);
                            } else if (Utils.isFailed(status.progress)) {
                                Toast.error(`${current.item.fileName} 处理失败`);
                            }
                            if (this.state.currentFileId === current.fileId) {
                                this.loadDrawerContent(current.fileId);
                            }
                        } catch (error) {
                            // 文件可能已被删除，静默
                        }
                    }
                });
                await Promise.allSettled(workers);
            }

            if (listNeedsRefresh && !this._isAuthLocked() && !(controller && controller.signal.aborted)) {
                this.scheduleLoadFileList();
            }
        } finally {
            if (this._queuePollAbortController === controller) {
                this._queuePollAbortController = null;
            }
        }
    },
};

// 启动应用
document.addEventListener('DOMContentLoaded', () => App.init());
