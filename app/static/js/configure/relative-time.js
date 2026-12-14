// "Last synced" times: relative for the last week ("10 minutes ago"), the local date after that,
// and the exact local date and time on hover. Server-rendered UTC text stays if this doesn't run.
(() => {
    const WEEK = 7 * 24 * 60 * 60 * 1000;
    const relative = new Intl.RelativeTimeFormat(undefined, {numeric: 'auto'});
    const dateOnly = new Intl.DateTimeFormat(undefined, {day: 'numeric', month: 'short', year: 'numeric'});
    const exact = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'short'});
    const steps = [['day', 86400], ['hour', 3600], ['minute', 60]];

    function describe(when, now) {
        const elapsed = now - when;
        if (elapsed >= WEEK) return dateOnly.format(when);
        const seconds = Math.max(0, Math.round(elapsed / 1000));
        if (seconds < 60) return 'just now';
        for (const [unit, size] of steps) {
            if (seconds >= size) return relative.format(-Math.floor(seconds / size), unit);
        }
        return 'just now';
    }

    function update() {
        const now = Date.now();
        for (const element of document.querySelectorAll('time[data-relative-time]')) {
            const when = new Date(element.getAttribute('datetime'));
            if (Number.isNaN(when.getTime())) continue;
            element.textContent = describe(when.getTime(), now);
            element.title = exact.format(when);
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        update();
        setInterval(update, 60 * 1000);
    });
})();
