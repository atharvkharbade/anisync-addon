document.addEventListener('DOMContentLoaded', () => {
    for (const input of document.querySelectorAll('#rec_item_slots, #rec_theme_rows')) {
        const stepper = input.closest('.as-stepper');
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

    const themes = document.getElementById('rec_theme_rows');
    const enableRecs = document.getElementById('enable_recommendations');
    if (themes) {
        const rows = [...document.querySelectorAll('[data-theme-number]')];
        let highestCount = themes.valueAsNumber;
        function syncThemeRows(enableNew = false) {
            const count = themes.valueAsNumber || 0;
            for (const row of rows) {
                const number = Number(row.dataset.themeNumber);
                row.classList.toggle('d-none', !enableRecs.checked || number > count);
                if (enableNew && number > highestCount && number <= count) {
                    row.querySelector('.catalog-checkbox').checked = true;
                }
            }
            if (enableNew) highestCount = Math.max(highestCount, count);
        }
        themes.addEventListener('input', () => {
            syncThemeRows(true);
            document.dispatchEvent(new Event('configure:changed'));
        });
        themes.addEventListener('change', () => syncThemeRows());
        enableRecs.addEventListener('change', () => syncThemeRows());
        document.addEventListener('configure:changed', () => syncThemeRows());
        document.addEventListener('configure:saved', event => {
            highestCount = Number(event.detail.get('rec_theme_rows'));
        });
        syncThemeRows();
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
