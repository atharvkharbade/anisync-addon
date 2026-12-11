document.addEventListener('DOMContentLoaded', () => {
    for (const input of document.querySelectorAll('#rec_item_slots, #rec_theme_rows')) {
        const stepper = input.closest('.as-stepper');
        if (!stepper) continue;
        const decrease = stepper.querySelector('[data-rec-step="-1"]');
        const increase = stepper.querySelector('[data-rec-step="1"]');
        const syncStepper = () => {
            decrease.disabled = input.valueAsNumber <= Number(input.min);
            increase.disabled = input.valueAsNumber >= Number(input.max);
        };

        stepper.addEventListener('click', event => {
            const step = event.target.closest('[data-rec-step]')?.dataset.recStep;
            if (!step) return;
            if (step === '1') input.stepUp();
            else input.stepDown();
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
        let highestCount = Number(input.value) || fallbackCount;
        let rememberedCount = highestCount > 0 ? highestCount : (fallbackCount || 2);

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
            highestCount = Number(event.detail.get(inputId)) || fallbackCount;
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
        fallbackCount: 0,
        toggleId: 'enable_theme_row',
        legacyId: 'anisync_theme',
    });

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
