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

// Import preview: Select all / Select none for import checkboxes.
(function () {
    "use strict";
    document.addEventListener("click", function (event) {
        var button = event.target.closest ? event.target.closest("[data-select-rows]") : null;
        if (!button) {
            return;
        }
        var checked = button.getAttribute("data-select-rows") === "all";
        var boxes = document.querySelectorAll("input.import-row-check");
        for (var i = 0; i < boxes.length; i++) {
            if (!boxes[i].disabled) {
                boxes[i].checked = checked;
            }
        }
    });
})();
