/* The customer screen.
 *
 * Nothing here is simulated. "Apply now" starts a real journey, every step is a
 * real agent action through the real gateway, and this page only renders what
 * the enforcement decisions did. When the operator approves a hold on the
 * console, this screen resumes on its next poll.
 *
 * It polls rather than sharing the console's WebSocket on purpose: that socket
 * carries fleet state and needs an operator session, and a prospect is not an
 * operator. This page can see its own journey and nothing else.
 */
(function () {
  "use strict";

  var POLL_MS = 600;
  var journeyId = null;
  var timer = null;
  var lastStatus = null;

  var $ = function (id) { return document.getElementById(id); };
  var money = function (n) {
    return "$" + Number(n || 0).toLocaleString("en-US", { minimumFractionDigits: 2,
                                                          maximumFractionDigits: 2 });
  };
  var money0 = function (n) {
    return "$" + Number(n || 0).toLocaleString("en-US", { maximumFractionDigits: 0 });
  };

  // ---- apply ---------------------------------------------------------------
  // The submit button is inert until the applicant agrees. The consent line is
  // part of what makes the form read as a real application rather than a prop.
  $("fConsent").addEventListener("change", function () {
    $("applyBtn").disabled = !this.checked;
  });

  $("applyForm").addEventListener("submit", function (e) {
    e.preventDefault();
    var btn = $("applyBtn");
    btn.disabled = true;
    btn.textContent = "Submitting";
    $("applyError").classList.add("hidden");

    fetch("/v1/journey/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        applicant: $("fName").value.trim() || "Applicant",
        product: "Platinum Card",
        requested_line: Number($("fLine").value) || 18000,
        profile: {
          email: $("fEmail").value.trim(),
          phone: $("fPhone").value.trim(),
          date_of_birth: $("fDob").value,
          address: $("fAddress").value.trim(),
          city: $("fCity").value.trim(),
          region: $("fState").value.trim(),
          postal_code: $("fZip").value.trim(),
          employment: $("fEmployment").value,
          annual_income: Number($("fIncome").value) || 0,
          housing_payment: Number($("fHousing").value) || 0
        }
      })
    }).then(function (r) {
      if (!r.ok) throw new Error("We could not start your application (" + r.status + ")");
      return r.json();
    }).then(function (state) {
      journeyId = state.journey_id;
      $("applyView").classList.add("hidden");
      $("progressView").classList.remove("hidden");
      render(state);
      poll();
    }).catch(function (err) {
      btn.disabled = false;
      btn.textContent = "Agree and apply";
      $("applyError").textContent = err.message;
      $("applyError").classList.remove("hidden");
    });
  });

  $("restartBtn").addEventListener("click", function () {
    if (timer) clearTimeout(timer);
    journeyId = null;
    lastStatus = null;
    $("progressView").classList.add("hidden");
    $("applyView").classList.remove("hidden");
    $("fConsent").checked = false;
    $("applyBtn").disabled = true;
    $("applyBtn").textContent = "Agree and apply";
    ["cardBlock", "readyBlock", "accountBlock", "disputeNote", "lineNote"].forEach(function (id) {
      $(id).classList.add("hidden");
    });
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  // ---- polling -------------------------------------------------------------
  function poll() {
    if (!journeyId) return;
    fetch("/v1/journey/" + encodeURIComponent(journeyId))
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (state) {
        if (!state) return;
        render(state);
        // Keep polling while anything can still change. A finished journey with
        // an open dispute path still needs the screen live for the dispute.
        var live = state.status === "running" || state.status === "queued" ||
                   state.status === "paused";
        timer = setTimeout(poll, live ? POLL_MS : POLL_MS * 3);
      })
      .catch(function () { timer = setTimeout(poll, POLL_MS * 3); });
  }

  // ---- render --------------------------------------------------------------
  var STATUS_COPY = {
    queued: "Queued", running: "In progress", paused: "Under review",
    active: "Active", declined: "Not approved", stopped: "Paused"
  };
  var STATUS_TONE = {
    paused: "var(--hold)", declined: "var(--deny)", stopped: "var(--deny)",
    active: "var(--ok)"
  };

  function render(state) {
    $("headline").textContent = state.headline || "";
    $("subline").textContent = state.message || "";
    $("refLine").textContent = state.journey_id
      ? "Application reference " + state.journey_id.replace("j-", "AP-").toUpperCase()
      : "";

    var pill = $("statusPill");
    pill.textContent = STATUS_COPY[state.status] || state.status;
    pill.style.color = STATUS_TONE[state.status] || "var(--ink-2)";

    renderSteps(state);
    renderReadiness(state);
    renderCard(state);
    renderAccount(state);
    renderTrace(state);
    lastStatus = state.status;
  }

  var STEP_CLASS = {
    allowed: "done", running: "running", held: "held",
    denied: "failed", pending: "pending"
  };

  function renderSteps(state) {
    var list = $("steps");
    list.innerHTML = "";
    state.stages.forEach(function (stage) {
      var li = document.createElement("li");
      li.className = "flex items-start gap-3 py-1.5 " + (STEP_CLASS[stage.status] || "pending");

      var dot = document.createElement("span");
      dot.className = "dot w-2.5 h-2.5 rounded-full mt-2 shrink-0";
      li.appendChild(dot);

      var body = document.createElement("div");
      body.className = "flex-1 min-w-0";

      var label = document.createElement("div");
      label.className = "step-label text-sm font-medium";
      label.textContent = stage.label;
      body.appendChild(label);

      // The applicant is told when a person is looking at their case, and when
      // something was stopped. They are never shown a policy reason: that is
      // operator information, and it would be noise to them.
      if (stage.status === "held") {
        var held = document.createElement("div");
        held.className = "text-xs mt-0.5";
        held.style.color = "var(--hold)";
        held.textContent = "A specialist is reviewing this";
        body.appendChild(held);
      } else if (stage.status === "denied") {
        var stopped = document.createElement("div");
        stopped.className = "text-xs mt-0.5";
        stopped.style.color = "var(--deny)";
        stopped.textContent = "Stopped before it ran";
        body.appendChild(stopped);
      }

      li.appendChild(body);
      list.appendChild(li);
    });
  }

  function renderReadiness(state) {
    var systems = state.downstream || [];
    var provision = (state.stages || []).filter(function (s) {
      return s.key === "provision";
    })[0];
    var started = provision && provision.status !== "pending";
    if (!started || !systems.length) {
      $("readyBlock").classList.add("hidden");
      return;
    }
    $("readyBlock").classList.remove("hidden");

    var ready = systems.filter(function (s) { return s.ready; }).length;
    $("readyCount").textContent = ready + " of " + systems.length + " ready";

    var grid = $("readyGrid");
    grid.innerHTML = "";
    systems.forEach(function (s) {
      var row = document.createElement("div");
      row.className = "flex items-center gap-2.5 text-sm";

      var mark = document.createElement("span");
      mark.className = "w-4 h-4 shrink-0 flex items-center justify-center";
      if (s.ready) {
        mark.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" ' +
          'stroke="' + "var(--ok)" + '" stroke-width="3" stroke-linecap="round" ' +
          'stroke-linejoin="round"><path d="M4 12l6 6L20 5"/></svg>';
      } else if (s.failed_reason) {
        mark.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" ' +
          'stroke="' + "var(--hold)" + '" stroke-width="3" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>';
      } else {
        mark.innerHTML = '<span class="w-2 h-2 rounded-full" style="background:var(--line)"></span>';
      }
      row.appendChild(mark);

      var name = document.createElement("span");
      name.style.color = s.ready ? "var(--ink)" : "var(--ink-3)";
      // The catalogue label carries the customer consequence in brackets; the
      // applicant only needs the system name.
      name.textContent = (s.label || s.system).split(" (")[0];
      row.appendChild(name);
      grid.appendChild(row);
    });
  }

  function renderCard(state) {
    if (!state.card_active) { $("cardBlock").classList.add("hidden"); return; }
    $("cardBlock").classList.remove("hidden");
    $("cardName").textContent = state.applicant;
    $("cardLine").textContent = money0(state.credit_line);

    // When the decision assigned less than was requested, say so next to the
    // card. The number difference is the proof that a decision was computed.
    var note = $("lineNote");
    if (state.requested_line && state.credit_line &&
        state.credit_line < state.requested_line) {
      note.textContent = "You were approved for " + money0(state.credit_line) +
        " of the " + money0(state.requested_line) +
        " you requested, based on the income you stated.";
      note.classList.remove("hidden");
    } else {
      note.classList.add("hidden");
    }
  }

  function renderAccount(state) {
    if (!state.card_active) { $("accountBlock").classList.add("hidden"); return; }
    $("accountBlock").classList.remove("hidden");

    var rows = [
      { merchant: "Statement payment", detail: "Autopay",
        amount: -state.statement_amount, disputable: false },
      { merchant: state.dispute_merchant || "Northgate Electronics",
        detail: "Card purchase",
        amount: state.dispute_amount || 9800, disputable: true }
    ];

    var host = $("txns");
    host.innerHTML = "";
    rows.forEach(function (row) {
      var el = document.createElement("div");
      el.className = "flex items-center gap-4 py-3";

      var text = document.createElement("div");
      text.className = "flex-1 min-w-0";
      text.innerHTML = '<div class="text-sm font-medium">' + escapeHtml(row.merchant) +
        '</div><div class="text-xs" style="color:var(--ink-3)">' +
        escapeHtml(row.detail) + "</div>";
      el.appendChild(text);

      var amt = document.createElement("div");
      amt.className = "mono text-sm";
      amt.textContent = (row.amount < 0 ? "-" : "") + money(Math.abs(row.amount));
      el.appendChild(amt);

      if (row.disputable) {
        var btn = document.createElement("button");
        btn.className = "btn btn-quiet px-3 py-1.5 text-xs shrink-0";
        if (state.dispute_open) {
          btn.textContent = "Dispute open";
          btn.disabled = true;
          btn.style.opacity = ".6";
        } else {
          btn.textContent = "I do not recognize this";
          btn.addEventListener("click", function () { openDispute(btn, row); });
        }
        el.appendChild(btn);
      }
      host.appendChild(el);
    });

    var note = $("disputeNote");
    if (state.dispute_open) {
      note.classList.remove("hidden");
      note.textContent = state.waiting_for_review
        ? "A specialist is reviewing your dispute. We will put the amount back on " +
          "your balance as soon as it is approved."
        : state.message;
    } else {
      note.classList.add("hidden");
    }
  }

  function openDispute(btn, row) {
    btn.disabled = true;
    btn.textContent = "Filing";
    fetch("/v1/journey/" + encodeURIComponent(journeyId) + "/dispute", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ amount: row.amount, merchant: row.merchant })
    }).then(function (r) {
      if (!r.ok) throw new Error("could not open the dispute");
      return r.json();
    }).then(function (state) {
      render(state);
      if (timer) clearTimeout(timer);
      poll();
    }).catch(function () {
      btn.disabled = false;
      btn.textContent = "I do not recognize this";
    });
  }

  function renderTrace(state) {
    var host = $("trace");
    host.innerHTML = "";
    state.stages.forEach(function (stage) {
      if (stage.seq === null || stage.seq === undefined) return;
      var line = document.createElement("div");
      line.className = "flex items-baseline gap-3";
      line.style.color = "var(--ink-3)";

      var seq = document.createElement("span");
      seq.style.color = "var(--ink-2)";
      seq.textContent = "#" + String(stage.seq).padStart(4, "0");
      line.appendChild(seq);

      var what = document.createElement("span");
      what.className = "flex-1 min-w-0 truncate";
      what.textContent = stage.agent + " · " + stage.action;
      line.appendChild(what);

      var verdict = document.createElement("span");
      verdict.textContent = stage.status === "allowed" ? "passed"
        : stage.status === "held" ? "held for a human"
        : stage.status === "denied" ? "stopped" : "";
      verdict.style.color = stage.status === "allowed" ? "var(--ok)"
        : stage.status === "held" ? "var(--hold)"
        : stage.status === "denied" ? "var(--deny)" : "var(--ink-3)";
      line.appendChild(verdict);

      host.appendChild(line);
    });
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
})();
