/**
 * 工具函数模块
 */

const Utils = {
    /**
     * 格式化文件大小
     */
    formatFileSize(bytes) {
        if (bytes === 0) return '0 B';
        const k = 1024;
        const sizes = ['B', 'KB', 'MB', 'GB'];
        const i = Math.floor(Math.log(bytes) / Math.log(k));
        return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
    },

    /**
     * 格式化日期时间
     */
    formatDateTime(dateStr) {
        if (!dateStr) return '--';
        const date = new Date(dateStr);
        const pad = n => String(n).padStart(2, '0');
        return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
    },

    /**
     * 格式化持续时间 (秒)
     */
    formatDuration(seconds) {
        if (seconds === null || seconds === undefined) return '--:--';
        const mins = Math.floor(seconds / 60);
        const secs = Math.floor(seconds % 60);
        return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
    },

    tokenUsageText(usage) {
        if (!usage) return '用量未采集';
        const actualCalls = Number(usage.actual_calls) || 0;
        const estimatedCalls = Number(usage.estimated_calls) || 0;
        if (!actualCalls && !estimatedCalls) return '无模型请求';
        const actualKnown = Number(usage.actual_total_known_calls) || 0;
        const estimatedKnown = Number(usage.estimated_total_known_calls) || 0;
        const actualTotal = Number(usage.actual?.total_tokens) || 0;
        const estimatedTotal = Number(usage.estimated?.total_tokens) || 0;
        const actual = !actualCalls ? '0 tokens' : actualKnown
            ? `${actualTotal.toLocaleString()} tokens${actualKnown < actualCalls ? `（已知 ${actualKnown}/${actualCalls} 次）` : ''}`
            : `服务端 usage ${actualCalls} 次（未返回总量）`;
        const estimated = !estimatedCalls ? '0 tokens' : estimatedKnown
            ? `${estimatedTotal.toLocaleString()} tokens${estimatedKnown < estimatedCalls ? `（已知 ${estimatedKnown}/${estimatedCalls} 次）` : ''}`
            : `本地估算 ${estimatedCalls} 次（总量不可用）`;
        return `实际 ${actual} · 估算 ${estimated}`;
    },

    tokenUsageHtml(usage) {
        const text = this.escapeHtml(this.tokenUsageText(usage));
        const categories = Object.entries(usage?.by_category || {}).map(([name, counts]) =>
            `${this.escapeHtml(name)}: 实际 ${Number(counts.actual_calls) || 0} 次 / 估算 ${Number(counts.estimated_calls) || 0} 次`,
        ).join('；');
        return `<div class="data-card-field token-usage-row"${categories ? ` title="${categories}"` : ''}>` +
            `<span class="data-card-field-label">Token:</span><span class="data-card-field-value">${text}</span></div>`;
    },

    /**
     * 计算两个时间之间的持续时间 (秒)
     */
    calcDuration(startTime, endTime) {
        if (!startTime || !endTime) return null;
        const start = new Date(startTime);
        const end = new Date(endTime);
        return (end - start) / 1000;
    },

    /**
     * 获取状态显示文本
     */
    getStatusText(progress) {
        const map = {
            queued: '排队中',
            parsing: '解析中',
            table_name_validating: 'AI校验表格名中',
            tableing: 'AI校验表格名中',
            chunking: '分块中',
            embedding: '向量化中',
            extracting: '提取中',
            analyzing: '分析中',
            complete: '已完成',
            parsing_failed: '解析失败',
            tableing_failed: 'AI校验表格名失败',
            chunking_failed: '分块失败',
            embedding_failed: '向量化失败',
            extracting_failed: '提取失败',
            analyzing_failed: '分析失败',
        };
        return map[progress] || progress;
    },

    /**
     * 获取状态 CSS 类名
     */
    getStatusClass(progress) {
        if (progress === 'complete') return 'status-complete';
        if (progress.endsWith('_failed')) return 'status-failed';
        if (progress === 'queued') return 'status-queued';
        return 'status-processing';
    },

    /**
     * 获取阶段进度百分比
     */
    getStageProgress(stage) {
        const map = {
            // 排队中还没真正开始，进度为 0（默认分支同值，写出来是为了与「未知状态」区分）
            queued: 0,
            parsing: 15,
            table_name_validating: 30,
            tableing: 30,
            chunking: 50,
            embedding: 70,
            extracting: 85,
            analyzing: 95,
            complete: 100,
        };
        // 处理失败状态
        const baseStage = stage.replace('_failed', '');
        return map[baseStage] || 0;
    },

    /**
     * 获取阶段显示文本
     */
    getStageText(stage) {
        const map = {
            parsing: '解析',
            table_name_validating: 'AI校验表格名',
            tableing: 'AI校验表格名',
            chunking: '分块',
            embedding: '向量化',
            extracting: '提取',
            analyzing: '分析',
        };
        return map[stage] || stage;
    },

    /**
     * 判断是否为处理中状态
     */
    isProcessing(progress) {
        return ['queued', 'parsing', 'table_name_validating', 'tableing', 'chunking', 'embedding', 'extracting', 'analyzing'].includes(progress);
    },

    /**
     * 判断是否为失败状态
     */
    isFailed(progress) {
        return progress && progress.endsWith('_failed');
    },

    /**
     * 获取失败状态对应的重试阶段
     */
    getRetryStage(progress) {
        const map = {
            parsing_failed: 'parsing',
            tableing_failed: 'tableing',
            chunking_failed: 'chunking',
            embedding_failed: 'embedding',
            extracting_failed: 'extracting',
            analyzing_failed: 'analyzing',
        };
        return map[progress];
    },

    /**
     * 防抖函数
     */
    debounce(fn, delay) {
        let timer = null;
        return function (...args) {
            clearTimeout(timer);
            timer = setTimeout(() => fn.apply(this, args), delay);
        };
    },

    /**
     * 生成唯一 ID
     */
    generateId() {
        return Date.now().toString(36) + Math.random().toString(36).substr(2);
    },

    /**
     * HTML 转义
     */
    escapeHtml(text) {
        // 文本与属性共用，单双引号必须编码，防止上传文件名/模型输出逃逸属性。
        return String(text ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        })[char]);
    },

    /**
     * 清理表格 HTML，只保留表格相关标签
     */
    sanitizeTableHtml(html) {
        if (!html) return '';
        const allowedTags = ['table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption', 'colgroup', 'col'];
        const tagPattern = /<\/?([a-zA-Z][a-zA-Z0-9]*)\b[^>]*>/g;
        return html.replace(tagPattern, (match, tagName) => {
            if (allowedTags.includes(tagName.toLowerCase())) {
                // 只保留标签本身，去掉属性中可能的危险内容，但保留 rowspan/colspan 等安全属性
                const isClosing = match.startsWith('</');
                if (isClosing) return `</${tagName.toLowerCase()}>`;
                const safeAttrs = [];
                const attrPattern = /\b(rowspan|colspan|scope)\s*=\s*"([^"]*)"/gi;
                let attrMatch;
                while ((attrMatch = attrPattern.exec(match)) !== null) {
                    safeAttrs.push(`${attrMatch[1].toLowerCase()}="${this.escapeHtml(attrMatch[2])}"`);
                }
                return `<${tagName.toLowerCase()}${safeAttrs.length ? ' ' + safeAttrs.join(' ') : ''}>`;
            }
            // 非白名单标签 → 转义
            return this.escapeHtml(match);
        });
    },

    /**
     * 解析器显示标签与样式类
     * 历史文件 parser=null 时归入「精准（MinerU）」
     */
    formatParserBadge(parser) {
        if (parser === 'pymupdf') {
            return { key: 'pymupdf', text: '快速', fullLabel: '快速解析（PyMuPDF）', className: 'parser-badge parser-fast' };
        }
        return { key: 'mineru', text: '精准', fullLabel: '精准解析（MinerU）', className: 'parser-badge parser-precise' };
    },
};

/**
 * Toast 通知管理
 */
const Toast = {
    container: null,

    init() {
        this.container = document.getElementById('toast-container');
    },

    show(message, type = 'info', duration = 3000) {
        const toast = document.createElement('div');
        toast.className = `toast toast-${type}`;
        toast.textContent = message;
        this.container.appendChild(toast);

        setTimeout(() => {
            toast.classList.add('removing');
            setTimeout(() => toast.remove(), 300);
        }, duration);
    },

    success(message) {
        this.show(message, 'success');
    },

    error(message) {
        this.show(message, 'error', 5000);
    },

    info(message) {
        this.show(message, 'info');
    },
};
