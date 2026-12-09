#!/usr/bin/env node
// Patches mcp-b24 0.4.0 request mappings that send wrong REST methods or wrap
// params the Bitrix24 method does not accept. Runs at image build time.
import fs from "node:fs";
import path from "node:path";

const root = "/opt/mcp-b24/node_modules/mcp-b24/dist/tools";
const edits = [];

function patch(file, from, to) {
  const p = path.join(root, file);
  const src = fs.readFileSync(p, "utf8");
  const count = src.split(from).length - 1;
  if (count !== 1) throw new Error(`${file}: expected 1 match, got ${count}: ${from.slice(0, 60)}`);
  fs.writeFileSync(p, src.replace(from, to));
  edits.push(file);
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

console.log(`patched ${edits.length} files`);
