// Poster thumbnails for Search, your lists and recommendations.
// Discover rows arrive with posters already; the rest load their first few items lazily,
// through the same preview endpoint the row settings use, once the row scrolls into view.
document.addEventListener('DOMContentLoaded', () => {
    const list = document.getElementById('drag-drop-catalog-list');
    if (!list || !('IntersectionObserver' in window)) return;

    const STRIP_SIZE = 4;
    const MAX_PARALLEL = 3;
    const queue = [];
    let running = 0;

    function addStrip(row, posters) {
        if (!posters.length || row.querySelector('.as-catalog-strip')) return;
        const strip = document.createElement('div');
        strip.className = 'as-catalog-strip';
        strip.setAttribute('aria-hidden', 'true');
        posters.forEach(src => {
            const img = document.createElement('img');
            Object.assign(img, {src, alt: '', loading: 'lazy', width: 30, height: 42, referrerPolicy: 'no-referrer'});
            strip.appendChild(img);
        });
        row.querySelector('.catalog-content-col')?.append(strip);
    }

    async function load(row) {
        try {
            let posters;
            if (row.dataset.source === 'search') {
                const items = await window.fetchDefaultSearchPreview();
                posters = items.filter(item => !item.is_sample_fallback).map(item => item.cover);
            } else {
                const userId = window.currentUserId;
                if (!userId) return;
                const url = `/${encodeURIComponent(userId)}/catalog/anime/${encodeURIComponent(row.dataset.id)}.json?limit=${STRIP_SIZE * 2}&preview=1&audio=all`;
                const response = await fetch(url);
                if (!response.ok) return;
                const data = await response.json();
                posters = (data.metas || []).map(meta => meta.poster);
            }
            const unique = [...new Set(posters.filter(src => typeof src === 'string' && src.startsWith('https://')))];
            addStrip(row, unique.slice(0, STRIP_SIZE));
        } catch {
            // Decorative only; a failed row simply stays without posters.
        }
    }

    function pump() {
        while (running < MAX_PARALLEL && queue.length) {
            const row = queue.shift();
            running += 1;
            load(row).finally(() => { running -= 1; pump(); });
        }
    }

    const observer = new IntersectionObserver(entries => {
        entries.forEach(entry => {
            if (!entry.isIntersecting) return;
            observer.unobserve(entry.target);
            queue.push(entry.target);
        });
        pump();
    }, {rootMargin: '200px'});

    list.querySelectorAll('.catalog-order-item').forEach(row => {
        const source = row.dataset.source;
        if (source === 'discovery' || row.querySelector('.as-catalog-strip')) return;
        observer.observe(row);
    });
});
