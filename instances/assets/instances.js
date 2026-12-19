/* ==========================================================================
   instances plugin: "instance" console in the challenge window.

   The theme renders the challenge window with Alpine (x-html), so this script
   watches the page, and when a challenge window with #challenge-id appears it
   asks the plugin for that challenge's status. Challenges without an instance
   answer enabled=false and get no panel.

   API (same origin, session cookie, CSRF header on POST/DELETE):
     GET    /plugins/instances/<id>   status
     POST   /plugins/instances/<id>   start
     DELETE /plugins/instances/<id>   stop
   ========================================================================== */
(function () {
  "use strict";

  var BASE = ((window.init && window.init.urlRoot) || "") + "/plugins/instances/";
  var POLL_STARTING_MS = 3000;
  var RESYNC_READY_MS = 30000;
  var LOW_SECONDS = 5 * 60;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function fmt(sec) {
    sec = Math.max(0, Math.floor(sec));
    var m = Math.floor(sec / 60), s = sec % 60;
    return (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
  }

  // "http://host:31042" -> host part (may be shortened) + port part (always shown)
  function hostPort(addr) {
    var shown = String(addr || "").replace(/^[a-z]+:\/\//i, "");
    var i = shown.lastIndexOf(":");
    if (i < 0) return '<span class="ctfi-host">' + esc(shown) + "</span>";
    return '<span class="ctfi-host" title="' + esc(shown) + '">' + esc(shown.slice(0, i)) + "</span>" +
      '<span class="ctfi-port">' + esc(shown.slice(i)) + "</span>";
  }

  function api(method, chalId) {
    var opts = { method: method, credentials: "same-origin", headers: { Accept: "application/json" } };
    if (method !== "GET") {
      opts.headers["Content-Type"] = "application/json";
      opts.headers["CSRF-Token"] = (window.init && window.init.csrfNonce) || "";
      opts.body = "{}";
    }
    return fetch(BASE + chalId, opts).then(function (r) {
      return r.json().catch(function () {
        return { ok: false, error: "Unexpected answer from the server (" + r.status + ")." };
      });
    });
  }

  function copyText(text, btn) {
    var done = function () {
      btn.setAttribute("data-copied", "1");
      btn.innerHTML = '<i class="fas fa-check" aria-hidden="true"></i><span class="sr-only">Copied</span>';
      setTimeout(function () {
        btn.removeAttribute("data-copied");
        btn.innerHTML = '<i class="far fa-copy" aria-hidden="true"></i><span class="sr-only">Copy</span>';
      }, 1400);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, function () {});
    } else {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); done(); } catch (e) { /* ignore */ }
      ta.remove();
    }
  }

  /* ------------------------------------------------------------ panel ---- */
  function Panel(modal, chalId) {
    this.chalId = chalId;
    this.data = null;
    this.timers = [];
    this.root = document.createElement("section");
    this.root.className = "ctfi";
    this.root.setAttribute("aria-label", "Challenge instance");
    this.root.innerHTML =
      '<div class="ctfi-bar" aria-hidden="true"><i></i><i></i><i></i><span>instance</span>' +
      '<b class="ctfi-pill"></b></div>' +
      '<div class="ctfi-body" aria-live="polite"></div>';
    this.body = this.root.querySelector(".ctfi-body");
    this.pill = this.root.querySelector(".ctfi-pill");

    // goes right under the description, in the main column
    var anchor = modal.querySelector(".challenge-desc-panel");
    var main = modal.querySelector(".challenge-main");
    if (anchor && anchor.parentNode) anchor.parentNode.insertBefore(this.root, anchor.nextSibling);
    else if (main) main.appendChild(this.root);
    else modal.querySelector(".modal-body").appendChild(this.root);

    this.root.addEventListener("click", this.onClick.bind(this));
  }

  Panel.prototype.alive = function () {
    return document.body.contains(this.root);
  };

  Panel.prototype.clearTimers = function () {
    this.timers.forEach(function (t) { clearTimeout(t); clearInterval(t); });
    this.timers = [];
  };

  Panel.prototype.later = function (fn, ms) {
    var self = this;
    this.timers.push(setTimeout(function () { if (self.alive()) fn(); else self.clearTimers(); }, ms));
  };

  Panel.prototype.refresh = function () {
    var self = this;
    return api("GET", this.chalId).then(function (d) { self.show(d); }, function () {
      self.show({ ok: false, error: "Cannot reach the instance service." });
    });
  };

  Panel.prototype.show = function (d) {
    if (!this.alive()) return this.clearTimers();
    this.clearTimers();
    this.data = d;
    if (!d.ok) return this.renderError(d.error || "Something went wrong.");
    if (d.state === "noteam") return this.renderError(d.error, "fa-users", "noteam");
    if (d.state === "none") return this.renderNone();
    if (d.state === "starting") return this.renderRunning(true);
    if (d.state === "ready") return this.renderRunning(false);
    this.renderError("Unknown state.");
  };

  Panel.prototype.setState = function (state, label) {
    this.root.setAttribute("data-state", state);
    this.pill.textContent = label;
  };

  Panel.prototype.renderNone = function () {
    var ttl = (this.data && this.data.ttl) || 3600;
    this.setState("none", "offline");
    this.root.removeAttribute("data-low");
    this.body.innerHTML =
      '<p class="ctfi-lead">This challenge runs on a private instance for your team. ' +
      "Launch it to get your own target.</p>" +
      '<ul class="ctfi-meta">' +
      '<li><i class="fas fa-users" aria-hidden="true"></i>one per team</li>' +
      '<li><i class="far fa-clock" aria-hidden="true"></i>' + Math.round(ttl / 60) + " min lifetime</li>" +
      '<li><i class="fas fa-server" aria-hidden="true"></i>web + database</li>' +
      "</ul>" +
      '<button type="button" class="ctfi-btn ctfi-launch" data-act="start">' +
      '<i class="fas fa-power-off" aria-hidden="true"></i><span>Launch instance</span></button>';
  };

  Panel.prototype.renderRunning = function (starting) {
    var d = this.data;
    this.setState(starting ? "starting" : "ready", starting ? "booting" : "online");
    var ep =
      '<div class="ctfi-endpoints">' +
      '<div class="ctfi-ep"><span class="ctfi-ep-label">web</span>' +
      '<a class="ctfi-ep-value" href="' + esc(d.web) + '" target="_blank" rel="noopener">' + hostPort(d.web) + "</a>" +
      '<span class="ctfi-ep-actions">' +
      '<button type="button" class="ctfi-icon" data-act="copy" data-value="' + esc(d.web) + '" title="Copy">' +
      '<i class="far fa-copy" aria-hidden="true"></i><span class="sr-only">Copy</span></button>' +
      '<a class="ctfi-icon" href="' + esc(d.web) + '" target="_blank" rel="noopener" title="Open">' +
      '<i class="fas fa-arrow-up-right-from-square" aria-hidden="true"></i><span class="sr-only">Open</span></a>' +
      "</span></div>" +
      '<div class="ctfi-ep"><span class="ctfi-ep-label">db</span>' +
      '<code class="ctfi-ep-value">' + hostPort(d.db) + "</code>" +
      '<span class="ctfi-ep-actions">' +
      '<button type="button" class="ctfi-icon" data-act="copy" data-value="' + esc(d.db) + '" title="Copy">' +
      '<i class="far fa-copy" aria-hidden="true"></i><span class="sr-only">Copy</span></button>' +
      "</span></div></div>";

    if (starting) {
      this.root.removeAttribute("data-low");
      this.body.innerHTML =
        '<div class="ctfi-boot"><div class="ctfi-boot-line"><span>' +
        '<i class="fas fa-circle-notch fa-spin" aria-hidden="true"></i>&nbsp; booting containers&hellip;</span>' +
        "<small>usually 30&ndash;60 s</small></div>" +
        '<div class="ctfi-track"><b></b></div></div>' + ep;
      this.later(this.refresh.bind(this), POLL_STARTING_MS);
      return;
    }

    this.body.innerHTML = ep +
      '<div class="ctfi-foot"><div class="ctfi-life">' +
      '<div class="ctfi-life-line"><span>lifetime</span><span><strong class="ctfi-left"></strong> left</span></div>' +
      '<div class="ctfi-track"><b></b></div></div>' +
      '<button type="button" class="ctfi-btn ctfi-stop" data-act="stop">' +
      '<i class="fas fa-stop" aria-hidden="true"></i><span>Stop</span></button></div>';
    this.startCountdown();
    this.later(this.refresh.bind(this), RESYNC_READY_MS);
  };

  Panel.prototype.startCountdown = function () {
    var self = this;
    var ttl = this.data.ttl || 3600;
    var endAt = Date.now() + this.data.seconds_left * 1000;
    var left = this.root.querySelector(".ctfi-left");
    var tick = function () {
      if (!self.alive()) return self.clearTimers();
      var sec = Math.max(0, (endAt - Date.now()) / 1000);
      left.textContent = fmt(sec);
      self.root.style.setProperty("--ctfi-left", Math.min(100, (sec / ttl) * 100) + "%");
      if (sec <= LOW_SECONDS) self.root.setAttribute("data-low", "1");
      if (sec <= 0) self.refresh();
    };
    tick();
    this.timers.push(setInterval(tick, 1000));
  };

  Panel.prototype.renderError = function (msg, icon, state) {
    this.setState(state || "error", state === "noteam" ? "no team" : "error");
    var retry = state === "noteam" ? "" :
      '<button type="button" class="ctfi-btn ctfi-stop" data-act="retry">' +
      '<i class="fas fa-rotate-right" aria-hidden="true"></i><span>Retry</span></button>';
    this.body.innerHTML =
      '<p class="ctfi-msg"><i class="fas ' + (icon || "fa-triangle-exclamation") + '" aria-hidden="true"></i>' +
      "<span>" + esc(msg) + "</span></p>" + retry;
  };

  Panel.prototype.busy = function (btn, label) {
    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-circle-notch fa-spin" aria-hidden="true"></i><span>' + label + "</span>";
  };

  Panel.prototype.onClick = function (ev) {
    var btn = ev.target.closest("[data-act]");
    if (!btn || !this.root.contains(btn)) return;
    var self = this;
    var act = btn.getAttribute("data-act");

    if (act === "copy") return copyText(btn.getAttribute("data-value"), btn);
    if (act === "retry") { this.busy(btn, "Retrying"); return this.refresh(); }

    if (act === "start") {
      this.busy(btn, "Launching");
      return api("POST", this.chalId).then(function (d) { self.show(d); }, function () {
        self.show({ ok: false, error: "Cannot reach the instance service." });
      });
    }

    if (act === "stop") {
      // two-step: first click arms, second click within 3 s stops
      if (btn.getAttribute("data-confirm") !== "1") {
        btn.setAttribute("data-confirm", "1");
        btn.innerHTML = '<i class="fas fa-triangle-exclamation" aria-hidden="true"></i><span>Confirm</span>';
        setTimeout(function () {
          if (btn.isConnected && btn.getAttribute("data-confirm") === "1" && !btn.disabled) {
            btn.removeAttribute("data-confirm");
            btn.innerHTML = '<i class="fas fa-stop" aria-hidden="true"></i><span>Stop</span>';
          }
        }, 3000);
        return;
      }
      this.busy(btn, "Stopping");
      return api("DELETE", this.chalId).then(function (d) {
        if (d.ok) self.refresh(); else self.show(d);
      }, function () {
        self.show({ ok: false, error: "Cannot reach the instance service." });
      });
    }
  };

  /* ------------------------------------------------- challenge window ---- */
  function attach(modal) {
    var input = modal.querySelector("#challenge-id");
    if (!input || modal.getAttribute("data-ctfi") === input.value) return;
    var chalId = parseInt(input.value, 10);
    if (!chalId) return;
    modal.setAttribute("data-ctfi", input.value);

    api("GET", chalId).then(function (d) {
      if (!d || d.enabled === false) return;            // no instance for this challenge
      if (!modal.isConnected || modal.getAttribute("data-ctfi") !== String(chalId)) return;
      if (modal.querySelector(".ctfi")) return;
      new Panel(modal, chalId).show(d);
    }, function () { /* service down: stay silent on non-instance challenges */ });
  }

  function scan() {
    var modals = document.querySelectorAll(".challenge-modal, #challenge-window .modal-content");
    for (var i = 0; i < modals.length; i++) attach(modals[i]);
  }

  function boot() {
    scan();
    new MutationObserver(function () { scan(); }).observe(document.body, { childList: true, subtree: true });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
