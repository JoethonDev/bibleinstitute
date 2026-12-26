(() => {
    "use strict";

    const THRESHOLD_MS = 5 * 60 * 1000;
    const URGENT_MS = 60 * 1000;
    const toast = document.querySelector("[data-quiz-closing-toast]");
    if (!toast) return;

    const closingMs = Number(toast.dataset.closingUtcMs || 0);
    const serverNowMs = Number(toast.dataset.serverNowMs || 0);
    if (!Number.isFinite(closingMs) || !Number.isFinite(serverNowMs) || closingMs <= 0 || serverNowMs <= 0) {
        return;
    }

    const renderedAt = performance.now();
    const countdown = toast.querySelector("[data-quiz-closing-countdown]");
    let interval = null;

    function showToast() {
        if (toast.hidden) {
            toast.hidden = false;
            document.body.classList.add("quiz-closing-toast-visible");
        }
    }

    function hideToast() {
        if (!toast.hidden) {
            toast.hidden = true;
            document.body.classList.remove("quiz-closing-toast-visible");
        }
    }

    function update() {
        const remaining = closingMs - (serverNowMs + performance.now() - renderedAt);
        if (remaining <= 0) {
            hideToast();
            if (interval !== null) window.clearInterval(interval);
            return;
        }
        if (remaining > THRESHOLD_MS) return;
        showToast();
        toast.classList.toggle("is-urgent", remaining <= URGENT_MS);
        if (countdown) {
            const totalSeconds = Math.ceil(remaining / 1000);
            const minutes = Math.floor(totalSeconds / 60);
            const seconds = totalSeconds % 60;
            countdown.textContent = `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
        }
    }

    update();
    interval = window.setInterval(update, 1000);
})();
