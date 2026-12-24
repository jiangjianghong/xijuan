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
    modelListsByGroup: {},
    modelListsByBaseUrl: {},
    probeBusy: {},
    scrollFrame: null,
    pendingGroup: null,
    lastJump: null,

    MODEL_PROBE_GROUPS: new Set([
        'embedding', 'extraction', 'table_name_validation',
        'analysis', 'agent', 'agent_helper', 'rerank', 'vl_model',
    ]),
    INHERIT_PARENT_GROUPS: {
        table_name_validation: 'extraction',
        agent_helper: 'agent',
    },
    THINKING_GROUPS: new Set([
        'extraction', 'table_name_validation', 'analysis',
        'agent', 'agent_helper', 'vl_model',
    ]),
    REASONING_LEVELS: [
        { value: 'none', label: '关闭' },
        { value: 'low', label: '低' },
        { value: 'medium', label: '中' },
        { value: 'high', label: '高' },
    ],

    GROUPS: [
        { id: 'access_control', label: '接口访问控制', icon: 'shield-check', description: '管理调用程序的密钥与免密访问来源，操作后即时生效' },
        { id: 'callback', label: '异步回调', icon: 'webhook', description: '管线阶段通知 POST 的请求超时' },
        { id: 'storage', label: '存储与清理', icon: 'hard-drive', description: '原始 PDF 容量、保留时间及调用日志/分析任务 TTL 清理' },
        { id: 'concurrency', label: '模型并发', icon: 'gauge', description: '模型通道、业务阶段与单任务并发上限' },
        { id: 'mineru', label: '文档解析', icon: 'file-scan', description: '默认解析器、MinerU 服务与上传限制' },
        { id: 'chunking', label: '文本分块', icon: 'split', description: '文本切分长度、重叠与分隔符' },
        { id: 'tokenizer', label: 'Token 计算', icon: 'hash', description: '本地 tiktoken 编码标准，供上下文预算和 Token 分块使用' },
        { id: 'table_name_validation', label: '表格名校验', icon: 'table-properties', description: '独立的表格名称识别模型配置，留空项继承字段提取' },
        { id: 'extraction', label: '字段提取', icon: 'scan-text', description: '字段提取使用的语言模型' },
        { id: 'analysis', label: '逻辑分析', icon: 'waypoints', description: '独立的分析模型与计算精度，需单独配置服务地址和模型名称' },
        { id: 'embedding', label: '向量化', icon: 'binary', description: 'Embedding 服务连接与只读运行参数' },
        { id: 'milvus', label: 'Milvus 超时与保活', icon: 'database', description: '向量库分级 RPC 超时与保活参数（仅开放以下子字段热配置，连接地址/认证/集合名需重启修改）' },
        { id: 'agent', label: '智能体主模型', icon: 'bot', description: '负责工具调用、研究回答与 PDF 视觉阅读的主模型；最大迭代轮数与上下文参数即时生效' },
        { id: 'agent_helper', label: '智能体辅助模型', icon: 'sparkles', description: '专用于后台证据台账摘要、会话自动标题与推荐追问；留空项自动继承智能体主模型' },
        { id: 'vl_model', label: 'VL 视觉模型', icon: 'scan-eye', description: '视觉模型、图像限制与并发' },
        { id: 'rerank', label: 'Rerank 重排', icon: 'list-filter', description: 'Cohere-compatible 候选结果重排模型' },
        { id: 'web_search', label: '博查网络搜索', icon: 'search', description: 'Judge 规则使用的联网搜索服务' },
    ],

    FIELDS: {
        mineru: [
            ['default_parser', '默认解析器', 'select', {
                options: [
                    { value: 'mineru', label: '精准解析（MinerU）' },
                    { value: 'pymupdf', label: '快速解析（PyMuPDF）' },
                ],
                unit: '新建文件类型或上传未指定解析器时的系统默认方案',
            }],
            ['request_mode', 'MinerU 请求模式', 'select', {
                options: [
                    { value: 'sync', label: '同步请求（/file_parse）' },
                    { value: 'async', label: '异步任务（/tasks 提交并轮询）' },
                ],
                unit: '推荐异步模式，避免大文件长连接断连',
            }],
            ['base_url', '服务地址', 'url'], ['backend', 'MinerU 解析 backend', 'text'],
            ['queue_width', 'MinerU 队列宽度', 'number', { min: 1, unit: '精准解析并发上限' }],
            ['pymupdf_queue_width', 'PyMuPDF 快速解析并发上限', 'number', { min: 1, unit: '本机快速解析并发，受全局文件管线并发约束' }],
            ['parse_timeout', '解析超时', 'number', { min: 1, unit: '秒（同步为单次超时，异步为总等待上限）' }],
            ['submit_timeout', '异步提交超时', 'number', { min: 1, unit: '秒（仅异步模式，上传 PDF 单次请求超时）' }],
            ['poll_interval', '异步轮询间隔', 'number', { min: 0.5, step: 0.5, unit: '秒（仅异步模式）' }],
            ['poll_timeout', '状态查询超时', 'number', { min: 1, unit: '秒（仅异步模式，单次查询上限）' }],
            ['result_timeout', '结果拉取超时', 'number', { min: 1, unit: '秒（仅异步模式，大文档下载上限）' }],
            ['poll_max_consecutive_errors', '轮询容错次数', 'number', { min: 1, unit: '次（连续网络异常达此次数才判失败）' }],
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
        milvus: [
            ['connect_timeout', '连接超时', 'number', { min: 1, max: 120, step: 1, unit: '秒（1-120）' }],
            ['rpc_timeout', '常规 RPC 超时', 'number', { min: 1, max: 300, step: 1, unit: '秒（1-300），用于建索引/加载/检索/删除/检查' }],
            ['insert_timeout', '写入超时', 'number', { min: 1, max: 600, step: 1, unit: '秒（1-600），用于 insert 批量写入' }],
            ['flush_timeout', '落盘 Flush 超时', 'number', { min: 1, max: 600, step: 1, unit: '秒（1-600），用于 flush 持久化' }],
            ['keep_alive_time_ms', '保活探测间隔', 'number', { min: 5000, max: 300000, step: 1000, unit: '毫秒（5000-300000）；变更后标记按需重连' }],
            ['keep_alive_timeout_ms', '保活探测超时', 'number', { min: 1000, max: 60000, step: 1000, unit: '毫秒（1000-60000）；变更后标记按需重连' }],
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
            ['max_batch_items', '独立分析单批最大条目数', 'number', { min: 1, max: 5000, unit: '条（1-5000），即时生效' }],
            ['max_batch_total_rules', '独立分析单批最大规则总数', 'number', { min: 1, max: 50000, unit: '条（items × rules，1-50000），即时生效' }],
            ['stream_queue_maxsize', '独立分析流式队列上限', 'number', { min: 16, max: 4096, unit: '事件数（16-4096），即时生效' }],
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
        agent_helper: [
            ['base_url', '服务地址', 'url', { nullable: true, unit: '留空继承主模型' }],
            ['model', '模型名称', 'text', { nullable: true, unit: '留空继承主模型' }],
            ['api_key', 'API Key', 'secret'],
            ['timeout', '请求超时', 'number', { min: 1, unit: '秒，留空继承主模型', nullable: true }],
            ['retry_count', '连接重试次数', 'number', { min: 1, nullable: true }],
            ['temperature', '温度', 'number', { min: 0, step: 0.1, nullable: true }],
            ['max_tokens', '单次最大输出 Token', 'number', { min: 1, nullable: true }],
            ['extra_params', '附加参数', 'json', { rows: 5, nullable: true }],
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
            ['cleanup_interval_minutes', '清理扫描周期', 'number', { min: 1, unit: '分钟，变更后立即唤醒清理循环' }],
            ['invocation_log_retention_days', '调用日志保留天数', 'number', { min: 0, max: 3650, unit: '天（0-3650），0 表示关闭自动清理（仅删终态记录）' }],
            ['analysis_task_retention_days', '独立分析任务保留天数', 'number', { min: 0, max: 3650, unit: '天（0-3650），0 表示关闭自动清理（仅删终态记录）' }],
            ['retention_batch_size', '清理单批删除上限', 'number', { min: 50, max: 5000, step: 50, unit: '条/批（50-5000），分批短事务避免长时间锁表' }],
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
        body.querySelectorAll('.settings-fields input[data-path], .settings-fields select[data-path], .settings-fields textarea[data-path]').forEach(el => {
            el.addEventListener('input', () => {
                this.setDirty(true);
                const [group, field] = (el.dataset.path || '').split('.');
                if (field === 'extra_params' && this.THINKING_GROUPS.has(group)) {
                    this.syncThinkingControlFromJson(group);
                }
            });
            el.addEventListener('change', () => this.setDirty(true));
        });
        this.bindModelComboboxes(body);
        this.bindThinkingControls(body);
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
        const isModelGroup = this.MODEL_PROBE_GROUPS.has(group.id);
        const actions = isModelGroup
            ? `<div class="settings-section-actions">
                <button type="button" class="btn btn-secondary settings-probe-btn" data-fetch-models="${group.id}" onclick="SettingsManager.fetchModels('${group.id}')">
                    <i data-lucide="refresh-cw" class="w-4 h-4"></i><span>获取模型</span>
                </button>
                <button type="button" class="btn btn-secondary settings-probe-btn" data-test-model="${group.id}" onclick="SettingsManager.testModel('${group.id}')">
                    <i data-lucide="zap" class="w-4 h-4"></i><span>测试连接</span>
                </button>
            </div>`
            : '';
        const feedback = isModelGroup
            ? `<div class="settings-probe-feedback" data-probe-feedback="${group.id}" role="status" hidden></div>`
            : '';
        return `<section class="settings-section" id="settings-group-${group.id}" data-settings-group="${group.id}"
            aria-labelledby="settings-title-${group.id}">
            <header class="settings-section-header">
                <div class="settings-section-title-wrap">
                    <div class="settings-section-icon"><i data-lucide="${group.icon}" class="w-5 h-5"></i></div>
                    <div><h2 id="settings-title-${group.id}" tabindex="-1">${group.label}</h2><p>${group.description}</p></div>
                </div>
                ${actions}
            </header>
            ${feedback}
            ${content}
        </section>`;
    },

    renderThinkingControl(group, extraParams) {
        const rawEffort = extraParams && typeof extraParams === 'object' ? extraParams.reasoning_effort : undefined;
        const levelIndex = this.REASONING_LEVELS.findIndex(item => item.value === rawEffort);
        const enabled = levelIndex >= 0;
        const activeIndex = enabled ? levelIndex : 2; // 默认开启时落在 medium（中）
        const activeValue = this.REASONING_LEVELS[activeIndex].value;
        const ticks = this.REASONING_LEVELS.map((item, idx) =>
            `<button type="button" class="thinking-seg-btn${enabled && idx === activeIndex ? ' is-active' : ''}" role="radio" aria-checked="${enabled && idx === activeIndex ? 'true' : 'false'}" data-thinking-tick="${group}" data-level-index="${idx}" data-level-value="${item.value}">${item.label}</button>`
        ).join('');
        const hintHtml = enabled
            ? `当前为传入 <code>reasoning_effort = ${activeValue}</code>，已与下方「附加参数」JSON 双向同步。`
            : `当前为不传入（跟随模型/网关默认，避免与自定义附加参数冲突）；开启左侧开关后与下方「附加参数」双向同步。`;
        return `<div class="settings-field settings-thinking-field" data-thinking-group="${group}" data-enabled="${enabled ? 'true' : 'false'}" data-active-index="${activeIndex}">
            <div class="settings-thinking-bar">
                <div class="settings-thinking-meta">
                    <span class="settings-thinking-label">思考强度 <code>reasoning_effort</code></span>
                    <div class="settings-thinking-switch-wrap">
                        <label class="settings-toggle settings-toggle-sm" title="切换是否向请求传入 reasoning_effort">
                            <input type="checkbox" data-thinking-enable="${group}"${enabled ? ' checked' : ''} aria-label="是否传入 reasoning_effort">
                            <span></span>
                        </label>
                        <span class="settings-thinking-state${enabled ? ' is-on' : ''}" data-thinking-state="${group}">${enabled ? '当前为传入' : '当前为不传入'}</span>
                    </div>
                </div>
                <div class="thinking-segmented${enabled ? '' : ' is-disabled'}" data-thinking-slider-wrap="${group}" role="radiogroup" aria-label="思考强度档位" style="--seg-pos: ${activeIndex};">
                    <span class="thinking-segmented-thumb" aria-hidden="true"></span>
                    ${ticks}
                </div>
            </div>
            <p class="settings-field-hint" data-thinking-hint="${group}">${hintHtml}</p>
        </div>`;
    },

    renderField(group, definition, value) {
        const [name, label, type, options = {}] = definition;
        const path = `${group}.${name}`;
        if (type === 'secret') return this.renderSecret(path, label, value);
        const readonly = options.readonly ? ' readonly disabled' : '';
        const nullable = options.nullable ? ' data-nullable="true"' : '';
        const inputId = `setting-${group}-${name}`;
        let prefixHtml = '';
        if (name === 'extra_params' && this.THINKING_GROUPS.has(group)) {
            prefixHtml = this.renderThinkingControl(group, value);
        }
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
        } else if (name === 'model' && this.MODEL_PROBE_GROUPS.has(group)) {
            control = `<div class="settings-model-combobox" data-model-combobox="${group}">
                <input id="${inputId}" data-path="${path}" data-type="text" class="form-input settings-model-input" type="text" autocomplete="off" placeholder="可手动输入或点击「获取模型」下拉选择" value="${this.escape(value == null ? '' : value)}"${nullable}${readonly}>
                <button type="button" class="settings-model-toggle" data-model-toggle="${group}" aria-label="展开可选模型列表" title="展开可选模型列表"><i data-lucide="chevron-down" class="w-4 h-4"></i></button>
                <div class="settings-model-dropdown" data-model-dropdown="${group}" role="listbox" hidden></div>
            </div>`;
        } else {
            const attrs = type === 'number'
                ? `type="number" data-type="number"${options.min != null ? ` min="${options.min}"` : ''}${options.step != null ? ` step="${options.step}"` : ' step="1"'}`
                : `${type === 'url' ? 'type="url"' : 'type="text"'} data-type="text"`;
            control = `<input id="${inputId}" data-path="${path}" class="form-input" ${attrs} value="${this.escape(value == null ? '' : value)}"${nullable}${readonly}>`;
        }
        return `${prefixHtml}<div class="settings-field${options.readonly ? ' is-readonly' : ''}${type === 'json' ? ' settings-field-wide' : ''}">
            <label for="${inputId}">${label}${options.readonly ? '<span class="settings-readonly-badge">只读</span>' : ''}</label>
            <div class="settings-control-row">${control}${options.unit ? `<span class="settings-unit">${options.unit}</span>` : ''}</div>
            ${options.hint ? `<p class="settings-field-hint">${this.escape(options.hint)}</p>` : ''}
        </div>`;
    },

    getCachedModelsForGroup(group) {
        if (Array.isArray(this.modelListsByGroup[group]) && this.modelListsByGroup[group].length) {
            return this.modelListsByGroup[group];
        }
        const baseInput = document.querySelector(`[data-path="${group}.base_url"]`);
        let baseUrl = (baseInput?.value || '').trim().replace(/\/+$/, '');
        if (!baseUrl && this.INHERIT_PARENT_GROUPS[group]) {
            const parentInput = document.querySelector(`[data-path="${this.INHERIT_PARENT_GROUPS[group]}.base_url"]`);
            baseUrl = (parentInput?.value || '').trim().replace(/\/+$/, '');
        }
        if (baseUrl && Array.isArray(this.modelListsByBaseUrl[baseUrl])) {
            return this.modelListsByBaseUrl[baseUrl];
        }
        return [];
    },

    renderModelDropdown(group, filterText = '') {
        const dropdown = document.querySelector(`[data-model-dropdown="${group}"]`);
        if (!dropdown) return;
        const models = this.getCachedModelsForGroup(group);
        const query = filterText.trim().toLowerCase();
        const input = document.querySelector(`[data-path="${group}.model"]`);
        const currentVal = (input?.value || '').trim();
        if (!models.length) {
            dropdown.innerHTML = `<div class="settings-model-empty">暂无缓存模型，请点击右上角「获取模型」拉取</div>`;
            return;
        }
        const filtered = query ? models.filter(id => id.toLowerCase().includes(query)) : models;
        if (!filtered.length) {
            dropdown.innerHTML = `<div class="settings-model-empty">未匹配到包含 “${this.escape(filterText.trim())}” 的模型（可直接手动保存）</div>`;
            return;
        }
        dropdown.innerHTML = filtered.slice(0, 200).map(id =>
            `<button type="button" class="settings-model-option${id === currentVal ? ' is-selected' : ''}" role="option" data-model-option="${group}" data-model-value="${this.escape(id)}">${this.escape(id)}</button>`
        ).join('');
    },

    openModelDropdown(group, filterText = '') {
        document.querySelectorAll('.settings-model-dropdown').forEach(el => {
            if (el.dataset.modelDropdown !== group) el.hidden = true;
        });
        const dropdown = document.querySelector(`[data-model-dropdown="${group}"]`);
        if (!dropdown) return;
        this.renderModelDropdown(group, filterText);
        dropdown.hidden = false;
    },

    closeAllModelDropdowns() {
        document.querySelectorAll('.settings-model-dropdown').forEach(el => { el.hidden = true; });
    },

    bindModelComboboxes(root) {
        root.querySelectorAll('[data-model-combobox]').forEach(box => {
            const group = box.dataset.modelCombobox;
            const input = box.querySelector(`[data-path="${group}.model"]`);
            const toggle = box.querySelector(`[data-model-toggle="${group}"]`);
            const dropdown = box.querySelector(`[data-model-dropdown="${group}"]`);
            if (!input || !toggle || !dropdown) return;

            input.addEventListener('focus', () => {
                if (this.getCachedModelsForGroup(group).length) {
                    this.openModelDropdown(group, '');
                }
            });
            input.addEventListener('input', () => {
                if (!dropdown.hidden || this.getCachedModelsForGroup(group).length) {
                    this.openModelDropdown(group, input.value);
                }
            });
            input.addEventListener('keydown', (event) => {
                if (event.key === 'Escape') this.closeAllModelDropdowns();
            });
            toggle.addEventListener('click', async () => {
                if (!dropdown.hidden) {
                    dropdown.hidden = true;
                    return;
                }
                if (!this.getCachedModelsForGroup(group).length) {
                    await this.fetchModels(group, { openDropdown: true });
                    return;
                }
                this.openModelDropdown(group, '');
                input.focus();
            });
            dropdown.addEventListener('mousedown', (event) => {
                const option = event.target.closest('[data-model-option]');
                if (!option) return;
                event.preventDefault();
                input.value = option.dataset.modelValue || '';
                input.dispatchEvent(new Event('input', { bubbles: true }));
                dropdown.hidden = true;
            });
        });
        if (!this._boundOutsideClick) {
            this._boundOutsideClick = true;
            document.addEventListener('click', (event) => {
                if (!event.target.closest('[data-model-combobox]')) {
                    this.closeAllModelDropdowns();
                }
            });
        }
    },

    bindThinkingControls(root) {
        const count = this.REASONING_LEVELS.length;
        root.querySelectorAll('[data-thinking-group]').forEach(container => {
            const group = container.dataset.thinkingGroup;
            const toggle = container.querySelector(`[data-thinking-enable="${group}"]`);
            const track = container.querySelector(`[data-thinking-slider-wrap="${group}"]`);
            const ticks = [...container.querySelectorAll(`[data-thinking-tick="${group}"]`)];
            if (!toggle || !track) return;

            const currentIndex = () => {
                const raw = Number(container.dataset.activeIndex);
                return Number.isFinite(raw) ? Math.max(0, Math.min(count - 1, raw)) : 2;
            };

            const selectIndex = (idx) => {
                const clamped = Math.max(0, Math.min(count - 1, idx));
                const level = this.REASONING_LEVELS[clamped]?.value || 'medium';
                this.applyThinkingControlToJson(group, true, level);
                this.updateThinkingControlVisual(group, true, clamped);
            };

            toggle.addEventListener('change', () => {
                const enabled = toggle.checked;
                const idx = currentIndex();
                const level = this.REASONING_LEVELS[idx]?.value || 'medium';
                this.applyThinkingControlToJson(group, enabled, level);
                this.updateThinkingControlVisual(group, enabled, idx);
            });

            // 指针拖拽跟手滑动 + 松手弹性吸附
            let dragState = null;
            let suppressClick = false;
            const posFromClientX = (clientX) => {
                const rect = track.getBoundingClientRect();
                const pad = 3;
                const innerW = Math.max(1, rect.width - pad * 2);
                const segW = innerW / count;
                const rel = (clientX - rect.left - pad - segW / 2) / segW;
                return Math.max(0, Math.min(count - 1, rel));
            };

            track.addEventListener('pointerdown', (event) => {
                if (event.button > 0) return;
                dragState = {
                    pointerId: event.pointerId,
                    startX: event.clientX,
                    moved: false,
                    captured: false,
                    floatPos: posFromClientX(event.clientX),
                };
            });

            track.addEventListener('pointermove', (event) => {
                if (!dragState || event.pointerId !== dragState.pointerId) return;
                if (!dragState.moved && Math.abs(event.clientX - dragState.startX) < 4) return;
                if (!dragState.captured) {
                    dragState.captured = true;
                    try { track.setPointerCapture(event.pointerId); } catch (_) {}
                }
                dragState.moved = true;
                track.classList.remove('is-disabled');
                track.classList.add('is-dragging');
                const floatPos = posFromClientX(event.clientX);
                dragState.floatPos = floatPos;
                track.style.setProperty('--seg-pos', floatPos.toFixed(4));
                const nearest = Math.round(floatPos);
                ticks.forEach(btn => {
                    const idx = Number(btn.dataset.levelIndex);
                    btn.classList.toggle('is-active', idx === nearest);
                });
            });

            const finishDrag = (event, cancelled = false) => {
                if (!dragState || event.pointerId !== dragState.pointerId) return;
                const wasMoved = dragState.moved;
                const wasCaptured = dragState.captured;
                const targetIdx = Math.round(dragState.floatPos);
                if (wasCaptured) {
                    try { track.releasePointerCapture(event.pointerId); } catch (_) {}
                }
                dragState = null;
                track.classList.remove('is-dragging');
                if (wasMoved) {
                    suppressClick = true;
                    setTimeout(() => { suppressClick = false; }, 0);
                    if (cancelled) this.updateThinkingControlVisual(group, toggle.checked, currentIndex());
                    else selectIndex(targetIdx);
                }
            };
            track.addEventListener('pointerup', (e) => finishDrag(e, false));
            track.addEventListener('pointercancel', (e) => finishDrag(e, true));

            ticks.forEach(tick => {
                tick.addEventListener('click', () => {
                    if (suppressClick) return;
                    selectIndex(Number(tick.dataset.levelIndex));
                });
                tick.addEventListener('keydown', (event) => {
                    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
                        event.preventDefault();
                        const next = Math.min(count - 1, currentIndex() + 1);
                        selectIndex(next);
                        ticks[next]?.focus();
                    } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
                        event.preventDefault();
                        const prev = Math.max(0, currentIndex() - 1);
                        selectIndex(prev);
                        ticks[prev]?.focus();
                    }
                });
            });
        });
    },

    updateThinkingControlVisual(group, enabled, levelIndex) {
        const container = document.querySelector(`[data-thinking-group="${group}"]`);
        if (!container) return;
        const toggle = container.querySelector(`[data-thinking-enable="${group}"]`);
        const stateBadge = container.querySelector(`[data-thinking-state="${group}"]`);
        const track = container.querySelector(`[data-thinking-slider-wrap="${group}"]`);
        const hintEl = container.querySelector(`[data-thinking-hint="${group}"]`);
        const clamped = Math.max(0, Math.min(this.REASONING_LEVELS.length - 1, Number.isFinite(levelIndex) ? levelIndex : 2));
        const activeValue = this.REASONING_LEVELS[clamped].value;

        container.dataset.enabled = enabled ? 'true' : 'false';
        container.dataset.activeIndex = String(clamped);
        if (toggle) toggle.checked = enabled;
        if (stateBadge) {
            stateBadge.textContent = enabled ? '当前为传入' : '当前为不传入';
            stateBadge.classList.toggle('is-on', enabled);
        }
        if (track) {
            track.classList.toggle('is-disabled', !enabled);
            track.classList.remove('is-dragging');
            track.style.setProperty('--seg-pos', String(clamped));
        }
        container.querySelectorAll(`[data-thinking-tick="${group}"]`).forEach(btn => {
            const idx = Number(btn.dataset.levelIndex);
            const active = enabled && idx === clamped;
            btn.classList.toggle('is-active', active);
            btn.setAttribute('aria-checked', active ? 'true' : 'false');
        });
        if (hintEl) {
            hintEl.innerHTML = enabled
                ? `当前为传入 <code>reasoning_effort = ${activeValue}</code>，已与下方「附加参数」JSON 双向同步。`
                : `当前为不传入（跟随模型/网关默认，避免与自定义附加参数冲突）；开启左侧开关后与下方「附加参数」双向同步。`;
        }
    },

    applyThinkingControlToJson(group, enabled, level) {
        const textarea = document.querySelector(`[data-path="${group}.extra_params"]`);
        if (!textarea) return;
        const raw = textarea.value.trim();
        let obj = {};
        if (raw) {
            try {
                const parsed = JSON.parse(raw);
                if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
                    obj = { ...parsed };
                } else {
                    Toast.error('附加参数不是有效 JSON 对象，请先修正格式后再切换思考强度');
                    return;
                }
            } catch (_) {
                Toast.error('附加参数 JSON 格式有误，请先修正后再切换思考强度');
                return;
            }
        }
        if (enabled) {
            obj.reasoning_effort = level;
            textarea.value = JSON.stringify(obj, null, 2);
        } else {
            delete obj.reasoning_effort;
            const isNullable = textarea.dataset.nullable === 'true';
            textarea.value = (isNullable && Object.keys(obj).length === 0) ? '' : JSON.stringify(obj, null, 2);
        }
        this.setDirty(true);
    },

    syncThinkingControlFromJson(group) {
        const textarea = document.querySelector(`[data-path="${group}.extra_params"]`);
        if (!textarea) return;
        const raw = textarea.value.trim();
        if (!raw) {
            this.updateThinkingControlVisual(group, false, 2);
            return;
        }
        try {
            const parsed = JSON.parse(raw);
            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return;
            const idx = this.REASONING_LEVELS.findIndex(item => item.value === parsed.reasoning_effort);
            if (idx >= 0) this.updateThinkingControlVisual(group, true, idx);
            else this.updateThinkingControlVisual(group, false, 2);
        } catch (_) {
            // 用户正在输入半截 JSON 时暂不覆盖控件
        }
    },

    readSecretOperation(path) {
        const state = this.secretState[path] || { action: 'keep' };
        if (state.action === 'replace') {
            const input = document.querySelector(`[data-secret-path="${path}"] .settings-secret-input`);
            return { action: 'replace', value: (input?.value || '').trim() };
        }
        if (state.action === 'clear') return { action: 'clear' };
        return { action: 'keep' };
    },

    buildProbePayload(group, includeModelAndExtra = false) {
        const baseInput = document.querySelector(`[data-path="${group}.base_url"]`);
        const modelInput = document.querySelector(`[data-path="${group}.model"]`);
        const extraInput = document.querySelector(`[data-path="${group}.extra_params"]`);
        const payload = {
            group,
            base_url: (baseInput?.value || '').trim() || null,
            api_key: this.readSecretOperation(`${group}.api_key`),
        };
        if (includeModelAndExtra) {
            payload.model = (modelInput?.value || '').trim() || null;
            if (extraInput) {
                const raw = extraInput.value.trim();
                if (raw) {
                    try { payload.extra_params = JSON.parse(raw); }
                    catch (_) { throw new Error('附加参数 JSON 格式不正确，请修正后再测试'); }
                }
            }
        }
        const parentGroup = this.INHERIT_PARENT_GROUPS[group];
        if (parentGroup) {
            const parentBase = document.querySelector(`[data-path="${parentGroup}.base_url"]`);
            const parentModel = document.querySelector(`[data-path="${parentGroup}.model"]`);
            payload.fallback = {
                base_url: (parentBase?.value || '').trim() || null,
                model: (parentModel?.value || '').trim() || null,
                api_key: this.readSecretOperation(`${parentGroup}.api_key`),
            };
        }
        return payload;
    },

    setProbeFeedback(group, variant, text) {
        const box = document.querySelector(`[data-probe-feedback="${group}"]`);
        if (!box) return;
        box.hidden = false;
        box.dataset.variant = variant;
        box.textContent = text;
    },

    setProbeButtonsBusy(group, busy) {
        this.probeBusy[group] = busy;
        document.querySelectorAll(`[data-fetch-models="${group}"], [data-test-model="${group}"]`).forEach(btn => {
            btn.disabled = busy;
        });
    },

    async fetchModels(group, options = {}) {
        if (this.probeBusy[group]) return;
        let payload;
        try { payload = this.buildProbePayload(group, false); }
        catch (error) {
            this.setProbeFeedback(group, 'error', error.message);
            return;
        }
        this.setProbeButtonsBusy(group, true);
        this.setProbeFeedback(group, 'info', '正在拉取模型列表…');
        try {
            const result = await API.listSettingsModels(payload);
            if (result.ok) {
                const models = Array.isArray(result.models) ? result.models : [];
                this.modelListsByGroup[group] = models;
                const effectiveBase = (payload.base_url || payload.fallback?.base_url || '').replace(/\/+$/, '');
                if (effectiveBase && models.length) {
                    this.modelListsByBaseUrl[effectiveBase] = models;
                }
                const inheritNote = result.inherited_from ? `（已继承 ${result.inherited_from} 服务地址）` : '';
                this.setProbeFeedback(
                    group,
                    models.length ? 'ok' : 'warning',
                    `${result.message}${inheritNote}（${result.latency_ms} ms）`
                );
                if (models.length && (options.openDropdown !== false)) {
                    this.openModelDropdown(group, '');
                }
            } else {
                this.setProbeFeedback(group, 'error', result.message || '获取模型列表失败');
            }
        } catch (error) {
            if (error.status === 401) this.openLogin();
            else this.setProbeFeedback(group, 'error', error.message || '获取模型列表失败');
        } finally {
            this.setProbeButtonsBusy(group, false);
        }
    },

    async testModel(group) {
        if (this.probeBusy[group]) return;
        let payload;
        try { payload = this.buildProbePayload(group, true); }
        catch (error) {
            this.setProbeFeedback(group, 'error', error.message);
            return;
        }
        this.setProbeButtonsBusy(group, true);
        this.setProbeFeedback(group, 'info', '正在发送最小探活请求测试模型连接…');
        try {
            const result = await API.testSettingsModel(payload);
            const inheritNote = result.inherited_from ? ` [继承自 ${result.inherited_from}]` : '';
            if (result.ok) {
                if (result.warning) {
                    this.setProbeFeedback(group, 'warning', `${result.message}${inheritNote} ⚠ ${result.warning}`);
                } else {
                    this.setProbeFeedback(group, 'ok', `${result.message}${inheritNote}`);
                }
            } else {
                this.setProbeFeedback(group, 'error', `${result.message || '测试失败'}${inheritNote}`);
            }
        } catch (error) {
            if (error.status === 401) this.openLogin();
            else this.setProbeFeedback(group, 'error', error.message || '模型连接测试失败');
        } finally {
            this.setProbeButtonsBusy(group, false);
        }
    },

    renderSecret(path, label, status) {
        status = status || { configured: false };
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
            if (!values[group]) values[group] = {};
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
                const oldValue = this.original[group.id]?.[field];
                const newValue = values[group.id]?.[field];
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
            if (window.DocTypeManager && typeof DocTypeManager.refresh === 'function') {
                DocTypeManager.refresh();
            }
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
            if (!rebasedValues[group]) rebasedValues[group] = {};
            Object.assign(rebasedValues[group], fields);
        });
        this.restoreDraft({ version: latest.version, values: rebasedValues, secrets: draft.secrets });
        this.conflictDraft = null;
        this.setDirty(true);
        lucide.createIcons();
    },

    restoreDraft(draft) {
        Object.entries(draft.values || {}).forEach(([group, fields]) => {
            Object.entries(fields || {}).forEach(([field, value]) => {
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
        this.THINKING_GROUPS.forEach(group => this.syncThinkingControlFromJson(group));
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
