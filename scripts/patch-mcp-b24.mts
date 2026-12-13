#!/usr/bin/env node
// Patches mcp-b24 0.4.0 request mappings that send wrong REST methods or wrap
// params the Bitrix24 method does not accept. Runs at image build time.
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const root = "/opt/mcp-b24/node_modules/mcp-b24/dist/tools";
type ToolFile = `${string}.js`;
const edits = new Set<ToolFile>();

function patch(file: ToolFile, from: string, to: string): void {
  const p = path.join(root, file);
  const src = fs.readFileSync(p, "utf8");
  const count = src.split(from).length - 1;
  if (count !== 1) throw new Error(`${file}: expected 1 match, got ${count}: ${from.slice(0, 60)}`);
  fs.writeFileSync(p, src.replace(from, to));
  edits.add(file);
}

// framework: allow a mapping to flatten `bodyParam` into the request body and
// rename keys (Bitrix flat-parameter methods such as user.add and calendar.event.add).
patch(
  "framework.js",
  "        const payload = mapping.bodyWrapper ? { [mapping.bodyWrapper]: body } : body;",
  `        const payload = mapping.flatten
            ? Object.fromEntries(Object.entries(body).map(([k, v]) => [mapping.paramMap?.[k] ?? k, v]))
            : (mapping.bodyWrapper ? { [mapping.bodyWrapper]: body } : body);`
);

// user.add takes flat fields, not { fields: {...} }.
patch(
  "org/users.js",
  'add: { restMethod: "user.add", httpVerb: "POST", bodyParam: "fields", bodyWrapper: "fields" },',
  'add: { restMethod: "user.add", httpVerb: "POST", bodyParam: "fields", flatten: true },'
);

// sonet_group.create takes flat fields.
patch(
  "collab/projects.js",
  'create: { restMethod: "sonet_group.create", httpVerb: "POST", bodyParam: "fields", bodyWrapper: "fields" },',
  'create: { restMethod: "sonet_group.create", httpVerb: "POST", bodyParam: "fields", flatten: true },'
);

// calendar.event.add/update take flat, lowercase params (name, from, to, ...).
const calMap = '{ NAME: "name", DESCRIPTION: "description", DT_FROM: "from", DT_TO: "to", SECTION_ID: "section", ATTENDEES: "attendees", REMIND: "remind", COLOR: "color" }';
patch(
  "collab/calendar.js",
  'event_add: { restMethod: "calendar.event.add", httpVerb: "POST", pathParams: ["type", "ownerId"], bodyParam: "fields", bodyWrapper: "fields" },',
  `event_add: { restMethod: "calendar.event.add", httpVerb: "POST", pathParams: ["type", "ownerId"], bodyParam: "fields", flatten: true, paramMap: ${calMap} },`
);
patch(
  "collab/calendar.js",
  'event_update: { restMethod: "calendar.event.update", httpVerb: "POST", pathParams: ["id", "type", "ownerId"], bodyParam: "fields", bodyWrapper: "fields" },',
  `event_update: { restMethod: "calendar.event.update", httpVerb: "POST", pathParams: ["id", "type", "ownerId"], bodyParam: "fields", flatten: true, paramMap: ${calMap} },`
);
// calendar.event.list does not exist; the range list method is calendar.event.get.
patch(
  "collab/calendar.js",
  'event_list: { restMethod: "calendar.event.list", httpVerb: "POST", isList: true, pathParams: ["type", "ownerId"], queryParams: ["from", "to", "limit"] },',
  'event_list: { restMethod: "calendar.event.get", httpVerb: "POST", isList: true, pathParams: ["type", "ownerId"], queryParams: ["from", "to"] },'
);
// calendar.section.add takes flat name/color and needs type/ownerId.
patch(
  "collab/calendar.js",
  'section_add: { restMethod: "calendar.section.add", httpVerb: "POST", bodyParam: "sectionFields", bodyWrapper: "fields" },',
  'section_add: { restMethod: "calendar.section.add", httpVerb: "POST", pathParams: ["type", "ownerId"], bodyParam: "sectionFields", flatten: true, paramMap: { NAME: "name", COLOR: "color" } },'
);

// disk.storage.list does not exist; it is disk.storage.getlist.
patch(
  "collab/disk.js",
  'storage_list: { restMethod: "disk.storage.list", httpVerb: "GET", isList: true },',
  'storage_list: { restMethod: "disk.storage.getlist", httpVerb: "GET", isList: true },'
);

// crm.stagehistory.list needs entityTypeId/entityId, which the tool could not send.
patch(
  "crm/stageHistory.js",
  "        filter: P.filter, select: P.select, order: P.order, start: P.start,",
  `        entityTypeId: { type: "string", description: "CRM entity type ID: 1 lead, 2 deal, 3 contact, 4 company" },
        entityId: { type: "string", description: "CRM entity ID" },
        filter: P.filter, select: P.select, order: P.order, start: P.start,`
);
patch(
  "crm/stageHistory.js",
  'list: { restMethod: "crm.stagehistory.list", httpVerb: "GET", isList: true, queryParams: ["filter", "select", "order", "start"] },',
  'list: { restMethod: "crm.stagehistory.list", httpVerb: "GET", isList: true, queryParams: ["entityTypeId", "entityId", "filter", "select", "order", "start"] },'
);

// framework: default filter values and key renaming for query-style mappings.
patch(
  "framework.js",
  `    if (mapping.queryParams) {
        for (const p of mapping.queryParams) {
            if (args[p] !== undefined && args[p] !== null)
                params[p] = args[p];
        }
    }
    return params;
}`,
  `    if (mapping.queryParams) {
        for (const p of mapping.queryParams) {
            if (args[p] !== undefined && args[p] !== null)
                params[p] = args[p];
        }
    }
    if (mapping.defaultFilter) {
        const f = { ...(params.filter || {}) };
        for (const [k, v] of Object.entries(mapping.defaultFilter)) {
            if (f[k] === undefined || f[k] === null)
                f[k] = v;
        }
        params.filter = f;
    }
    if (mapping.rename) {
        for (const [from, to] of Object.entries(mapping.rename)) {
            if (params[from] !== undefined) {
                params[to] = params[from];
                delete params[from];
            }
        }
    }
    return params;
}`
);

// crm.tracking.source.* does not exist on this portal. Lead sources are CRM statuses
// of the SOURCE entity, so read them through crm.status.*.
patch(
  "crm/tracking.js",
  'source_get: { restMethod: "crm.tracking.source.get", httpVerb: "GET", pathParams: ["sourceId"] },',
  'source_get: { restMethod: "crm.status.get", httpVerb: "GET", pathParams: ["sourceId"], rename: { sourceId: "id" } },'
);
patch(
  "crm/tracking.js",
  'source_list: { restMethod: "crm.tracking.source.list", httpVerb: "GET", isList: true, queryParams: ["filter", "select", "order", "start"] },',
  'source_list: { restMethod: "crm.status.list", httpVerb: "GET", isList: true, queryParams: ["filter", "select", "order", "start"], defaultFilter: { ENTITY_ID: "SOURCE" } },'
);

// crm.automation.trigger needs a target entity; the tool could not send one.
patch(
  "crm/crmAutomation.js",
  '        code: { type: "string", description: "Trigger code (DEAL, LEAD, etc.) for trigger" },',
  '        code: { type: "string", description: "Trigger code (DEAL, LEAD, etc.) for trigger" },\n        target: { type: "string", description: "Target entity for the trigger, e.g. DEAL_2 or LEAD_5" },'
);
patch(
  "crm/crmAutomation.js",
  'trigger: { restMethod: "crm.automation.trigger", httpVerb: "POST", bodyParam: "code", bodyWrapper: "code" },',
  'trigger: { restMethod: "crm.automation.trigger", httpVerb: "POST", bodyParam: "code", bodyWrapper: "code", pathParams: ["target"] },'
);

// api-client: persist rotated OAuth tokens so a container restart keeps working.
patch(
  "../api-client.js",
  'import { Bitrix24ApiError } from "./error.js";',
  'import { Bitrix24ApiError } from "./error.js";\nimport { readFileSync, writeFileSync } from "node:fs";'
);
patch(
  "../api-client.js",
  "        this.cachedAccessToken = config.accessToken;",
  `        this.cachedAccessToken = config.accessToken;
        if (process.env.BX24_TOKEN_FILE) {
            try {
                const saved = JSON.parse(readFileSync(process.env.BX24_TOKEN_FILE, "utf8"));
                if (saved.refresh_token)
                    this.config.refreshToken = saved.refresh_token;
                if (saved.access_token)
                    this.cachedAccessToken = saved.access_token;
            }
            catch { }
        }`
);
patch(
  "../api-client.js",
  `        this.cachedAccessToken = data.access_token;
        if (data.refresh_token)
            this.config.refreshToken = data.refresh_token;`,
  `        this.cachedAccessToken = data.access_token;
        if (data.refresh_token)
            this.config.refreshToken = data.refresh_token;
        if (process.env.BX24_TOKEN_FILE) {
            try {
                writeFileSync(process.env.BX24_TOKEN_FILE, JSON.stringify({
                    access_token: data.access_token,
                    refresh_token: data.refresh_token ?? this.config.refreshToken,
                    saved_at: Date.now(),
                }), { mode: 0o600 });
            }
            catch { }
        }`
);

// im.conference.* does not exist on this portal; video calls use im.call.*.
patch(
  "collab/conf.js",
  'create: { restMethod: "im.conference.create", httpVerb: "POST", bodyParam: "fields", bodyWrapper: "fields" },',
  'create: { restMethod: "im.call.create", httpVerb: "POST", bodyParam: "fields", flatten: true },'
);
patch(
  "collab/conf.js",
  'get: { restMethod: "im.conference.get", httpVerb: "GET", pathParams: ["id"] },',
  'get: { restMethod: "im.call.get", httpVerb: "GET", pathParams: ["id"], rename: { id: "callId" } },'
);

// humanresources.* does not exist on this portal; employees are portal users.
patch(
  "org/hr.js",
  'employee_list: { restMethod: "humanresources.employee.list", httpVerb: "GET", isList: true, queryParams: ["filter", "select", "order", "start"] },',
  'employee_list: { restMethod: "user.get", httpVerb: "GET", isList: true, queryParams: ["filter", "select", "order", "start"] },'
);
patch(
  "org/hr.js",
  'employee_get: { restMethod: "humanresources.employee.get", httpVerb: "GET", pathParams: ["id"] },',
  'employee_get: { restMethod: "user.get", httpVerb: "GET", pathParams: ["id"], rename: { id: "ID" } },'
);
patch(
  "org/hr.js",
  'info: { restMethod: "humanresources.employee.info", httpVerb: "GET", pathParams: ["id"] },',
  'info: { restMethod: "user.get", httpVerb: "GET", pathParams: ["id"], rename: { id: "ID" } },'
);

// tasks.task.list returns its rows under `result.tasks`; extractRows only looked at
// items/list/result, so bx24_tasks list answered with 0 rows while reporting the real total.
patch(
  "../api-client.js",
  `        if (Array.isArray(obj.result))
            return obj.result;`,
  `        if (Array.isArray(obj.result))
            return obj.result;
        if (Array.isArray(obj.tasks))
            return obj.tasks;`
);

// bizproc.workflow.instances.list does not exist; the method is bizproc.workflow.instance.list.
patch(
  "biz/workflows.js",
  'instance_list: { restMethod: "bizproc.workflow.instances.list", httpVerb: "GET", isList: true, queryParams: ["filter", "select", "order", "start"] },',
  'instance_list: { restMethod: "bizproc.workflow.instance.list", httpVerb: "GET", isList: true, queryParams: ["filter", "select", "order", "start"] },'
);

// telephony.externalLine.list does not exist; telephony.externalLine.get lists the lines.
patch(
  "biz/telephony.js",
  'externalLine_list: { restMethod: "telephony.externalLine.list", httpVerb: "GET" },',
  'externalLine_list: { restMethod: "telephony.externalLine.get", httpVerb: "GET", isList: true },'
);

// im.user.list does not exist; portal users come from user.get.
patch(
  "collab/im.js",
  'user_list: { restMethod: "im.user.list", httpVerb: "GET", queryParams: ["IDS", "LAST_ID", "LIMIT"] },',
  'user_list: { restMethod: "user.get", httpVerb: "GET", isList: true, queryParams: ["filter", "select", "order", "start"] },'
);

// Not fixable here: mail.message.list and im.conference.list have no REST method on this
// portal (404 even through bx24_call, which uses the same OAuth scopes).

// Replacement strings are JavaScript. Check every modified module before shipping the image.
for (const file of edits) {
  execFileSync(process.execPath, ["--check", path.join(root, file)], { stdio: "inherit" });
}
console.log(`patched and checked ${edits.size} files`);
