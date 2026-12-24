/**
 * 队列上传描边进度。
 * 通过轮廓路径采样生成一条真实子路径，避免 stroke-dasharray 周期产生重复线段。
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) root.QueueProgress = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    const MAX_SAMPLE_CACHE_SIZE = 64;
    const PROGRESS_EPSILON = 0.001;
    // 以 SVG path 字符串 d 为键做全局缓存，避免节点重建或大量同尺寸卡片重复采样
    const sampleCache = new Map();
    const pathStateCache = new WeakMap();

    function getPathKey(guide) {
        if (!guide || typeof guide.getAttribute !== 'function') return '';
        const d = guide.getAttribute('d');
        return typeof d === 'string' ? d.trim() : '';
    }

    function buildPathData(samples, progress) {
        if (!Array.isArray(samples) || samples.length < 2) return '';
        const clamped = Math.min(Math.max(Number(progress) || 0, 0), 1);
        if (clamped === 0) return '';

        const endIndex = Math.max(1, Math.round(clamped * (samples.length - 1)));
        return samples.slice(0, endIndex + 1).map((point, index) => {
            const x = Number(point.x.toFixed ? point.x.toFixed(2) : point.x);
            const y = Number(point.y.toFixed ? point.y.toFixed(2) : point.y);
            return `${index === 0 ? 'M' : 'L'}${x} ${y}`;
        }).join(' ');
    }

    function sampleGuide(guide, count = 400) {
        const dKey = getPathKey(guide);
        const cacheKey = dKey ? `${count}:${dKey}` : '';
        if (cacheKey && sampleCache.has(cacheKey)) {
            const cached = sampleCache.get(cacheKey);
            // 简单 LRU：命中后移到队尾，防止常用尺寸被异常尺寸挤出
            sampleCache.delete(cacheKey);
            sampleCache.set(cacheKey, cached);
            return cached;
        }
        const length = guide.getTotalLength();
        if (!Number.isFinite(length) || length <= 0) return [];
        const samples = Array.from({ length: count + 1 }, (_, index) => {
            return guide.getPointAtLength(length * index / count);
        });
        if (cacheKey) {
            if (sampleCache.size >= MAX_SAMPLE_CACHE_SIZE) {
                const oldestKey = sampleCache.keys().next().value;
                if (oldestKey !== undefined) sampleCache.delete(oldestKey);
            }
            sampleCache.set(cacheKey, samples);
        }
        return samples;
    }

    function setIndeterminateClass(card, active) {
        if (!card || !card.classList) return;
        const has = typeof card.classList.contains === 'function'
            ? card.classList.contains('is-upload-indeterminate')
            : null;
        if (active) {
            if (has !== true) card.classList.add('is-upload-indeterminate');
        } else if (has !== false) {
            card.classList.remove('is-upload-indeterminate');
        }
    }

    function updateCard(card, percent) {
        if (!card) return;
        const progressPath = card.querySelector('[data-upload-progress-path]');
        const guide = card.querySelector('[data-upload-progress-guide]');
        const percentLabel = card.querySelector('[data-upload-percent]');
        if (!progressPath || !guide) return;

        const dKey = getPathKey(guide);
        const prev = pathStateCache.get(progressPath);

        if (percent == null || !Number.isFinite(Number(percent))) {
            setIndeterminateClass(card, true);
            if (!prev || !prev.indeterminate || prev.dKey !== dKey) {
                progressPath.setAttribute('d', buildPathData(sampleGuide(guide), 0.22));
                pathStateCache.set(progressPath, { dKey, indeterminate: true, ratio: 0.22 });
            }
            if (percentLabel && percentLabel.textContent !== '上传中') {
                percentLabel.textContent = '上传中';
            }
            return;
        }

        setIndeterminateClass(card, false);
        const normalized = Math.min(Math.max(Number(percent), 0), 100);
        const ratio = normalized / 100;
        const unchanged = prev
            && !prev.indeterminate
            && prev.dKey === dKey
            && Math.abs(ratio - prev.ratio) < PROGRESS_EPSILON
            && (ratio === prev.ratio || (ratio !== 0 && ratio !== 1));
        if (!unchanged) {
            progressPath.setAttribute('d', buildPathData(sampleGuide(guide), ratio));
            pathStateCache.set(progressPath, { dKey, indeterminate: false, ratio });
        }
        const nextLabel = `上传中 ${Math.round(normalized)}%`;
        if (percentLabel && percentLabel.textContent !== nextLabel) {
            percentLabel.textContent = nextLabel;
        }
    }

    return { buildPathData, updateCard };
});
