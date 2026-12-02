// Poster thumbnails for catalog rows the server could not fill (your lists, recommendations).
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
        const badges = row.querySelector('.catalog-badges-wrap');
        if (badges) badges.before(strip);
    }

    async function load(row) {
        const userId = window.currentUserId;
        if (!userId) return;
        const url = `/${encodeURIComponent(userId)}/catalog/anime/${encodeURIComponent(row.dataset.id)}.json?limit=${STRIP_SIZE * 2}&preview=1&audio=all`;
        try {
            const response = await fetch(url);
            if (!response.ok) return;
            const data = await response.json();
            const posters = [...new Set(((data && data.metas) || [])
                .map(meta => meta.poster)
                .filter(src => typeof src === 'string' && src.startsWith('https://')))]
                .slice(0, STRIP_SIZE);
            addStrip(row, posters);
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
        if (source === 'search' || source === 'discovery' || row.querySelector('.as-catalog-strip')) return;
        observer.observe(row);
    });
});
