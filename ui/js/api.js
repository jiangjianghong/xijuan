/**
 * API 封装模块
 */

const REQUEST_TIMEOUT_MS = 15000;
const UPLOAD_TIMEOUT_MS = 120000;
const REQUEST_TIMEOUT_MESSAGE = '请求超时，请检查网络后重试';
const UPLOAD_TIMEOUT_MESSAGE = '上传超时，请检查网络后重试';

/** 判断 URL 是否为 SSE 长流接口，禁止对其套用普通 15s 默认超时。 */
function isSseRequestUrl(url) {
    const target = String(url || '');
    return /\/agent\/stream(?:[?#]|$)/.test(target)
        || /\/log\/stream(?:[?#]|$)/.test(target)
        || /[?&](?:stream=true|mode=stream)(?:[&#]|$)/.test(target);
}

/** 构造兼容旧浏览器内核的超时 + 外部取消组合 signal，并在 finally 调用 cleanup。 */
function createTimeoutSignal(timeoutMs, externalSignal) {
    const ms = Number(timeoutMs);
    const useTimeout = Number.isFinite(ms) && ms > 0;
    if (typeof AbortController !== 'function') {
        return {
            signal: externalSignal,
            didTimeout: () => false,
            cleanup: () => {},
        };
    }

    const controller = new AbortController();
    let timedOut = false;
    let timer = null;

    const onExternalAbort = () => {
        controller.abort(externalSignal ? externalSignal.reason : undefined);
    };

    if (externalSignal) {
        if (externalSignal.aborted) {
            onExternalAbort();
        } else if (typeof externalSignal.addEventListener === 'function') {
            externalSignal.addEventListener('abort', onExternalAbort, { once: true });
        }
    }

    if (useTimeout && !controller.signal.aborted) {
        timer = setTimeout(() => {
            timedOut = true;
            const timeoutError = typeof DOMException === 'function'
                ? new DOMException(REQUEST_TIMEOUT_MESSAGE, 'TimeoutError')
                : Object.assign(new Error(REQUEST_TIMEOUT_MESSAGE), { name: 'TimeoutError' });
            controller.abort(timeoutError);
        }, ms);
    }

    return {
        signal: controller.signal,
        didTimeout: () => timedOut,
        cleanup: () => {
            if (timer !== null) {
                clearTimeout(timer);
                timer = null;
            }
            if (externalSignal && typeof externalSignal.removeEventListener === 'function') {
                externalSignal.removeEventListener('abort', onExternalAbort);
            }
        },
    };
}

const API = {
    baseUrl: '',
    REQUEST_TIMEOUT_MS,
    UPLOAD_TIMEOUT_MS,
    createTimeoutSignal,

    /**
     * 当前选中的文档类型 ID（持久化在 localStorage）
     */
    getCurrentTypeId() {
        return localStorage.getItem('currentTypeId') || 'default';
    },

    setCurrentTypeId(typeId) {
        localStorage.setItem('currentTypeId', typeId || 'default');
        // 入参清单按类型隔离，切类型后缓存必须作废，否则 P 按钮和调试输入框
        // 会继续显示上一个类型的参数
        if (typeof TypeParams !== 'undefined') TypeParams.invalidate();
    },

    /**
     * 当前选中的项目 ID（持久化在 localStorage）。
     * '__ungrouped__' = 未分组（含 default 与所有未归类类型），为默认落地值。
     */
    getCurrentProjectId() {
        return localStorage.getItem('currentProjectId') || '__ungrouped__';
    },

    setCurrentProjectId(projectId) {
        localStorage.setItem('currentProjectId', projectId || '__ungrouped__');
    },

    /**
     * 通用请求方法
     */
    async request(url, options = {}) {
        const {
            timeoutMs,
            signal: externalSignal,
            headers: optionHeaders,
            ...fetchOptions
        } = options;
        const resolvedTimeoutMs = timeoutMs !== undefined
            ? timeoutMs
            : (isSseRequestUrl(url) ? 0 : REQUEST_TIMEOUT_MS);
        const timeout = createTimeoutSignal(resolvedTimeoutMs, externalSignal);

        try {
            const reqInit = {
                ...fetchOptions,
                headers: {
                    'Content-Type': 'application/json',
                    ...optionHeaders,
                },
            };
            if (timeout.signal !== undefined) reqInit.signal = timeout.signal;
            const response = await fetch(this.baseUrl + url, reqInit);

            if (!response.ok) {
                const error = await response.json().catch(() => ({}));
                const requestError = new Error(this._formatError(error.detail) || `请求失败: ${response.status}`);
                requestError.status = response.status;
                requestError.detail = error.detail;
                throw requestError;
            }

            return await response.json();
        } catch (error) {
            if (timeout.didTimeout() || (error && error.name === 'TimeoutError')) {
                const timeoutError = new Error(REQUEST_TIMEOUT_MESSAGE);
                timeoutError.name = 'TimeoutError';
                timeoutError.isTimeout = true;
                throw timeoutError;
            }
            throw error;
        } finally {
            timeout.cleanup();
        }
    },

    // ─── 系统运行时设置 ───

    async settingsLogin(password, username) {
        const result = await this.request('/auth/login', {
            method: 'POST',
            body: JSON.stringify({ username, password }),
        });
        return result.data;
    },

    async getSettingsSession() {
        const result = await this.request('/auth/session');
        return result.data;
    },

    async getRuntimeSettings() {
        const result = await this.request('/settings/config');
        return result.data;
    },

    /** 获取当前 worker 的并发运行时只读快照。window ∈ 60s/5m/30m，决定 history 的时间窗。 */
    async getRuntimeConcurrency(window, options = {}) {
        const query = window ? `?window=${encodeURIComponent(window)}` : '';
        const result = await this.request(`/runtime/concurrency${query}`, options);
        return result.data;
    },

    async updateRuntimeSettings(payload) {
        const result = await this.request('/settings/config', {
            method: 'PATCH',
            body: JSON.stringify(payload),
        });
        return result.data;
    },

    async listSettingsModels(payload) {
        const result = await this.request('/settings/models/list', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
        return result.data;
    },

    async testSettingsModel(payload) {
        const result = await this.request('/settings/models/test', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
        return result.data;
    },

    async settingsLogout() {
        const result = await this.request('/auth/logout', { method: 'POST' });
        return result.data;
    },

    /**
     * 归一化后端错误 detail。FastAPI 校验错误（422）的 detail 是数组
     * [{loc, msg, type}, ...]，直接拼进 Error 会变成 [object Object]。
     * 这里提取为可读文本；字符串 detail（业务 HTTPException）原样返回。
     */
    _formatError(detail) {
        if (!detail) return '';
        if (typeof detail === 'string') return detail;
        if (Array.isArray(detail)) {
            return detail
                .map(e => {
                    const loc = Array.isArray(e.loc) ? e.loc.filter(x => x !== 'body').join('.') : '';
                    const msg = e && e.msg ? e.msg : JSON.stringify(e);
                    return loc ? `${loc}: ${msg}` : msg;
                })
                .join('；');
        }
        return typeof detail === 'object' ? JSON.stringify(detail) : String(detail);
    },

    /**
     * 上传文件 (流式)
     */
    uploadFileStream(file, onEvent, typeId, params, parser) {
        return new Promise((resolve, reject) => {
            const formData = new FormData();
            formData.append('file', file);
            // 入参走 form 而非 query：值可能是长中文说明，且不必 URL 编码
            if (params && Object.keys(params).length > 0) {
                formData.append('params', JSON.stringify(params));
            }

            const tid = encodeURIComponent(typeId || this.getCurrentTypeId());
            const parserQuery = parser ? `&parser=${encodeURIComponent(parser)}` : '';
            fetch(`${this.baseUrl}/file/parse?mode=stream&type_id=${tid}${parserQuery}`, {
                method: 'POST',
                body: formData,
            }).then(response => {
                if (!response.ok) {
                    response.json().then(data => {
                        reject(new Error(data.detail || `上传失败: ${response.status}`));
                    }).catch(() => {
                        reject(new Error(`上传失败: ${response.status}`));
                    });
                    return;
                }

                const reader = response.body.getReader();
                const decoder = new TextDecoder();
                let buffer = '';

                function read() {
                    reader.read().then(({ done, value }) => {
                        if (done) {
                            resolve();
                            return;
                        }

                        buffer += decoder.decode(value, { stream: true });
                        const lines = buffer.split('\n');
                        buffer = lines.pop() || '';

                        for (const line of lines) {
                            if (line.startsWith('data: ')) {
                                try {
                                    const data = JSON.parse(line.slice(6));
                                    onEvent(data);
                                } catch (e) {
                                    console.warn('SSE parse error:', e);
                                }
                            }
                        }

                        read();
                    }).catch(reject);
                }

                read();
            }).catch(reject);
        });
    },

    /**
     * 上传文件 (异步)
     */
    uploadFileAsync(file, typeId, onProgress, params, parser) {
        return new Promise((resolve, reject) => {
            const formData = new FormData();
            formData.append('file', file);
            // 入参走 form 而非 query：值可能是长中文说明，且不必 URL 编码
            if (params && Object.keys(params).length > 0) {
                formData.append('params', JSON.stringify(params));
            }
            const tid = encodeURIComponent(typeId || this.getCurrentTypeId());
            const parserQuery = parser ? `&parser=${encodeURIComponent(parser)}` : '';
            const xhr = new XMLHttpRequest();
            xhr.open('POST', `${this.baseUrl}/file/parse?mode=async&type_id=${tid}${parserQuery}`);
            xhr.timeout = UPLOAD_TIMEOUT_MS;
            xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');

            xhr.upload.onprogress = event => {
                if (typeof onProgress !== 'function') return;
                onProgress(event.lengthComputable && event.total > 0
                    ? event.loaded / event.total * 100
                    : null);
            };

            xhr.onload = () => {
                if (xhr.status === 401 && typeof Auth !== 'undefined') Auth.lock();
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

                reject(new Error(this._formatError(payload.detail) || `上传失败: ${xhr.status}`));
            };
            xhr.onerror = () => reject(new Error('上传失败: 网络连接异常'));
            xhr.ontimeout = () => {
                const err = new Error(UPLOAD_TIMEOUT_MESSAGE);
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

    /**
     * 获取文件列表
     */
    async getFileList(page = 1, pageSize = 20, status = '', typeId) {
        const params = new URLSearchParams({ page, page_size: pageSize });
        if (status) params.append('status', status);
        const tid = typeId !== undefined ? typeId : this.getCurrentTypeId();
        if (tid) params.append('type_id', tid);
        const result = await this.request(`/file/list?${params}`);
        return result.data;
    },

    /**
     * 获取文件状态
     */
    async getFileStatus(fileId, options = {}) {
        const result = await this.request(`/file/${fileId}/status`, options);
        return result.data;
    },

    /**
     * 查询处理中队列。typeId 省略/为空 = 全部类型；否则只查该类型。
     * 返回数组：[{file_id, file_name, progress, type_id, type_name, project_id, create_time}]
     */
    async getProcessing(typeId, options = {}) {
        const params = new URLSearchParams();
        if (typeId) params.append('type_id', typeId);
        const qs = params.toString();
        const result = await this.request(`/file/processing${qs ? '?' + qs : ''}`, options);
        return result.data || [];
    },

    /**
     * 获取处理统计（不受当前项目/文档类型选择影响）。
     * range 为时间窗口枚举（all / 1h / 24h / today / yesterday / 3d / 7d / 30d / 90d / 365d），
     * **作用于整页全部指标**，不只是趋势图。
     */
    async getFileStats(range = '30d') {
        const result = await this.request(`/file/stats?range=${encodeURIComponent(range)}`);
        return result.data;
    },

    /**
     * 获取文件详情
     */
    async getFileDetail(fileId) {
        const result = await this.request(`/file/${fileId}/detail`);
        return result.data;
    },

    /**
     * 获取文件表格
     */
    async getFileTables(fileId) {
        const result = await this.request(`/file/${fileId}/tables`);
        return result.data;
    },

    /**
     * 获取提取结果
     */
    async getExtractionResults(fileId) {
        const result = await this.request(`/file/${fileId}/extraction`);
        return result.data;
    },

    /**
     * 获取分析结果
     */
    async getAnalysisResults(fileId) {
        const result = await this.request(`/file/${fileId}/analysis`);
        return result.data;
    },

    /**
     * 获取文件大纲(章节列表,含正文切片)
     */
    async getFileOutline(fileId) {
        const result = await this.request(`/file/${fileId}/outline`);
        return result.data;
    },

    /**
     * 删除单个文件
     */
    async deleteFile(fileId) {
        return this.request(`/file/${fileId}`, { method: 'DELETE' });
    },

    /**
     * 批量删除文件
     */
    async batchDeleteFiles(fileIds) {
        const result = await this.request('/file/batch', {
            method: 'DELETE',
            body: JSON.stringify({ file_ids: fileIds }),
        });
        return result.data;
    },

    /**
     * 重试处理 (流式)
     */
    retryFileStream(fileId, stage, onEvent, parser) {
        return new Promise((resolve, reject) => {
            const parserQuery = parser ? `&parser=${encodeURIComponent(parser)}` : '';
            fetch(`${this.baseUrl}/file/${fileId}/retry/${stage}?mode=stream${parserQuery}`, {
                method: 'POST',
            }).then(response => {
                if (!response.ok) {
                    response.json().then(data => {
                        reject(new Error(data.detail || `重试失败: ${response.status}`));
                    }).catch(() => {
                        reject(new Error(`重试失败: ${response.status}`));
                    });
                    return;
                }

                const reader = response.body.getReader();
                const decoder = new TextDecoder();
                let buffer = '';

                function read() {
                    reader.read().then(({ done, value }) => {
                        if (done) {
                            resolve();
                            return;
                        }

                        buffer += decoder.decode(value, { stream: true });
                        const lines = buffer.split('\n');
                        buffer = lines.pop() || '';

                        for (const line of lines) {
                            if (line.startsWith('data: ')) {
                                try {
                                    const data = JSON.parse(line.slice(6));
                                    onEvent(data);
                                } catch (e) {
                                    console.warn('SSE parse error:', e);
                                }
                            }
                        }

                        read();
                    }).catch(reject);
                }

                read();
            }).catch(reject);
        });
    },

    /**
     * 重试处理 (异步)
     */
    async retryFileAsync(fileId, stage, parser) {
        const parserQuery = parser ? `&parser=${encodeURIComponent(parser)}` : '';
        return this.request(`/file/${fileId}/retry/${stage}?mode=async${parserQuery}`, {
            method: 'POST',
        });
    },

    // ─── 字段提取配置 ───

    /**
     * 获取字段提取配置列表
     */
    async getExtractionFields(typeId) {
        const tid = typeId !== undefined ? typeId : this.getCurrentTypeId();
        const params = tid ? `?type_id=${encodeURIComponent(tid)}` : '';
        const result = await this.request(`/extraction/fields${params}`);
        return result.data;
    },

    async getExtractionFieldVersion(fieldId, version) {
        const result = await this.request(
            `/extraction/fields/${encodeURIComponent(fieldId)}/versions/${version}`,
        );
        return result.data;
    },

    async getExtractionFieldVersions(fieldId) {
        const result = await this.request(`/extraction/fields/${encodeURIComponent(fieldId)}/versions`);
        return result.data;
    },

    async setExtractionFieldDefaultVersion(fieldId, version) {
        return this.request(`/extraction/fields/${encodeURIComponent(fieldId)}/default-version`, {
            method: 'PUT', body: JSON.stringify({ version }),
        });
    },

    async renameExtractionFieldVersion(fieldId, version, name) {
        return this.request(`/extraction/fields/${encodeURIComponent(fieldId)}/versions/${version}/name`, {
            method: 'PATCH', body: JSON.stringify({ name }),
        });
    },

    async deleteExtractionFieldVersion(fieldId, version) {
        return this.request(`/extraction/fields/${encodeURIComponent(fieldId)}/versions/${version}`, { method: 'DELETE' });
    },

    /**
     * 文档类型入参：列出该类型的入参定义
     */
    async listTypeParams(typeId) {
        const tid = typeId !== undefined ? typeId : this.getCurrentTypeId();
        const result = await this.request(`/doctype/${encodeURIComponent(tid)}/params`);
        return result.data;
    },

    /**
     * 文档类型入参：按 param_key 新增或更新
     */
    async upsertTypeParam(payload, typeId) {
        const tid = typeId !== undefined ? typeId : this.getCurrentTypeId();
        return this.request(`/doctype/${encodeURIComponent(tid)}/params`, {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    },

    /**
     * 文档类型入参：删除；仍被字段/规则引用时后端返回 409
     */
    async deleteTypeParam(paramKey, force, typeId) {
        const tid = typeId !== undefined ? typeId : this.getCurrentTypeId();
        const qs = force ? '?force=true' : '';
        return this.request(
            `/doctype/${encodeURIComponent(tid)}/params/${encodeURIComponent(paramKey)}${qs}`,
            { method: 'DELETE' },
        );
    },

    /**
     * 配置版本探针：只回 count + MAX(updated_at)，供配置页轮询判断他人是否改过配置
     */
    async getConfigVersion(typeId, options = {}) {
        const tid = typeId !== undefined ? typeId : this.getCurrentTypeId();
        const result = await this.request(`/doctype/${encodeURIComponent(tid)}/config_version`, options);
        return result.data;
    },

    /**
     * 新增/更新字段提取配置（自动注入当前 type_id）
     */
    async saveExtractionField(data) {
        const payload = { type_id: this.getCurrentTypeId(), ...data };
        return this.request('/extraction/fields', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    },

    /**
     * 删除字段提取配置
     */
    async deleteExtractionField(id, force) {
        const qs = force ? '?force=true' : '';
        return this.request(`/extraction/fields/${id}${qs}`, { method: 'DELETE' });
    },

    /**
     * 检查 field_id 是否存在
     */
    async checkExtractionField(id) {
        const result = await this.request(`/extraction/fields/${id}/check`);
        return result.data;
    },

    // ─── 逻辑分析配置 ───

    /**
     * 获取逻辑分析配置列表
     */
    async getAnalysisRules(typeId) {
        const tid = typeId !== undefined ? typeId : this.getCurrentTypeId();
        const params = tid ? `?type_id=${encodeURIComponent(tid)}` : '';
        const result = await this.request(`/analysis/rules${params}`);
        return result.data;
    },

    async getAnalysisRuleVersion(ruleId, version) {
        const result = await this.request(
            `/analysis/rules/${encodeURIComponent(ruleId)}/versions/${version}`,
        );
        return result.data;
    },

    async getAnalysisRuleVersions(ruleId) {
        const result = await this.request(`/analysis/rules/${encodeURIComponent(ruleId)}/versions`);
        return result.data;
    },

    async setAnalysisRuleDefaultVersion(ruleId, version) {
        return this.request(`/analysis/rules/${encodeURIComponent(ruleId)}/default-version`, {
            method: 'PUT', body: JSON.stringify({ version }),
        });
    },

    async renameAnalysisRuleVersion(ruleId, version, name) {
        return this.request(`/analysis/rules/${encodeURIComponent(ruleId)}/versions/${version}/name`, {
            method: 'PATCH', body: JSON.stringify({ name }),
        });
    },

    async deleteAnalysisRuleVersion(ruleId, version) {
        return this.request(`/analysis/rules/${encodeURIComponent(ruleId)}/versions/${version}`, { method: 'DELETE' });
    },

    /**
     * 新增/更新逻辑分析配置（自动注入当前 type_id）
     */
    async saveAnalysisRule(data) {
        const payload = { type_id: this.getCurrentTypeId(), ...data };
        return this.request('/analysis/rules', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
    },

    /**
     * 删除逻辑分析配置
     */
    async deleteAnalysisRule(id) {
        return this.request(`/analysis/rules/${id}`, { method: 'DELETE' });
    },

    /**
     * 检查 rule_id 是否存在
     */
    async checkAnalysisRule(id) {
        const result = await this.request(`/analysis/rules/${id}/check`);
        return result.data;
    },

    // ─── 调试相关 ───

    /**
     * 获取已完成文件列表（用于调试面板文件选择器）
     */
    async getCompletedFiles() {
        const tid = this.getCurrentTypeId();
        const tidParam = tid ? `&type_id=${encodeURIComponent(tid)}` : '';
        const result = await this.request(`/file/list?page=1&page_size=100&status=complete${tidParam}`);
        return result.data;
    },

    // ─── 文档类型 ───

    /**
     * 获取文档类型列表
     */
    async getDocTypes() {
        const result = await this.request('/doctype/list');
        return result.data;
    },

    /**
     * 文档类型列表（带搜索/筛选/分页）。
     * 传 page+pageSize → 返回 {items,total}；否则返回数组。
     */
    async listDocTypes(params = {}) {
        const qs = new URLSearchParams();
        if (params.q) qs.set('q', params.q);
        if (params.scope && params.scope !== 'all') qs.set('scope', params.scope);
        if (params.projectId) qs.set('project_id', params.projectId);
        if (params.page) qs.set('page', params.page);
        if (params.pageSize) qs.set('page_size', params.pageSize);
        if (params.sort) qs.set('sort', params.sort);
        const query = qs.toString();
        const result = await this.request('/doctype/list' + (query ? `?${query}` : ''));
        return result.data;
    },

    async promoteType(typeId) {
        return this.request(`/doctype/${encodeURIComponent(typeId)}/promote`, { method: 'POST' });
    },

    async demoteType(typeId) {
        return this.request(`/doctype/${encodeURIComponent(typeId)}/demote`, { method: 'POST' });
    },

    async batchDeleteTypes(typeIds, force = false) {
        const result = await this.request('/doctype/batch_delete', {
            method: 'POST',
            body: JSON.stringify({ type_ids: typeIds, force }),
        });
        return result.data;
    },

    // ─── 项目：对「模板 + 其血缘下游」分类 ───

    async getProjects() {
        const result = await this.request('/doctype/projects');
        return result.data;
    },

    async saveProject(data) {
        return this.request('/doctype/projects', {
            method: 'POST',
            body: JSON.stringify(data),
        });
    },

    async deleteProject(projectId) {
        return this.request(`/doctype/projects/${encodeURIComponent(projectId)}`, { method: 'DELETE' });
    },

    /**
     * 批量把类型归入项目（projectId 传 null 表示移出/未分组）。
     * 服务端会级联到每个类型的血缘下游，返回 {requested, affected, project_id}。
     */
    async batchAssignProject(typeIds, projectId) {
        const result = await this.request('/doctype/batch_assign_project', {
            method: 'POST',
            body: JSON.stringify({ type_ids: typeIds, project_id: projectId ?? null }),
        });
        return result.data;
    },

    /**
     * 新增/更新文档类型
     */
    async saveDocType(data) {
        return this.request('/doctype', {
            method: 'POST',
            body: JSON.stringify(data),
        });
    },

    async updateDocType(typeId, data) {
        const result = await this.request(`/doctype/${encodeURIComponent(typeId)}`, {
            method: 'PUT',
            body: JSON.stringify(data),
        });
        return result.data;
    },

    /**
     * 删除文档类型
     */
    async deleteDocType(typeId, force = false) {
        const url = `/doctype/${encodeURIComponent(typeId)}${force ? '?force=true' : ''}`;
        return this.request(url, { method: 'DELETE' });
    },

    /**
     * 从源类型复制字段/规则到目标类型
     */
    async copyConfigs(targetTypeId, payload) {
        const result = await this.request(`/doctype/${encodeURIComponent(targetTypeId)}/copy_from`, {
            method: 'POST',
            body: JSON.stringify(payload),
        });
        return result.data;
    },

    /**
     * 导出某类型的字段+规则为 JSON 载荷
     */
    async exportDocType(typeId) {
        const result = await this.request(`/doctype/${encodeURIComponent(typeId)}/export`);
        return result.data;
    },

    /**
     * 从 JSON 载荷导入字段+规则
     */
    async importDocType(payload, options = {}) {
        const body = {
            payload,
            target_type_id: options.targetTypeId || null,
            create_type_if_missing: options.createTypeIfMissing !== false,
            on_conflict: options.onConflict || 'rename',
        };
        const result = await this.request('/doctype/import', {
            method: 'POST',
            body: JSON.stringify(body),
        });
        return result.data;
    },

    /**
     * 流式测试字段提取（SSE）
     */
    testFieldStream(payload, onEvent) {
        return new Promise((resolve, reject) => {
            fetch(`${this.baseUrl}/extraction/test/stream`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            }).then(response => {
                if (!response.ok) {
                    response.json().then(data => {
                        reject(new Error(data.detail || `测试失败: ${response.status}`));
                    }).catch(() => {
                        reject(new Error(`测试失败: ${response.status}`));
                    });
                    return;
                }

                const reader = response.body.getReader();
                const decoder = new TextDecoder();
                let buffer = '';
                let currentEvent = null;

                function read() {
                    reader.read().then(({ done, value }) => {
                        if (done) {
                            resolve();
                            return;
                        }

                        buffer += decoder.decode(value, { stream: true });
                        const lines = buffer.split('\n');
                        buffer = lines.pop() || '';

                        for (const line of lines) {
                            if (line.startsWith('event: ')) {
                                currentEvent = line.slice(7).trim();
                            } else if (line.startsWith('data: ')) {
                                try {
                                    const data = JSON.parse(line.slice(6));
                                    onEvent({ event: currentEvent || 'message', data });
                                } catch (e) {
                                    console.warn('SSE parse error:', e);
                                }
                                currentEvent = null;
                            }
                        }

                        read();
                    }).catch(reject);
                }

                read();
            }).catch(reject);
        });
    },

    /**
     * 流式测试规则分析（SSE）
     */
    testRuleStream(payload, onEvent) {
        return new Promise((resolve, reject) => {
            fetch(`${this.baseUrl}/analysis/test/stream`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            }).then(response => {
                if (!response.ok) {
                    response.json().then(data => {
                        reject(new Error(data.detail || `测试失败: ${response.status}`));
                    }).catch(() => {
                        reject(new Error(`测试失败: ${response.status}`));
                    });
                    return;
                }

                const reader = response.body.getReader();
                const decoder = new TextDecoder();
                let buffer = '';
                let currentEvent = null;

                function read() {
                    reader.read().then(({ done, value }) => {
                        if (done) {
                            resolve();
                            return;
                        }

                        buffer += decoder.decode(value, { stream: true });
                        const lines = buffer.split('\n');
                        buffer = lines.pop() || '';

                        for (const line of lines) {
                            if (line.startsWith('event: ')) {
                                currentEvent = line.slice(7).trim();
                            } else if (line.startsWith('data: ')) {
                                try {
                                    const data = JSON.parse(line.slice(6));
                                    onEvent({ event: currentEvent || 'message', data });
                                } catch (e) {
                                    console.warn('SSE parse error:', e);
                                }
                                currentEvent = null;
                            }
                        }

                        read();
                    }).catch(reject);
                }

                read();
            }).catch(reject);
        });
    },
};
