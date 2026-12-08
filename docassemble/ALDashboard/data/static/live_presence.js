(() => {
  function appendSessionRow(body, entry) {
    const row = body.insertRow();
    const interview = row.insertCell();
    interview.className = "text-break";
    interview.textContent = entry.title;
    if (entry.title !== entry.filename) {
      const filename = document.createElement("div");
      filename.className = "small";
      filename.textContent = entry.filename;
      interview.append(filename);
    }
    row.insertCell().textContent = entry.steps ?? "Unknown";
    const saved = row.insertCell();
    if (entry.last_saved) {
      const time = document.createElement("time");
      time.dateTime = entry.last_saved;
      time.textContent = entry.last_saved.slice(0, 19).replace("T", " ");
      saved.append(time);
    } else {
      saved.textContent = "Not available";
    }
  }

  function loadLivePresence() {
    // The interview's initialization script may run after this asset.
    if (window.daObserverMode || typeof window.daPathRoot !== "string") return;
    const panel = document.querySelector("[data-live-presence]");
    if (!panel || panel.dataset.initialized) return;
    panel.dataset.initialized = "true";
    const status = panel.querySelector('[role="status"]');
    const refresh = panel.querySelector("button");
    const details = panel.querySelector("details");
    const body = panel.querySelector("tbody");
    const root = window.daPathRoot.replace(/\/$/, "");
    let pending = false;

    async function refreshPresence() {
      if (pending) return;
      pending = true;
      // Retain keyboard focus on Refresh while preventing duplicate requests.
      refresh.setAttribute("aria-disabled", "true");
      status.textContent = "Checking live interview presence…";
      details.hidden = true;
      body.replaceChildren();
      try {
        const response = await fetch(`${root}/al/browser/activity.json`, {
          mode: "same-origin",
          credentials: "same-origin",
          cache: "no-store",
        });
        if (!response.ok) throw new Error("Presence request failed");
        const { sessions, snapshot_at, snapshot_age_seconds } =
          await response.json();
        const count = sessions.length;
        for (const entry of sessions) appendSessionRow(body, entry);
        const summary = count
          ? `${count} ${count === 1 ? "session" : "sessions"} checked in recently.`
          : "No recent browser check-ins detected.";
        const collected = new Date(snapshot_at * 1000)
          .toISOString()
          .slice(11, 19);
        const age = snapshot_age_seconds;
        status.textContent =
          `${summary} Snapshot taken at ${collected} UTC ` +
          `(${age} ${age === 1 ? "second" : "seconds"} old when loaded).`;
        details.hidden = count === 0;
      } catch {
        status.textContent =
          "Live interview presence is unavailable. Don’t assume the server is idle.";
      } finally {
        refresh.removeAttribute("aria-disabled");
        pending = false;
      }
    }

    refresh.hidden = false;
    refresh.addEventListener("click", refreshPresence);
    return refreshPresence();
  }

  // docassemble fires this jQuery event after replacing the interview by AJAX.
  window.jQuery?.(document).on("daPageLoad", loadLivePresence);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", loadLivePresence);
  } else {
    loadLivePresence();
  }
})();
