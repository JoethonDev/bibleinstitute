/* Best-effort screen-capture deterrence. Browsers cannot stop the operating
   system screenshot tool, so this hides protected media while the page is
   unfocused or in a background tab, and blocks the common save/print paths. */
(function () {
    "use strict";

    var shield = document.getElementById("media-privacy-shield");
    if (!shield) return;

    var selector = [
        "video",
        ".pdf-canvas",
        ".pwa-pdf-canvas",
        ".sn-pdf-viewer",
        ".pdf-viewer",
        ".pdfViewer"
    ].join(",");

    function hasMedia() {
        return Boolean(document.querySelector(selector));
    }

    function hideMedia(hidden) {
        if (!hasMedia()) {
            shield.hidden = true;
            document.body.classList.remove("media-privacy-hidden");
            return;
        }
        shield.hidden = !hidden;
        document.body.classList.toggle("media-privacy-hidden", hidden);
    }

    function sync() {
        hideMedia(document.visibilityState === "hidden" || !document.hasFocus());
    }

    document.addEventListener("visibilitychange", sync);
    window.addEventListener("blur", sync);
    window.addEventListener("focus", sync);
    document.addEventListener("contextmenu", function (event) {
        if (event.target.closest && event.target.closest(selector)) {
            event.preventDefault();
        }
    });
    document.addEventListener("dragstart", function (event) {
        if (event.target.closest && event.target.closest("video, canvas")) {
            event.preventDefault();
        }
    });
    sync();
})();
