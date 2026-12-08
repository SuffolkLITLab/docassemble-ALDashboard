const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
  path.join(__dirname, "../data/static/live_presence.js"),
  "utf8",
);

function element() {
  return {
    textContent: "",
    children: [],
    append(child) {
      this.children.push(child);
    },
    set innerHTML(value) {
      assert.fail(`Presence data must be rendered as text, not HTML: ${value}`);
    },
  };
}

function makePanel() {
  const status = element();
  const rows = [];
  const details = { hidden: true, open: false };
  const refresh = {
    hidden: true,
    addEventListener(name, handler) {
      assert.equal(name, "click");
      this.click = handler;
    },
    setAttribute(name, value) {
      this[name] = value;
    },
    removeAttribute(name) {
      delete this[name];
    },
  };
  const panel = {
    dataset: {},
    querySelector(selector) {
      if (selector === '[role="status"]') return status;
      if (selector === "details") return details;
      if (selector === "button") return refresh;
      assert.equal(selector, "tbody");
      return {
        replaceChildren() {
          rows.length = 0;
        },
        insertRow() {
          const cells = [];
          rows.push(cells);
          return {
            insertCell() {
              const cell = element();
              cells.push(cell);
              return cell;
            },
          };
        },
      };
    },
  };
  return { panel, rows, status, details, refresh };
}

function setup(response, { observer = false, deferred = false } = {}) {
  const view = makePanel();
  const handlers = {};
  const requests = [];
  const document = {
    readyState: deferred ? "interactive" : "loading",
    querySelector(selector) {
      assert.equal(selector, "[data-live-presence]");
      return view.panel;
    },
    createElement: element,
    addEventListener(name, handler) {
      handlers[name] = handler;
    },
  };
  const window = {
    daPathRoot: deferred ? undefined : "/docassemble/",
    daObserverMode: observer,
    jQuery: () => ({ on: (event, handler) => (handlers[event] = handler) }),
  };
  vm.runInNewContext(script, {
    document,
    window,
    fetch: async (url, options) => {
      requests.push({ url, options });
      return typeof response === "function" ? response() : response;
    },
  });
  return { handlers, requests, ...view, window };
}

test("loads live rows by a same-origin request and displays titles as text", async () => {
  const title = "<b>Intake</b> [FILE 5]";
  const { handlers, requests, rows, status, details, refresh } = setup({
    ok: true,
    json: async () => ({
      snapshot_at: 60,
      snapshot_age_seconds: 17,
      sessions: [
        {
          title,
          filename: "docassemble.example:intake.yml",
          steps: 2,
          last_saved: "2026-12-07T13:00:00+00:00",
        },
      ],
    }),
  });
  await handlers.DOMContentLoaded();
  await handlers.daPageLoad();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/docassemble/al/browser/activity.json");
  assert.equal(requests[0].options.credentials, "same-origin");
  assert.equal(requests[0].options.mode, "same-origin");
  assert.equal(rows[0][0].textContent, title);
  assert.equal(rows[0][1].textContent, 2);
  assert.equal(rows[0][2].children[0].textContent, "2026-12-07 13:00:00");
  assert.equal(details.hidden, false);
  assert.equal(details.open, false);
  assert.equal(refresh.hidden, false);
  assert.equal(
    status.textContent,
    "1 session checked in recently. Snapshot taken at 00:01:00 UTC (17 seconds old when loaded).",
  );
});

test("a deferred asset waits for docassemble's mount path", async () => {
  const { handlers, requests, status, window } = setup(
    {
      ok: true,
      json: async () => ({
        sessions: [],
        snapshot_at: 120,
        snapshot_age_seconds: 1,
      }),
    },
    { deferred: true },
  );
  assert.equal(requests.length, 0);
  window.daPathRoot = "/docassemble/";
  await handlers.daPageLoad();
  assert.equal(requests[0].url, "/docassemble/al/browser/activity.json");
  assert.match(
    status.textContent,
    /No recent browser check-ins.*1 second old when loaded/,
  );
});

test("refresh replaces the snapshot and discards old details on failure", async () => {
  const first = { title: "Intake", filename: "intake.yml", steps: 3 };
  const second = { title: "Benefits", filename: "benefits.yml", steps: 4 };
  const responses = [
    {
      ok: true,
      json: async () => ({
        sessions: [first],
        snapshot_at: 120,
        snapshot_age_seconds: 21,
      }),
    },
    {
      ok: true,
      json: async () => ({
        sessions: [first, second],
        snapshot_at: 150,
        snapshot_age_seconds: 0,
      }),
    },
    { ok: false },
  ];
  const { handlers, requests, rows, status, details, refresh } = setup(() =>
    responses.shift(),
  );
  await handlers.daPageLoad();
  details.open = true;
  await refresh.click();
  assert.equal(requests.length, 2);
  assert.equal(details.open, true);
  assert.equal(rows.length, 2);
  assert.match(
    status.textContent,
    /2 sessions checked in recently.*00:02:30 UTC.*0 seconds old/,
  );

  await refresh.click();
  assert.equal(requests.length, 3);
  assert.match(status.textContent, /unavailable/);
  assert.equal(details.hidden, true);
  assert.equal(rows.length, 0);
  assert.equal(refresh["aria-disabled"], undefined);
});

test("an observer rendering a cached panel does not request live data", async () => {
  const { handlers, requests } = setup({}, { observer: true });
  await handlers.DOMContentLoaded();
  assert.equal(requests.length, 0);
});
