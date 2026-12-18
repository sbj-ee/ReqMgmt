// Confirmation prompts for delete forms. The message comes from a
// data-confirm attribute, which the browser decodes as plain text, so
// user-controlled names can never be executed as script.
(function () {
    "use strict";
    document.addEventListener("submit", function (event) {
        var form = event.target;
        if (!(form instanceof HTMLFormElement)) {
            return;
        }
        var message = form.getAttribute("data-confirm");
        if (message && !window.confirm(message)) {
            event.preventDefault();
        }
    });
})();
