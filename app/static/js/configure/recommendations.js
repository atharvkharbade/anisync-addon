document.addEventListener('DOMContentLoaded', () => {
    // Only users whose app re-reads row names get the row-count stepper.
    const slots = document.getElementById('rec_item_slots');
    if (slots) {
        const stepper = slots.closest('.as-stepper');
        const decrease = stepper.querySelector('[data-rec-step="-1"]');
        const increase = stepper.querySelector('[data-rec-step="1"]');
        const syncStepper = () => {
            decrease.disabled = slots.valueAsNumber <= Number(slots.min);
            increase.disabled = slots.valueAsNumber >= Number(slots.max);
        };

        stepper.addEventListener('click', event => {
            const step = event.target.closest('[data-rec-step]')?.dataset.recStep;
            if (!step) return;
            if (step === '1') slots.stepUp();
            else slots.stepDown();
            slots.dispatchEvent(new Event('input', {bubbles: true}));
        });
        slots.addEventListener('input', syncStepper);
        syncStepper();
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
