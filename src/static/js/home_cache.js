// Home rows and title-page boxes: show what they had on the last visit at
// once, then refresh them in the background and swap fresh content in.
//
// Each row is a <div data-home-cache="name" hx-get=...>. Its HTML is kept
// in localStorage under a key for this user, login and language, so
// nobody sees another person's rows and a new login starts clean.
//
// - A row never goes back to grey placeholders once it has content: a
//   reply that is still a placeholder is finished out of sight, and only
//   the finished row replaces what is on screen.
// - A reply identical to what is on screen is not swapped in, so pictures
//   and scroll position stay put.
// - Rows refresh again when the page comes back into view after a while.
// - Logging out forgets every stored row on this device.
(function () {
  "use strict";

  var PREFIX = "th-home:";
  var MAX_AGE_MS = 3 * 24 * 60 * 60 * 1000;
  var REFRESH_AFTER_MS = 5 * 60 * 1000;
  var REFRESH_EVENT = "homerefresh";
  // Title pages keep their boxes too; the oldest go beyond this many
  var MAX_ENTRIES = 80;

  var holder = document.querySelector("[data-home-cache-key]");
  var key = holder && holder.getAttribute("data-home-cache-key");
  // The last reply each row showed, to skip swapping in the same again
  var shown = {};
  var lastRefresh = Date.now();

  function storage() {
    try {
      return window.localStorage;
    } catch (e) {
      return null;
    }
  }

  function storeKey(section) {
    return PREFIX + key + ":" + section.dataset.homeCache;
  }

  // A reply without the parts that differ on every request
  function sameness(html) {
    return html
      .replace(/(name="csrfmiddlewaretoken"\s+value=")[^"]*/g, "$1")
      .replace(/("X-CSRFToken":\s*")[^"]*/g, "$1")
      .trim();
  }

  function hasPlaceholder(el) {
    return !!el.querySelector(".th-skel");
  }

  function hasContent(section) {
    return section.children.length > 0 && !hasPlaceholder(section);
  }

  function staging(section, create) {
    var box = section.querySelector(":scope > [data-home-staging]");
    if (!box && create) {
      box = document.createElement("div");
      box.setAttribute("data-home-staging", "");
      box.hidden = true;
      section.appendChild(box);
    }
    return box;
  }

  // Forget the oldest stored parts when there are too many
  function trim(store) {
    var entries = [];
    forEachStored(store, function (name) {
      var at = 0;
      try {
        at = JSON.parse(store.getItem(name)).at || 0;
      } catch (e) {
        /* broken: oldest */
      }
      entries.push({ name: name, at: at });
    });
    if (entries.length <= MAX_ENTRIES) return;
    entries.sort(function (a, b) { return a.at - b.at; });
    for (var i = 0; i < entries.length - MAX_ENTRIES; i++) store.removeItem(entries[i].name);
  }

  function save(section) {
    var store = storage();
    if (!store || !key || hasPlaceholder(section)) return;
    var isNew = store.getItem(storeKey(section)) === null;
    if (isNew) trim(store);
    try {
      store.setItem(
        storeKey(section),
        JSON.stringify({
          at: Date.now(),
          html: section.innerHTML,
          shown: shown[section.dataset.homeCache] || null,
        }),
      );
    } catch (e) {
      /* full or blocked: the page works without it */
    }
  }

  function forEachStored(store, fn) {
    try {
      for (var i = store.length - 1; i >= 0; i--) {
        var name = store.key(i);
        if (name && name.indexOf(PREFIX) === 0) fn(name);
      }
    } catch (e) {
      /* ignore */
    }
  }

  function restore() {
    var store = storage();
    if (!store || !key) return;
    // Rows kept for another user, login, language or version
    forEachStored(store, function (name) {
      if (name.indexOf(PREFIX + key + ":") !== 0) store.removeItem(name);
    });
    var sections = document.querySelectorAll("[data-home-cache]");
    for (var i = 0; i < sections.length; i++) {
      var section = sections[i];
      try {
        var saved = JSON.parse(store.getItem(storeKey(section)) || "null");
        if (!saved || typeof saved.html !== "string") continue;
        if (Date.now() - saved.at > MAX_AGE_MS) continue;
        section.innerHTML = saved.html;
        shown[section.dataset.homeCache] = saved.shown || null;
      } catch (e) {
        /* a broken entry: keep the placeholder */
      }
    }
  }

  // Remember which row a request belongs to, before a swap can remove it
  document.addEventListener("htmx:beforeRequest", function (evt) {
    var elt = evt.detail && evt.detail.elt;
    var section = elt && elt.closest && elt.closest("[data-home-cache]");
    if (section && evt.detail.xhr) {
      evt.detail.xhr.thHomeSection = section;
      evt.detail.xhr.thHomeOwn = elt === section;
    }
  });

  // A row's own refresh: skip it when nothing changed, and finish a
  // placeholder reply out of sight while the old row stays on screen
  document.addEventListener("htmx:beforeSwap", function (evt) {
    var xhr = evt.detail.xhr;
    if (!xhr || !xhr.thHomeOwn || !evt.detail.shouldSwap) return;
    var section = xhr.thHomeSection;
    var name = section.dataset.homeCache;
    var reply = evt.detail.serverResponse || "";
    var replyId = sameness(reply);

    if (shown[name] === replyId && hasContent(section)) {
      evt.detail.shouldSwap = false;
      var old = staging(section, false);
      if (old) old.remove();
      save(section);
      return;
    }
    if (reply.indexOf("th-skel") !== -1 && hasContent(section)) {
      evt.detail.shouldSwap = false;
      var box = staging(section, true);
      box.innerHTML = reply;
      htmx.process(box);
      return;
    }
    var stale = staging(section, false);
    if (stale) stale.remove();
    shown[name] = replyId;
  });

  // Store a row after it refreshed, or after a button inside it changed it
  document.addEventListener("htmx:afterSettle", function (evt) {
    var xhr = evt.detail && evt.detail.xhr;
    var section = xhr && xhr.thHomeSection;
    if (!section || !section.isConnected) return;
    if (xhr.status < 200 || xhr.status >= 300) return;
    var box = staging(section, false);
    if (box) {
      if (hasPlaceholder(box)) return;
      // Finished out of sight: now it replaces the old row
      box.remove();
      section.replaceChildren.apply(section, Array.prototype.slice.call(box.childNodes));
      shown[section.dataset.homeCache] = null;
    } else if (!xhr.thHomeOwn) {
      // Changed from inside (a rating, a dismissed card): the next refresh
      // must swap in even if the server sends what it sent before
      shown[section.dataset.homeCache] = null;
    }
    save(section);
  });

  // Back on the page after a while: refresh every row in the background
  function refreshIfStale() {
    if (document.hidden || Date.now() - lastRefresh < REFRESH_AFTER_MS) return;
    lastRefresh = Date.now();
    var rows = document.querySelectorAll("[data-home-cache], [data-home-refresh]");
    for (var i = 0; i < rows.length; i++) htmx.trigger(rows[i], REFRESH_EVENT);
  }

  // Logging out forgets every stored row on this device
  document.addEventListener("submit", function (evt) {
    var form = evt.target;
    if (!form || !form.action || form.action.indexOf("logout") === -1) return;
    var store = storage();
    if (store) forEachStored(store, function (name) { store.removeItem(name); });
  });

  if (document.querySelector("[data-home-cache]")) {
    restore();
    document.addEventListener("visibilitychange", refreshIfStale);
    window.addEventListener("pageshow", function (evt) {
      if (evt.persisted) refreshIfStale();
    });
  }
})();
