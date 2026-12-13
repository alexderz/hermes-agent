(function () {
  "use strict";
  // model-routing dashboard tab: one card per subscription showing used percent, the pace delta
  // ("98%  P: -47%": minus = over pace) and a fuel-gauge health word; Antigravity gets its own card.
  // Colour is always paired with that word, and this tab never shows a pick or recommendation.
  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;
  const React = SDK.React;
  const h = React.createElement;
  const { useState, useEffect } = SDK.hooks;

  function fmtPct(v) { return v == null ? "–" : Math.round(v) + "%"; }

  function isAgy(c) { return !!(c && (c.id === "agy" || c.display_only)); }

  var HOT_PACE_DELTA = -14;
  var SHORT_WARN_LEFT = 15;
  var SHORT_MIN_LEFT = 3;
  var HEALTH_WORD = {
    ok: "ok", hot: "hot", benched: "benched", exhausted: "exhausted",
    paused: "paused", manual: "manual-only", disabled: "disabled",
    stale: "stale", error: "no data"
  };
  var HEALTH_CLASS = {
    ok: "mr-under", hot: "mr-over", benched: "mr-blocked", exhausted: "mr-blocked",
    paused: "mr-stale", manual: "mr-stale", disabled: "mr-stale", stale: "mr-stale", error: "mr-stale"
  };

  function shortLeftOf(c) {
    if (typeof c.short_left_percent === "number" && isFinite(c.short_left_percent)) return c.short_left_percent;
    if (typeof c.short_used_percent === "number" && isFinite(c.short_used_percent)) return 100 - c.short_used_percent;
    return null;
  }

  function healthOf(c) {
    if (c.health) return c.health;
    if (c.reason === "disabled") return "disabled";
    if (!c.fresh) return c.reason === "reading stale" ? "stale" : "error";
    if (c.reserve_only) return "manual";
    if (typeof c.used_percent === "number" && isFinite(c.used_percent) && c.used_percent >= 100) return "exhausted";
    if (c.summary && typeof c.summary.remaining_percent === "number" && isFinite(c.summary.remaining_percent) && c.summary.remaining_percent <= 0) return "exhausted";
    var left = shortLeftOf(c);
    if (left != null && left < SHORT_MIN_LEFT) return "benched";
    if (typeof c.pace_delta === "number" && isFinite(c.pace_delta) && c.pace_delta <= HOT_PACE_DELTA) return "hot";
    if (left != null && left <= SHORT_WARN_LEFT) return "hot";
    return "ok";
  }

  function healthClass(c) { return HEALTH_CLASS[healthOf(c)] || "mr-stale"; }
  function healthWord(c) { var key = healthOf(c); return HEALTH_WORD[key] || key; }

  function agyPercent(value) {
    if (typeof value !== "number" || !isFinite(value)) return "–";
    if (value > 0 && value < 1) return "<1%";
    return Math.round(value) + "%";
  }

  function agyTitle(c) {
    var summary = c.fresh ? c.summary : null;
    if (!c.fresh || !summary || typeof summary.remaining_percent !== "number" || !isFinite(summary.remaining_percent)) {
      return c.fresh
        ? "Antigravity has no weekly group reading. Other model groups are separate."
        : "Antigravity quota unavailable. Other model groups are separate.";
    }
    if (summary.remaining_percent === 0) {
      return "Antigravity " + summary.group_name + " weekly allowance is exhausted, 0% remaining. Other model groups are separate.";
    }
    var word = summary.window === "5h" ? "5-hour" : (summary.window || "weekly");
    return "Antigravity " + summary.group_name + " " + word + " " + agyPercent(summary.remaining_percent) +
      " remaining. Other model groups are separate.";
  }

  function agyChip(c) {
    var summary = c.fresh ? c.summary : null;
    var tag = summary && summary.tag ? " " + summary.tag : "";
    var health = healthWord(c);
    return h("span", { key: c.id, className: "mr-hchip " + healthClass(c), title: agyTitle(c) + " Status " + health + "." },
      "Ag" + tag + " " + agyPercent(summary && summary.remaining_percent));
  }

  function DisplayCard(props) {
    var c = props.card;
    var groups = c.fresh && c.groups ? c.groups : [];
    var lines = groups.map(function (group) {
      var bits = (group.buckets || []).map(function (bucket) {
        var word = bucket.window === "5h" ? "5-hour" : (bucket.window || "window");
        return word + " " + agyPercent(bucket.remaining_percent) + " remaining, resets " + (bucket.reset_label || "?");
      });
      var pace = typeof group.pace_delta === "number" && isFinite(group.pace_delta)
        ? " (P: " + (group.pace_delta > 0 ? "+" : "") + Math.round(group.pace_delta) + "%)"
        : "";
      var note = group.eligible === false && group.reason
        ? " [" + group.reason + "]"
        : (group.reserve_only ? " [" + (group.reason || "in reserve") + "]" : "");
      return group.name + " · " + (HEALTH_WORD[group.health || healthOf(group)] || healthOf(group)) +
        pace + (bits.length ? ": " + bits.join("; ") : "") + note;
    });
    return h("div", { className: "mr-card " + healthClass(c) },
      h("div", { className: "mr-head" },
        h("span", { className: "mr-name" }, "Antigravity"),
        h("span", { className: "mr-status" }, healthWord(c))),
      h("div", { className: "mr-sub" }, lines.length ? lines.join(" · ") : (c.reason || "quota unavailable")));
  }

  function Card(props) {
    const c = props.card;
    const delta = c.pace_delta == null ? "" : (c.pace_delta > 0 ? "+" : "") + Math.round(c.pace_delta) + "%";
    const shortLeft = shortLeftOf(c);
    return h("div", { className: "mr-card " + healthClass(c) },
      h("div", { className: "mr-head" },
        h("span", { className: "mr-name" }, c.name + " " + (c.plan || ""))),
      h("div", { className: "mr-main" },
        h("span", { className: "mr-used" }, fmtPct(c.used_percent)),
        h("span", { className: "mr-delta" }, "P: " + delta)),
      h("div", { className: "mr-status" }, healthWord(c) + (c.eligible || !c.reason ? "" : ": " + c.reason)),
      h("div", { className: "mr-sub" },
        "Week resets " + c.reset_label +
        (shortLeft != null ? " · 5-hour " + fmtPct(shortLeft) + " left" : "") +
        (c.pace_used_percent != null ? " · pace " + fmtPct(c.pace_used_percent) : "")));
  }

  function policyBlock(policy) {
    if (!policy) return null;
    var groups = Array.isArray(policy.role_groups) ? policy.role_groups : [];
    var pools = Object.keys(policy.pools || {}).filter(function (id) {
      var entry = policy.pools[id];
      return entry && entry.status && entry.status !== "normal";
    }).map(function (id) { return id + " " + policy.pools[id].status; });
    if (!groups.length && !pools.length && !policy.error) return null;
    return h("div", { className: "mr-policy", "data-policy": "roles" },
      h("h3", { className: "mr-title" }, "Role policy"),
      groups.map(function (group, idx) {
        return h("div", { key: "role-" + idx, className: "mr-sub", "data-policy-role": idx },
          group.roles.join(" / ") + " -> " + (group.model || "?"));
      }),
      pools.length ? h("div", { className: "mr-sub", "data-policy-pools": "1" }, "Pools: " + pools.join(" · ")) : null,
      policy.error ? h("div", { className: "mr-sub", "data-policy-error": "1" }, "Policy warning: " + policy.error) : null);
  }

  function UsagePage() {
    const [data, setData] = useState(null);
    const [err, setErr] = useState(null);
    useEffect(function () {
      let alive = true;
      function load() {
        SDK.fetchJSON("/api/plugins/model-routing/state")
          .then(function (d) { if (alive) { setData(d); setErr(null); } })
          .catch(function (e) { if (alive) setErr(String(e)); });
      }
      load();
      const t = setInterval(load, 60000);
      return function () { alive = false; clearInterval(t); };
    }, []);
    if (err) return h("div", { className: "mr-wrap" }, h("p", null, "Could not load usage: " + err));
    if (!data) return h("div", { className: "mr-wrap" }, h("p", null, "Loading usage…"));
    const o = data.openrouter || {};
    return h("div", { className: "mr-wrap" },
      h("h2", { className: "mr-title" }, "Subscription usage"),
      data.warning && data.warning.active
        ? h("div", { className: "mr-warn" }, "Warning: usage data unavailable for " + data.warning.subscriptions.join(", "))
        : null,
      h("div", { className: "mr-grid" }, (data.cards || []).map(function (c) {
        return h(isAgy(c) ? DisplayCard : Card, { key: c.id, card: c });
      })),
      h("div", { className: "mr-card mr-od" },
        h("div", { className: "mr-head" }, h("span", { className: "mr-name" }, "OpenRouter (pay per use)")),
        h("div", { className: "mr-main" }, h("span", { className: "mr-used" }, "$" + (o.week || 0).toFixed(2)),
          h("span", { className: "mr-delta" }, "this week")),
        h("div", { className: "mr-sub" }, "$" + (o.today || 0).toFixed(2) + " today · $" + (o.month || 0).toFixed(2) +
          " this month · balance $" + (o.balance || 0).toFixed(2))),
      policyBlock(data.policy),
      h("p", { className: "mr-foot" },
        "Fuel gauge only: it reports quota and never picks or switches a model. Read " +
        (data.written_at ? SDK.utils.isoTimeAgo(data.written_at) : "never") + "."));
  }

  // Compact meter: health dot + used % + pace sign per subscription, plus OpenRouter spend today.
  // Rendered as a footer line under the chat (chat:bottom) and in the sidebar footer (header-right).
  function Meter(props) {
    const [data, setData] = useState(null);
    useEffect(function () {
      let alive = true;
      function load() {
        SDK.fetchJSON("/api/plugins/model-routing/state")
          .then(function (d) { if (alive) setData(d); })
          .catch(function () {});
      }
      load();
      const t = setInterval(load, 60000);
      return function () { alive = false; clearInterval(t); };
    }, []);
    if (!data || !data.cards || !data.cards.length) return null;
    const SHORT = { claude: "Claude", codex: "GPT", supergrok: "Grok" };
    const o = data.openrouter || {};
    const items = data.cards.map(function (c) {
      if (isAgy(c)) return agyChip(c);
      const p = c.pace_delta == null ? "" : " P" + (c.pace_delta > 0 ? "+" : "") + Math.round(c.pace_delta);
      return h("span", { key: c.id, className: "mr-hchip " + healthClass(c), title: c.name + ": " + healthWord(c) },
        h("span", { className: "mr-dot" }), (SHORT[c.id] || c.name) + " " + fmtPct(c.used_percent) + p);
    });
    items.push(h("span", { key: "or", className: "mr-hchip", title: "OpenRouter spend today" }, "OR $" + (o.today || 0).toFixed(2)));
    return h("a", { href: (window.__HERMES_BASE_PATH__ || "") + "/usage-routing",
      className: "mr-header" + (props && props.footer ? " mr-footer" : ""), "aria-label": "Subscription usage" }, items);
  }
  function FooterMeter() { return h(Meter, { footer: true }); }
  function SidebarMeter() { return h(Meter, { footer: false }); }

  window.__HERMES_PLUGINS__.register("model-routing", UsagePage);
  if (window.__HERMES_PLUGINS__.registerSlot) {
    window.__HERMES_PLUGINS__.registerSlot("model-routing", "chat:bottom", FooterMeter);
    window.__HERMES_PLUGINS__.registerSlot("model-routing", "header-right", SidebarMeter);
  }
})();
