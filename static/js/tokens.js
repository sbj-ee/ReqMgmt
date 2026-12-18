// Copy button for the show-once API token on /tokens.
(function () {
    "use strict";
    var btn = document.getElementById("copy-token");
    if (!btn) return;
    btn.addEventListener("click", function () {
        var input = document.getElementById(btn.getAttribute("data-copy-target"));
        var status = document.getElementById("copy-status");
        if (!input) return;
        function done(ok) {
            if (status) status.textContent = ok ? "Copied" : "Press Ctrl+C to copy";
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(input.value).then(function () { done(true); }, function () {
                input.select();
                done(false);
            });
        } else {
            input.select();
            try { done(document.execCommand("copy")); } catch (e) { done(false); }
        }
    });
})();
