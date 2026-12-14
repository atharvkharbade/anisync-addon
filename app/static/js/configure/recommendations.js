document.addEventListener('DOMContentLoaded', () => {
    for (const input of document.querySelectorAll('#rec_item_slots, #rec_theme_rows, #tracking_events_threshold')) {
        const stepper = input.closest('.as-stepper');
        if (!stepper) continue;
        const decrease = stepper.querySelector('[data-rec-step="-1"]');
        const increase = stepper.querySelector('[data-rec-step="1"]');
        const stepSize = Math.max(1, Number(stepper.dataset.stepSize) || 1);
        const syncStepper = () => {
            const locked = input.disabled || input.readOnly;
            const min = Number(input.min);
            const max = Number(input.max);
            const val = input.valueAsNumber;
            decrease.disabled = locked || (!Number.isNaN(min) && val <= min);
            increase.disabled = locked || (!Number.isNaN(max) && val >= max);
        };

        stepper.addEventListener('click', event => {
            const dir = Number(event.target.closest('[data-rec-step]')?.dataset.recStep);
            if (!dir || input.disabled || input.readOnly) return;
            if (stepSize === 1) {
                if (dir > 0) input.stepUp();
                else input.stepDown();
            } else {
                const min = Number(input.min);
                const max = Number(input.max);
                const cur = Number.isFinite(input.valueAsNumber) ? input.valueAsNumber : (Number(input.defaultValue) || min || 0);
                let next = dir > 0
                    ? (Math.floor(cur / stepSize) + 1) * stepSize
                    : (Math.ceil(cur / stepSize) - 1) * stepSize;
                if (Number.isFinite(min)) next = Math.max(min, next);
                if (Number.isFinite(max)) next = Math.min(max, next);
                input.value = String(next);
            }
            input.dispatchEvent(new Event('input', {bubbles: true}));
        });
        input.addEventListener('input', syncStepper);
        input.addEventListener('change', syncStepper);
        syncStepper();
    }

    const enableRecs = document.getElementById('enable_recommendations');

    function bindCountedRows({inputId, rowAttr, dataKey, fallbackCount, toggleId, legacyId}) {
        const input = document.getElementById(inputId);
        if (!input) return;
        const rows = [...document.querySelectorAll(`[${rowAttr}]`)];
        const toggle = toggleId ? document.getElementById(toggleId) : null;
        const legacyRow = legacyId ? document.querySelector(`.catalog-order-item[data-id="${legacyId}"]`) : null;
        const legacyCb = legacyRow?.querySelector('.catalog-checkbox');
        const parseCount = raw => {
            const parsed = Number(raw);
            return Number.isFinite(parsed) && String(raw ?? '').trim() !== '' ? parsed : fallbackCount;
        };
        let highestCount = parseCount(input.value);
        let rememberedCount = highestCount > 0 ? highestCount : (fallbackCount || 1);

        function sync(enableNew = false) {
            const count = Number(input.value) || 0;
            if (count > 0) rememberedCount = count;
            for (const row of rows) {
                const number = Number(row.dataset[dataKey]);
                row.classList.toggle('d-none', !enableRecs.checked || number > count);
                if (enableNew && number > highestCount && number <= count) {
                    row.querySelector('.catalog-checkbox').checked = true;
                }
            }
            if (legacyRow) {
                legacyRow.classList.toggle('d-none', !enableRecs.checked || count <= 0);
                if (enableNew && highestCount <= 0 && count > 0 && legacyCb) {
                    legacyCb.checked = true;
                }
            }
            if (toggle) {
                toggle.checked = count > 0 && (!legacyCb || legacyCb.checked);
            }
            if (enableNew) highestCount = Math.max(highestCount, count);
        }

        if (toggle) {
            toggle.addEventListener('change', () => {
                const on = toggle.checked;
                input.value = on ? String(rememberedCount) : '0';
                if (legacyCb) legacyCb.checked = on;
                sync(on);
                document.dispatchEvent(new Event('configure:changed'));
            });
            legacyCb?.addEventListener('change', () => {
                toggle.checked = (Number(input.value) || 0) > 0 && legacyCb.checked;
            });
        }

        input.addEventListener('input', () => {
            sync(true);
            document.dispatchEvent(new Event('configure:changed'));
        });
        input.addEventListener('change', () => sync());
        enableRecs?.addEventListener('change', () => sync());
        document.addEventListener('configure:changed', () => sync());
        document.addEventListener('configure:saved', event => {
            highestCount = parseCount(event.detail.get(inputId));
            if (highestCount > 0) rememberedCount = highestCount;
        });
        sync();
    }

    bindCountedRows({
        inputId: 'rec_item_slots',
        rowAttr: 'data-slot-number',
        dataKey: 'slotNumber',
        fallbackCount: 2,
    });
    bindCountedRows({
        inputId: 'rec_theme_rows',
        rowAttr: 'data-theme-number',
        dataKey: 'themeNumber',
        fallbackCount: 1,
        toggleId: 'enable_theme_row',
        legacyId: 'anisync_theme',
    });

    const aiProviderInput = document.getElementById('ai_provider');
    const aiProviderBtns = [...document.querySelectorAll('[data-ai-provider]')];
    if (aiProviderInput && aiProviderBtns.length) {
        const syncAiButtons = () => {
            const active = (aiProviderInput.value || 'gemini').toLowerCase();
            for (const btn of aiProviderBtns) {
                const selected = btn.dataset.aiProvider === active;
                btn.classList.toggle('active', selected);
                btn.setAttribute('aria-pressed', String(selected));
            }
        };
        for (const btn of aiProviderBtns) {
            btn.addEventListener('click', () => {
                if (aiProviderInput.value === btn.dataset.aiProvider) return;
                aiProviderInput.value = btn.dataset.aiProvider;
                syncAiButtons();
                aiProviderInput.dispatchEvent(new Event('change', {bubbles: true}));
            });
        }
        aiProviderInput.addEventListener('change', syncAiButtons);
        syncAiButtons();
    }

    const catalogRow = document.getElementById('cat_anisync_rec');
    const topPicks = document.getElementById('recommend-top-picks');
    if (!topPicks) return;  // Guests have no Recommendations section.
    if (!catalogRow) {
        topPicks.disabled = true;
        return;
    }

    function syncTopPicks() {
        topPicks.checked = catalogRow.checked;
    }

    topPicks.addEventListener('change', () => {
        catalogRow.checked = topPicks.checked;
        catalogRow.dispatchEvent(new Event('change', {bubbles: true}));
    });
    document.addEventListener('change', syncTopPicks);
    document.addEventListener('configure:changed', syncTopPicks);
    syncTopPicks();
});

document.addEventListener('DOMContentLoaded', () => {
    const button = document.getElementById('rec-refresh-btn');
    const status = document.getElementById('rec-refresh-status');
    if (!button || !status) return;
    const minutes = seconds => Math.max(1, Math.ceil(seconds / 60));
    const coolDown = seconds => {
        button.disabled = true;
        button.textContent = 'Refreshed';
        setTimeout(() => {
            button.disabled = false;
            button.textContent = 'Refresh';
        }, seconds * 1000);
    };

    button.addEventListener('click', async () => {
        button.disabled = true;
        button.textContent = 'Refreshing…';
        status.textContent = '';
        const body = new FormData();
        body.append('csrf_token', button.dataset.csrf || '');
        let data = {};
        let response;
        try {
            response = await fetch('/configure/refresh-rows', {
                method: 'POST', body, credentials: 'same-origin', headers: {'Accept': 'application/json'},
            });
            data = await response.json().catch(() => ({}));
        } catch {
            response = null;
        }
        if (response?.status === 202) {
            const apps = button.dataset.apps;
            status.textContent = apps
                ? `Picking new shows and themes for your rows. Reopen ${apps} in about a minute to see them.`
                : 'Picking new shows and themes for your rows. They update in about a minute.';
            coolDown(300);
        } else if (response?.status === 429 && data.retry_after) {
            const wait = minutes(data.retry_after);
            status.textContent = `Refreshed just now. You can refresh again in ${wait} minute${wait === 1 ? '' : 's'}.`;
            coolDown(data.retry_after);
        } else {
            status.textContent = data.message || "Couldn't refresh right now. Try again in a moment.";
            button.disabled = false;
            button.textContent = 'Refresh';
        }
    });
});
