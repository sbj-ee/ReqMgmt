/* Interactive API docs for /api/docs. No external dependencies; all content is
   inserted with textContent, never as HTML. The Bearer token stays in memory. */
(function () {
    "use strict";

    var METHODS = ["get", "post", "put", "patch", "delete"];
    var specUrl = document.body.getAttribute("data-spec-url");
    var tokenInput = document.getElementById("token");
    var opsRoot = document.getElementById("ops");
    var specInfo = document.getElementById("spec-info");
    var spec = null;

    document.getElementById("clear-token").addEventListener("click", function () {
        tokenInput.value = "";
        tokenInput.focus();
    });

    function el(tag, cls, text) {
        var e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text !== undefined && text !== null) e.textContent = String(text);
        return e;
    }

    function resolve(schema) {
        var seen = 0;
        while (schema && schema.$ref && seen++ < 20) {
            var parts = schema.$ref.replace(/^#\//, "").split("/");
            var target = spec;
            for (var i = 0; i < parts.length; i++) {
                target = target ? target[parts[i].replace(/~1/g, "/").replace(/~0/g, "~")] : undefined;
            }
            schema = target;
        }
        return schema || {};
    }

    function refName(schema) {
        return schema && schema.$ref ? schema.$ref.split("/").pop() : "";
    }

    function typeName(schema) {
        if (!schema) return "";
        if (schema.$ref) return refName(schema);
        var t = schema.type;
        if (Array.isArray(t)) t = t.join(" | ");
        if (t === "array") return "array of " + typeName(schema.items);
        return t || "object";
    }

    function schemaTable(schema) {
        var s = resolve(schema);
        var wrap = el("div");
        var name = refName(schema);
        if (name) wrap.appendChild(el("div", "muted", "Schema: " + name));
        if (!s.properties) {
            wrap.appendChild(el("div", "muted", typeName(schema)));
            return wrap;
        }
        var table = el("table");
        var hr = el("tr");
        ["Field", "Type", "Description"].forEach(function (h) { hr.appendChild(el("th", null, h)); });
        table.appendChild(hr);
        Object.keys(s.properties).forEach(function (k) {
            var p = s.properties[k];
            var pr = resolve(p);
            var tr = el("tr");
            tr.appendChild(el("td", null, k));
            var t = typeName(p);
            if (pr.enum) t += " (" + pr.enum.join(", ") + ")";
            tr.appendChild(el("td", null, t));
            tr.appendChild(el("td", null, p.description || pr.description || ""));
            table.appendChild(tr);
        });
        wrap.appendChild(table);
        return wrap;
    }

    function paramsOf(pathItem, op) {
        return (pathItem.parameters || []).concat(op.parameters || []);
    }

    function renderParams(params) {
        var table = el("table");
        var hr = el("tr");
        ["Name", "In", "Type", "Required", "Description"].forEach(function (h) { hr.appendChild(el("th", null, h)); });
        table.appendChild(hr);
        params.forEach(function (p) {
            var tr = el("tr");
            var sc = p.schema || {};
            var t = typeName(sc);
            if (sc.enum) t += " (" + sc.enum.join(", ") + ")";
            if (sc.default !== undefined) t += ", default " + JSON.stringify(sc.default);
            tr.appendChild(el("td", null, p.name));
            tr.appendChild(el("td", null, p.in));
            tr.appendChild(el("td", null, t));
            tr.appendChild(el("td", null, p.required ? "yes" : ""));
            tr.appendChild(el("td", null, p.description || ""));
            table.appendChild(tr);
        });
        return table;
    }

    function renderResponses(op) {
        var table = el("table");
        var hr = el("tr");
        ["Status", "Description", "Body"].forEach(function (h) { hr.appendChild(el("th", null, h)); });
        table.appendChild(hr);
        Object.keys(op.responses || {}).forEach(function (code) {
            var r = op.responses[code];
            var tr = el("tr");
            tr.appendChild(el("td", null, code));
            tr.appendChild(el("td", null, r.description || ""));
            var content = r.content || {};
            var mt = Object.keys(content)[0];
            tr.appendChild(el("td", null, mt ? mt + (content[mt].schema && refName(content[mt].schema) ? " (" + refName(content[mt].schema) + ")" : "") : ""));
            table.appendChild(tr);
        });
        return table;
    }

    function exampleBody(requestBody) {
        var content = (requestBody && requestBody.content && requestBody.content["application/json"]) || null;
        if (!content) return undefined;
        if (content.example !== undefined) return content.example;
        var s = resolve(content.schema);
        if (!s || !s.properties) return undefined;
        var out = {};
        Object.keys(s.properties).forEach(function (k) {
            var p = resolve(s.properties[k]);
            if (p.example !== undefined) out[k] = p.example;
            else if (p.default !== undefined) out[k] = p.default;
        });
        return Object.keys(out).length ? out : {};
    }

    function buildUrl(path, inputs) {
        var url = path;
        var query = [];
        inputs.forEach(function (item) {
            var v = item.input.value.trim();
            if (item.param.in === "path") {
                url = url.replace("{" + item.param.name + "}", encodeURIComponent(v));
            } else if (item.param.in === "query" && v !== "") {
                query.push(encodeURIComponent(item.param.name) + "=" + encodeURIComponent(v));
            }
        });
        return url + (query.length ? "?" + query.join("&") : "");
    }

    function renderTry(path, method, pathItem, op) {
        var box = el("div", "try");
        box.appendChild(el("h3", null, "Try it"));
        var grid = el("div", "grid");
        var inputs = [];
        paramsOf(pathItem, op).forEach(function (p) {
            var id = "p-" + method + "-" + path.replace(/\W/g, "_") + "-" + p.name;
            var label = el("label", null, p.name + " (" + p.in + (p.required ? ", required" : "") + ")");
            label.htmlFor = id;
            var input = el("input");
            input.type = "text";
            input.id = id;
            var sc = p.schema || {};
            if (sc.default !== undefined && p.in === "query") input.placeholder = "default " + sc.default;
            grid.appendChild(label);
            grid.appendChild(input);
            inputs.push({ param: p, input: input });
        });
        box.appendChild(grid);
        var bodyInput = null;
        if (op.requestBody) {
            var bodyLabel = el("label", null, "Request body (JSON)" + (op.requestBody.required ? " (required)" : ""));
            bodyLabel.htmlFor = "b-" + method + "-" + path.replace(/\W/g, "_");
            bodyInput = el("textarea");
            bodyInput.id = bodyLabel.htmlFor;
            bodyInput.rows = 6;
            bodyInput.spellcheck = false;
            var example = exampleBody(op.requestBody);
            if (example !== undefined) bodyInput.value = JSON.stringify(example, null, 2);
            box.appendChild(bodyLabel);
            box.appendChild(bodyInput);
        }
        var send = el("button", null, "Send request");
        send.type = "button";
        box.appendChild(send);
        var status = el("div", "result-status");
        var out = el("pre");
        out.hidden = true;
        box.appendChild(status);
        box.appendChild(out);

        send.addEventListener("click", function () {
            var url = buildUrl(path, inputs);
            var headers = { "Accept": "application/json" };
            var token = tokenInput.value.trim();
            if (token) headers["Authorization"] = "Bearer " + token;
            var options = { method: method.toUpperCase(), headers: headers,
                            credentials: token ? "omit" : "same-origin" };
            if (bodyInput && bodyInput.value.trim() !== "") {
                try { JSON.parse(bodyInput.value); } catch (e) {
                    status.textContent = "Request body is not valid JSON: " + e.message;
                    status.className = "result-status err";
                    return;
                }
                headers["Content-Type"] = "application/json";
                options.body = bodyInput.value;
            }
            if (!token && method !== "get") {
                var meta = document.querySelector('meta[name="csrf-token"]');
                if (meta && meta.content) headers["X-CSRFToken"] = meta.content;
            }
            status.textContent = method.toUpperCase() + " " + url + " \u2026";
            status.className = "result-status";
            send.disabled = true;
            fetch(url, options).then(function (resp) {
                return resp.text().then(function (text) {
                    status.textContent = method.toUpperCase() + " " + url + " \u2192 " + resp.status + " " + resp.statusText;
                    var shown = text;
                    try { shown = JSON.stringify(JSON.parse(text), null, 2); } catch (e) { /* not JSON */ }
                    out.textContent = shown || "(empty body)";
                    out.hidden = false;
                });
            }).catch(function (err) {
                status.textContent = "Request failed: " + err;
                status.className = "result-status err";
            }).then(function () { send.disabled = false; });
        });
        return box;
    }

    function renderOp(path, method, pathItem, op) {
        var d = el("details", "op");
        var sum = el("summary");
        sum.appendChild(el("span", "method m-" + method, method.toUpperCase()));
        sum.appendChild(el("code", "path", path));
        sum.appendChild(el("span", null, op.summary || ""));
        var sec = op.security !== undefined ? op.security : spec.security;
        if (!sec || !sec.length) sum.appendChild(el("span", "badge", "no auth"));
        else if (op["x-required-scope"]) sum.appendChild(el("span", "badge", op["x-required-scope"] + " token"));
        d.appendChild(sum);
        var b = el("div", "body-op");
        if (op.description) b.appendChild(el("p", null, op.description));
        var params = paramsOf(pathItem, op);
        if (params.length) {
            b.appendChild(el("h3", null, "Parameters"));
            b.appendChild(renderParams(params));
        }
        var ok = op.responses && (op.responses["200"] || op.responses["201"]);
        var okSchema = ok && ok.content && ok.content["application/json"] && ok.content["application/json"].schema;
        if (okSchema) {
            b.appendChild(el("h3", null, "Response"));
            b.appendChild(schemaTable(okSchema));
        }
        b.appendChild(el("h3", null, "Responses"));
        b.appendChild(renderResponses(op));
        if (path !== "/api/docs") b.appendChild(renderTry(path, method, pathItem, op));
        d.appendChild(b);
        return d;
    }

    function render() {
        opsRoot.textContent = "";
        if (spec.info && spec.info.description) opsRoot.appendChild(el("p", null, spec.info.description));
        var tags = (spec.tags || []).map(function (t) { return t.name; });
        var byTag = {};
        Object.keys(spec.paths || {}).forEach(function (path) {
            var item = spec.paths[path];
            METHODS.forEach(function (m) {
                if (!item[m]) return;
                var tag = (item[m].tags && item[m].tags[0]) || "Other";
                if (tags.indexOf(tag) < 0) tags.push(tag);
                (byTag[tag] = byTag[tag] || []).push([path, m, item, item[m]]);
            });
        });
        tags.forEach(function (tag) {
            if (!byTag[tag]) return;
            opsRoot.appendChild(el("h2", "tag", tag));
            byTag[tag].forEach(function (x) { opsRoot.appendChild(renderOp(x[0], x[1], x[2], x[3])); });
        });
    }

    fetch(specUrl, { credentials: "omit" }).then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
    }).then(function (s) {
        spec = s;
        specInfo.textContent = "";
        specInfo.appendChild(document.createTextNode("Version " + (s.info.version || "") + " \u00b7 OpenAPI " + s.openapi + " \u00b7 "));
        var a = el("a", null, "openapi.json");
        a.href = specUrl;
        specInfo.appendChild(a);
        render();
    }).catch(function (err) {
        opsRoot.textContent = "";
        opsRoot.appendChild(el("p", "err", "Could not load the OpenAPI document: " + err));
    });
})();
