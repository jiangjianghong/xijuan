/**
 * 系统运行时设置：密码会话、脱敏配置表单和差量保存。
 */
const SettingsManager = {
    payload: null,
    original: {},
    draftBeforeAuth: null,
    dirty: false,
    loading: false,
    saving: false,
    secretState: {},
    scrollFrame: null,
    pendingGroup: null,
    lastJump: null,

    GROUPS: [
        { id: 'access_control', label: '接口访问控制', icon: 'shield-check', description: '管理调用程序的密钥与免密访问来源，操作后即时生效' },
        { id: 'callback', label: '异步回调', icon: 'webhook', description: '管线阶段通知 POST 的请求超时' },
        { id: 'storage', label: 'PDF 存储', icon: 'hard-drive', description: '原始 PDF 容量和保留时间' },
        { id: 'concurrency', label: '模型并发', icon: 'gauge', description: '模型通道、业务阶段与单任务并发上限' },
        { id: 'mineru', label: 'MinerU', icon: 'file-scan', description: 'PDF 解析服务与上传限制' },
        { id: 'chunking', label: '文本分块', icon: 'split', description: '文本切分长度、重叠与分隔符' },
        { id: 'tokenizer', label: 'Token 计算', icon: 'hash', description: '本地 tiktoken 编码标准，供上下文预算和 Token 分块使用' },
        { id: 'table_name_validation', label: '表格名校验', icon: 'table-properties', description: '独立的表格名称识别模型配置' },
        { id: 'extraction', label: '字段提取', icon: 'scan-text', description: '字段提取使用的语言模型' },
        { id: 'analysis', label: '逻辑分析', icon: 'waypoints', description: '独立的分析模型与计算精度，需单独配置服务地址和模型名称' },
        { id: 'embedding', label: '向量化', icon: 'binary', description: 'Embedding 服务连接与只读运行参数' },
        { id: 'agent', label: '智能体 Agent', icon: 'bot', description: '工具调用、文本回答和 PDF 图片共用的 OpenAI 兼容模型；最大迭代轮数即时生效' },
        { id: 'vl_model', label: 'VL 视觉模型', icon: 'scan-eye', description: '视觉模型、图像限制与并发' },
        { id: 'rerank', label: 'Rerank 重排', icon: 'list-filter', description: 'Cohere-compatible 候选结果重排模型' },
        { id: 'web_search', label: '博查网络搜索', icon: 'search', description: 'Judge 规则使用的联网搜索服务' },
    ],

    FIELDS: {
        mineru: [
            ['base_url', '服务地址', 'url'], ['backend', '解析后端', 'text'],
            ['queue_width', '队列宽度', 'number', { min: 1 }],
            ['parse_timeout', '解析超时', 'number', { min: 1, unit: '秒' }],
            ['max_file_size', '单文件上限', 'number', { min: 1, unit: '字节' }],
        ],
        chunking: [
            ['chunk_size', '目标块大小', 'number', { min: 1, unit: '跟随分块长度单位' }],
            ['chunk_overlap', '块间重叠', 'number', { min: 0, unit: '跟随分块长度单位' }],
            ['max_chunk_size', '最大块大小', 'number', { min: 1, unit: '跟随分块长度单位' }],
            ['length_unit', '分块长度单位', 'select', { options: [
                { value: 'characters', label: '字符（兼容现有配置）' },
                { value: 'tokens', label: 'Token（按当前编码）' },
            ] }],
            ['separators', '分隔符优先级', 'json', { rows: 3 }],
        ],
        tokenizer: [
            ['encoding', '计算编码', 'select', { dynamic: true, unit: '用于本地估算；不保证与远端模型 tokenizer 一致' }],
        ],
        embedding: [
            ['base_url', '服务地址', 'url'], ['model', '模型名称', 'text'],
            ['api_key', 'API Key', 'secret'],
            ['embedding_dim', '向量维度', 'number', { readonly: true }],
            ['batch_size', '批量请求数', 'number', { readonly: true }],
            ['timeout', '请求超时', 'number', { readonly: true, unit: '秒' }],
            ['retry_count', '重试次数', 'number', { readonly: true }],
        ],
        extraction: [
            ['base_url', '服务地址', 'url'], ['model', '模型名称', 'text'],
            ['api_key', 'API Key', 'secret'],
            ['timeout', '请求超时', 'number', { min: 1, unit: '秒' }],
            ['retry_count', '重试次数', 'number', { min: 1 }],
            ['max_context_length', '最大上下文长度', 'number', { min: 1, unit: '字符' }],
            ['max_context_tokens', '最大上下文 Token', 'number', { min: 1, unit: 'Token 预算上限' }],
            ['temperature', '温度', 'number', { min: 0, step: 0.1 }],
            ['top_p', 'Top P', 'number', { min: 0, max: 1, step: 0.05, nullable: true }],
            ['extra_params', '附加参数', 'json', { rows: 6 }],
        ],
        table_name_validation: [
            ['base_url', '服务地址', 'url', { nullable: true }],
            ['model', '模型名称', 'text', { nullable: true }],
            ['api_key', 'API Key', 'secret'],
            ['timeout', '请求超时', 'number', { min: 1, unit: '秒', nullable: true }],
            ['retry_count', '重试次数', 'number', { min: 1, nullable: true }],
            ['max_context_length', '最大上下文长度', 'number', { min: 1, unit: '字符', nullable: true }],
            ['max_context_tokens', '最大上下文 Token', 'number', { min: 1, unit: '为空时继承字段提取设置', nullable: true }],
            ['max_context_lines', '参考行数', 'number', { min: 1, nullable: true }],
            ['temperature', '温度', 'number', { min: 0, step: 0.1, nullable: true }],
            ['top_p', 'Top P', 'number', { min: 0, max: 1, step: 0.05, nullable: true }],
            ['extra_params', '附加参数', 'json', { rows: 6, nullable: true }],
        ],
        analysis: [
            ['base_url', '服务地址', 'url'], ['model', '模型名称', 'text'],
            ['api_key', 'API Key', 'secret'],
            ['retry_count', '重试次数', 'number', { min: 1 }],
            ['temperature', '温度', 'number', { min: 0, step: 0.1 }],
            ['top_p', 'Top P', 'number', { min: 0, max: 1, step: 0.05, nullable: true }],
            ['extra_params', '附加参数', 'json', { rows: 6 }],
            ['max_context_tokens', '最大提示词 Token', 'number', { min: 1, unit: '最终 judge/custom 提示词上限，超限时拒绝请求' }],
            ['calc_precision', '计算精度', 'number', { min: 0, unit: '位小数' }],
            ['judge_timeout', '分析超时', 'number', { min: 1, unit: '秒，judge 与 custom 规则共用' }],
        ],
        agent: [
            ['base_url', '服务地址', 'url'], ['model', '模型名称', 'text'],
            ['api_key', 'API Key', 'secret'],
            ['timeout', '请求超时', 'number', { min: 1, unit: '秒' }],
            ['retry_count', '连接重试次数', 'number', { min: 1 }],
            ['temperature', '温度', 'number', { min: 0, step: 0.1 }],
            ['max_tokens', '单次最大输出 Token', 'number', { min: 1 }],
            ['extra_params', '附加参数', 'json', { rows: 6 }],
            ['max_rounds', '最大工具迭代轮数', 'number', { min: 1, max: 100, unit: '轮，默认 25；达到上限后整理已有证据' }],
            ['context_max_tokens', '模型上下文预算', 'number', { min: 4000, max: 1000000, unit: '估算 Token，最大 100 万；默认 24000，含消息、工具定义及输出预留，按实际模型容量配置' }],
            ['context_compress_threshold', '后台整理阈值', 'number', { min: 1000, max: 1000000, unit: '预计请求 Token，最大 100 万；默认 20000，建议设为上下文预算的 80%-85%（先自动折叠旧工具与已读页图，触及阈值后台汇总台账）' }],
            ['context_recent_tool_rounds', '保留工具调用组', 'number', { min: 1, max: 50, unit: '组，默认 4；预算不足时允许整理最近组' }],
            ['tool_result_max_chars', '单次工具结果上限', 'number', { min: 1000, max: 200000, unit: '字符，默认 20000；适用于工具文本结果，PDF 页图不按字符截断' }],
            ['tool_result_max_tokens', '单次工具 Token 上限', 'number', { min: 500, max: 200000, unit: '工具文本结果的 Token 安全上限' }],
        ],
        rerank: [
            ['base_url', '服务地址', 'url'], ['model', '模型名称', 'text'],
            ['api_key', 'API Key', 'secret'],
            ['timeout', '请求超时', 'number', { min: 1, unit: '秒' }],
            ['retry_count', '重试次数', 'number', { min: 1 }],
        ],
        vl_model: [
            ['base_url', '服务地址', 'url'], ['model', '模型名称', 'text'],
            ['api_key', 'API Key', 'secret'],
            ['temperature', '温度', 'number', { min: 0, step: 0.1 }],
            ['max_tokens', '最大输出 Token', 'number', { min: 1 }],
            ['timeout', '请求超时', 'number', { min: 1, unit: '秒' }],
            ['default_max_pixels', '单页最大像素', 'number', { min: 1, unit: '像素' }],
            ['pdf_storage_dir', 'PDF 存储目录', 'text'],
            ['extra_params', '附加参数', 'json', { rows: 6 }],
        ],
        web_search: [
            ['base_url', '服务地址', 'url'], ['api_key', 'API Key', 'secret'],
            ['count', '默认结果数', 'number', { min: 1 }],
            ['summary', '返回长摘要', 'boolean'],
            ['freshness', '默认时间范围', 'select', { options: ['noLimit', 'oneDay', 'oneWeek', 'oneMonth', 'oneYear'] }],
            ['timeout', '请求超时', 'number', { min: 1, unit: '秒' }],
            ['retry_count', '重试次数', 'number', { min: 1 }],
            ['max_result_length', '搜索文本上限', 'number', { min: 1, unit: '字符' }],
            ['max_result_tokens', '搜索结果 Token 上限', 'number', { min: 1, unit: '注入模型的搜索摘要 Token 上限' }],
        ],
        callback: [
            ['timeout', '请求超时', 'number', { min: 0.1, step: 0.1, unit: '秒，回调失败仅记日志、不影响主流程' }],
        ],
        storage: [
            ['max_total_bytes', 'PDF 总容量上限', 'number', { min: 0, unit: '字节，0 为不限' }],
            ['max_retention_minutes', '最长保留时间', 'number', { min: 0, unit: '分钟，0 为不限' }],
            ['cleanup_interval_minutes', '清理扫描周期', 'number', { min: 1, unit: '分钟' }],
        ],
        concurrency: [
            ['global_llm', '全局文本 LLM 并发', 'number', { min: 1 }],
            ['global_embedding', '全局 Embedding 并发', 'number', { min: 1 }],
            ['global_vl', '全局 VL 并发', 'number', { min: 1 }],
            ['global_rerank', '全局 Rerank 并发', 'number', { min: 1 }],
            ['global_table_validation', '全局表格名校验并发', 'number', { min: 1 }],
            ['global_extraction', '全局字段抽取并发', 'number', { min: 1 }],
            ['global_analysis', '全局逻辑分析总并发', 'number', { min: 1 }],
            ['task_table_validation', '单文件表格名校验并发', 'number', { min: 1 }],
            ['task_extraction', '单文件字段抽取并发', 'number', { min: 1 }],
            ['task_file_analysis', '单文件逻辑分析并发', 'number', { min: 1 }],
            ['task_embedding', '单文件向量化并发', 'number', { min: 1, unit: '单个文件同时发出的向量化批次数，须小于全局 Embedding 并发' }],
            ['independent_analysis', '独立逻辑分析并发', 'number', { min: 1, unit: '当前 worker 内所有独立分析请求合计同时执行的 item 数' }],
            ['global_pipeline', '全局文件管线并发', 'number', { min: 1 }],
        ],
    },

    escape(value) {
        return Utils.escapeHtml(String(value ?? ''));
    },

    isActive() {
        return document.getElementById('page-settings')?.classList.contains('active');
    },

    activate() {
        window.addEventListener('scroll', this.scheduleGroupSync, { passive: true });
        window.addEventListener('resize', this.scheduleGroupSync);
        // 切换工作台页面保留表单草稿，但不保留一次性展示的 API Key。
        if ((this.dirty || this.saving) && !this.draftBeforeAuth) {
            if (!Auth.locked && !AccessControl.root) AccessControl.mount();
        } else this.load();
    },

    deactivate() {
        AccessControl.unmount();
        window.removeEventListener('scroll', this.scheduleGroupSync);
        window.removeEventListener('resize', this.scheduleGroupSync);
        if (this.scrollFrame !== null) cancelAnimationFrame(this.scrollFrame);
        this.scrollFrame = null;
        this.pendingGroup = null;
        this.lastJump = null;
    },

    renderNavigation(nav) {
        nav.innerHTML = `<ul>${this.GROUPS.map(({ id, label }) =>
            `<li><button type="button" class="settings-subnav-item" data-jump-group="${id}">${label}</button></li>`
        ).join('')}</ul>`;
    },

    openLogin() {
        Auth.lock();
        document.getElementById('settings-login-error').textContent = '';
        document.getElementById('settings-login-overlay').classList.add('active');
        const password = document.getElementById('settings-password');
        password.value = '';
        setTimeout(() => password.focus(), 0);
    },

    closeLogin() {
        if (Auth.locked) return;
        document.getElementById('settings-login-overlay').classList.remove('active');
    },

    async login(event) {
        event.preventDefault();
        const input = document.getElementById('settings-password');
        const button = document.getElementById('settings-login-submit');
        const errorEl = document.getElementById('settings-login-error');
        button.disabled = true;
        errorEl.textContent = '';
        try {
            await API.settingsLogin(input.value, document.getElementById('settings-username').value);
            Auth.unlock();
            document.getElementById('settings-login-overlay').classList.remove('active');
            input.value = '';
            if (this.isActive()) this.activate();
        } catch (error) {
            errorEl.textContent = error.message;
        } finally {
            button.disabled = false;
        }
    },

    async load() {
        if (this.loading || Auth.locked) return;
        this.loading = true;
        const body = document.getElementById('settings-page-body');
        const state = document.getElementById('settings-load-state');
        const message = document.getElementById('settings-load-message');
        const retry = document.getElementById('settings-retry-btn');
        const draftScroll = this.draftBeforeAuth ? window.scrollY : 0;
        body.hidden = true;
        state.hidden = false;
        retry.hidden = true;
        message.textContent = '正在加载系统设置…';
        try {
            const data = await API.getRuntimeSettings();
            if (!this.isActive()) return;
            const oldDraft = this.draftBeforeAuth;
            this.payload = data;
            this.original = structuredClone(data.config);
            this.secretState = {};
            this.render();
            const restoredDraft = Boolean(oldDraft && oldDraft.version === data.version);
            if (restoredDraft) this.restoreDraft(oldDraft);
            else if (oldDraft) Toast.info('配置已变化，请重新应用之前的修改');
            this.draftBeforeAuth = null;
            this.setDirty(restoredDraft);
            body.hidden = false;
            state.hidden = true;
            if (restoredDraft && draftScroll) window.scrollTo({ top: draftScroll, behavior: 'instant' });
            lucide.createIcons();
            if (this.pendingGroup) this.jumpToGroup(this.pendingGroup);
            else this.scheduleGroupSync();
        } catch (error) {
            message.textContent = '加载系统设置失败：' + error.message;
            retry.hidden = false;
        } finally {
            this.loading = false;
        }
    },

    render() {
        AccessControl.unmount();
        const body = document.getElementById('settings-form-body');
        body.innerHTML = this.GROUPS.map(group => this.renderGroup(group)).join('');
        body.querySelectorAll('.settings-fields input, .settings-fields select, .settings-fields textarea').forEach(el => {
            el.addEventListener('input', () => this.setDirty(true));
            el.addEventListener('change', () => this.setDirty(true));
        });
        if (this.isActive() && !Auth.locked) {
            AccessControl.mount();
            this.scheduleGroupSync();
        }
    },

    renderGroup(group) {
        const values = this.payload.config[group.id] || {};
        const fields = (this.FIELDS[group.id] || []).map(field => this.renderField(group.id, field, values[field[0]])).join('');
        const content = group.id === 'access_control'
            ? document.getElementById('access-settings-template').innerHTML
            : `<div class="settings-fields">${fields}</div>`;
        return `<section class="settings-section" id="settings-group-${group.id}" data-settings-group="${group.id}"
            aria-labelledby="settings-title-${group.id}">
            <header class="settings-section-header">
                <div class="settings-section-icon"><i data-lucide="${group.icon}" class="w-5 h-5"></i></div>
                <div><h2 id="settings-title-${group.id}" tabindex="-1">${group.label}</h2><p>${group.description}</p></div>
            </header>
            ${content}
        </section>`;
    },

    renderField(group, definition, value) {
        const [name, label, type, options = {}] = definition;
        const path = `${group}.${name}`;
        if (type === 'secret') return this.renderSecret(path, label, value);
        const readonly = options.readonly ? ' readonly disabled' : '';
        const nullable = options.nullable ? ' data-nullable="true"' : '';
        const inputId = `setting-${group}-${name}`;
        let control;
        if (type === 'boolean') {
            control = `<label class="settings-toggle"><input id="${inputId}" data-path="${path}" type="checkbox"${value ? ' checked' : ''}${readonly}><span></span></label>`;
        } else if (type === 'select') {
            const items = options.dynamic
                ? this.payload.options?.[group]?.[name] || []
                : options.options || [];
            control = `<select id="${inputId}" data-path="${path}" class="form-select"${readonly}>${items.map(item => {
                const optionValue = typeof item === 'string' ? item : item.value;
                const optionLabel = typeof item === 'string' ? item : item.label;
                return `<option value="${this.escape(optionValue)}"${optionValue === value ? ' selected' : ''}>${this.escape(optionLabel)}</option>`;
            }).join('')}</select>`;
        } else if (type === 'json') {
            const shown = value == null ? '' : JSON.stringify(value, null, 2);
            control = `<textarea id="${inputId}" data-path="${path}" data-type="json" class="form-textarea settings-json" rows="${options.rows || 3}"${nullable}${readonly}>${this.escape(shown)}</textarea>`;
        } else {
            const attrs = type === 'number'
                ? `type="number" data-type="number"${options.min != null ? ` min="${options.min}"` : ''}${options.step != null ? ` step="${options.step}"` : ' step="1"'}`
                : `${type === 'url' ? 'type="url"' : 'type="text"'} data-type="text"`;
            control = `<input id="${inputId}" data-path="${path}" class="form-input" ${attrs} value="${this.escape(value == null ? '' : value)}"${nullable}${readonly}>`;
        }
        return `<div class="settings-field${options.readonly ? ' is-readonly' : ''}">
            <label for="${inputId}">${label}${options.readonly ? '<span class="settings-readonly-badge">只读</span>' : ''}</label>
            <div class="settings-control-row">${control}${options.unit ? `<span class="settings-unit">${options.unit}</span>` : ''}</div>
            ${options.hint ? `<p class="settings-field-hint">${this.escape(options.hint)}</p>` : ''}
        </div>`;
    },

    renderSecret(path, label, status) {
        this.secretState[path] = { action: 'keep' };
        const safePath = path.replace('.', '-');
        return `<div class="settings-field settings-secret-field" data-secret-path="${path}">
            <label>${label}</label>
            <div class="settings-secret-control">
                <span class="settings-secret-status ${status.configured ? 'configured' : ''}">
                    <i data-lucide="${status.configured ? 'shield-check' : 'shield-alert'}" class="w-4 h-4"></i>
                    ${status.configured ? '已配置' : '未配置'}
                </span>
                <input id="secret-${safePath}" class="form-input settings-secret-input" type="password" autocomplete="new-password" placeholder="输入新密钥" disabled>
                <button type="button" class="btn btn-secondary settings-secret-update" onclick="SettingsManager.beginSecretUpdate('${path}')">更新</button>
                <button type="button" class="btn btn-secondary settings-secret-cancel" onclick="SettingsManager.keepSecret('${path}')" hidden>取消</button>
                <button type="button" class="btn btn-danger settings-secret-clear" onclick="SettingsManager.clearSecret('${path}')">清除</button>
            </div>
        </div>`;
    },

    beginSecretUpdate(path) {
        const row = document.querySelector(`[data-secret-path="${path}"]`);
        const input = row.querySelector('.settings-secret-input');
        this.secretState[path] = { action: 'replace' };
        input.disabled = false;
        input.value = '';
        row.querySelector('.settings-secret-update').hidden = true;
        row.querySelector('.settings-secret-cancel').hidden = false;
        input.focus();
        this.setDirty(true);
    },

    keepSecret(path) {
        const row = document.querySelector(`[data-secret-path="${path}"]`);
        this.secretState[path] = { action: 'keep' };
        const input = row.querySelector('.settings-secret-input');
        input.value = '';
        input.disabled = true;
        row.querySelector('.settings-secret-update').hidden = false;
        row.querySelector('.settings-secret-cancel').hidden = true;
        this.recomputeDirty();
    },

    clearSecret(path) {
        const row = document.querySelector(`[data-secret-path="${path}"]`);
        this.secretState[path] = { action: 'clear' };
        const input = row.querySelector('.settings-secret-input');
        input.value = '';
        input.disabled = true;
        row.querySelector('.settings-secret-update').hidden = false;
        row.querySelector('.settings-secret-cancel').hidden = true;
        this.setDirty(true);
    },

    scheduleGroupSync() {
        if (SettingsManager.scrollFrame !== null) return;
        SettingsManager.scrollFrame = requestAnimationFrame(() => {
            SettingsManager.scrollFrame = null;
            SettingsManager.syncActiveGroup();
        });
    },

    syncActiveGroup() {
        const nav = document.getElementById('settings-subnav');
        const body = document.getElementById('settings-page-body');
        if (nav.hidden || body.hidden) return;
        // 靠近页尾时多个分组可能跳到同一位置，优先保留用户明确选择的分组。
        if (this.lastJump?.top === window.scrollY) return;
        this.lastJump = null;
        const sections = [...body.querySelectorAll('[data-settings-group]')];
        if (!sections.length) return;
        const line = body.querySelector('.settings-toolbar').getBoundingClientRect().bottom + 12;
        let section = sections[0];
        for (const item of sections) {
            if (item.getBoundingClientRect().top > line) break;
            section = item;
        }
        const root = document.scrollingElement;
        if (window.scrollY > 0 && window.scrollY + window.innerHeight >= root.scrollHeight - 2) {
            section = sections[sections.length - 1];
        }
        this.markActiveGroup(section.dataset.settingsGroup);
    },

    markActiveGroup(group) {
        const nav = document.getElementById('settings-subnav');
        const current = nav.querySelector('[aria-current="location"]');
        if (current?.dataset.jumpGroup === group) return;
        const index = this.GROUPS.findIndex(item => item.id === group);
        if (index < 0) return;
        nav.style.setProperty('--settings-row', index);
        current?.removeAttribute('aria-current');
        nav.querySelector(`[data-jump-group="${group}"]`)?.setAttribute('aria-current', 'location');
    },

    jumpToGroup(group) {
        if (!this.isActive()) return;
        const section = document.getElementById(`settings-group-${group}`);
        if (!section?.getClientRects().length) {
            this.pendingGroup = group;
            document.getElementById('workspace-title').focus({ preventScroll: true });
            return;
        }
        this.pendingGroup = null;
        section.scrollIntoView({ behavior: 'instant', block: 'start' });
        this.lastJump = { top: window.scrollY };
        document.getElementById(`settings-title-${group}`).focus({ preventScroll: true });
        this.markActiveGroup(group);
    },

    parseControl(control) {
        if (control.type === 'checkbox') return control.checked;
        const raw = control.value.trim();
        if (control.dataset.nullable === 'true' && raw === '') return null;
        if (control.dataset.type === 'number') {
            const value = Number(raw);
            if (!Number.isFinite(value)) throw new Error('请输入有效数字');
            return value;
        }
        if (control.dataset.type === 'json') {
            if (raw === '' && control.dataset.nullable === 'true') return null;
            try { return JSON.parse(raw); }
            catch (_) { throw new Error('JSON 格式不正确'); }
        }
        return raw;
    },

    collectDraft() {
        const values = structuredClone(this.original);
        document.querySelectorAll('#settings-form [data-path]').forEach(control => {
            if (control.disabled) return;
            const [group, field] = control.dataset.path.split('.');
            try { values[group][field] = this.parseControl(control); }
            catch (error) { error.control = control; throw error; }
        });
        const secrets = {};
        Object.entries(this.secretState).forEach(([path, state]) => {
            if (state.action === 'replace') {
                const input = document.querySelector(`[data-secret-path="${path}"] .settings-secret-input`);
                const value = input.value.trim();
                if (!value) {
                    const error = new Error(`${path} 的新密钥不能为空`);
                    error.control = input;
                    throw error;
                }
                secrets[path] = { action: 'replace', value };
            } else if (state.action === 'clear') secrets[path] = { action: 'clear' };
        });
        return { version: this.payload.version, values, secrets };
    },

    buildChanges(values) {
        const changes = {};
        this.GROUPS.forEach(group => {
            (this.FIELDS[group.id] || []).forEach(([field, , type, options = {}]) => {
                if (type === 'secret' || options.readonly) return;
                const oldValue = this.original[group.id][field];
                const newValue = values[group.id][field];
                if (JSON.stringify(oldValue) !== JSON.stringify(newValue)) {
                    if (!changes[group.id]) changes[group.id] = {};
                    changes[group.id][field] = newValue;
                }
            });
        });
        return changes;
    },

    async save(event) {
        event.preventDefault();
        if (this.saving || !this.payload) return;
        let draft;
        try { draft = this.collectDraft(); }
        catch (error) {
            if (error.control) {
                error.control.scrollIntoView({ behavior: 'instant', block: 'center' });
                error.control.focus({ preventScroll: true });
            }
            Toast.error(error.message);
            return;
        }
        const payload = {
            base_version: this.payload.version,
            changes: this.buildChanges(draft.values),
            secrets: draft.secrets,
        };
        if (!Object.keys(payload.changes).length && !Object.keys(payload.secrets).length) {
            this.setDirty(false);
            return;
        }
        const button = document.getElementById('settings-save-btn');
        this.saving = true;
        button.disabled = true;
        try {
            const updated = await API.updateRuntimeSettings(payload);
            this.payload = updated;
            this.original = structuredClone(updated.config);
            this.secretState = {};
            this.render();
            this.setDirty(false);
            lucide.createIcons();
            Toast.success('配置已保存并即时生效');
        } catch (error) {
            if (error.status === 401) {
                this.draftBeforeAuth = draft;
                this.openLogin();
            } else if (error.status === 409) {
                this.conflictDraft = draft;
                Toast.error('配置已被其他管理员修改，正在加载最新配置并只重新应用本次修改');
                await this.reloadConflictDraft();
            } else {
                Toast.error('保存失败: ' + error.message);
            }
        } finally {
            this.saving = false;
            button.disabled = !this.dirty;
        }
    },

    async reloadConflictDraft() {
        const draft = this.conflictDraft;
        if (!draft) return;
        const changes = this.buildChanges(draft.values);
        const latest = await API.getRuntimeSettings();
        this.payload = latest;
        this.original = structuredClone(latest.config);
        this.secretState = {};
        this.render();
        const rebasedValues = structuredClone(latest.config);
        Object.entries(changes).forEach(([group, fields]) => {
            Object.assign(rebasedValues[group], fields);
        });
        this.restoreDraft({ version: latest.version, values: rebasedValues, secrets: draft.secrets });
        this.conflictDraft = null;
        this.setDirty(true);
        lucide.createIcons();
    },

    restoreDraft(draft) {
        Object.entries(draft.values).forEach(([group, fields]) => {
            Object.entries(fields).forEach(([field, value]) => {
                const control = document.querySelector(`[data-path="${group}.${field}"]`);
                if (!control || control.disabled) return;
                if (control.type === 'checkbox') control.checked = Boolean(value);
                else if (control.dataset.type === 'json') control.value = value == null ? '' : JSON.stringify(value, null, 2);
                else control.value = value == null ? '' : value;
            });
        });
        Object.entries(draft.secrets || {}).forEach(([path, operation]) => {
            if (operation.action === 'clear') this.clearSecret(path);
            else if (operation.action === 'replace') {
                this.beginSecretUpdate(path);
                document.querySelector(`[data-secret-path="${path}"] .settings-secret-input`).value = operation.value;
            }
        });
        this.setDirty(true);
    },

    recomputeDirty() {
        try {
            const draft = this.collectDraft();
            const changed = Object.keys(this.buildChanges(draft.values)).length > 0 || Object.keys(draft.secrets).length > 0;
            this.setDirty(changed);
        } catch (_) {
            this.setDirty(true);
        }
    },

    setDirty(value) {
        this.dirty = value;
        const status = document.getElementById('settings-save-status');
        if (status) status.textContent = value ? '未保存' : '';
        const button = document.getElementById('settings-save-btn');
        if (button) button.disabled = this.saving || !value;
    },
};
