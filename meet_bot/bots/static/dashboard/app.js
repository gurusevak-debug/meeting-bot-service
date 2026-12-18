/* Dashboard polling and audio seeking (design §9; Req 19.6, 19.8, 21.2-21.6).
   Plain DOM: no framework, no build step. */
(function () {
  "use strict";

  var ERROR_LIMIT = 3;              // after this many failures, back off
  var BACKOFF_MS = 30000;

  function poll(region) {
    var url = region.getAttribute("data-poll");
    var interval = parseInt(region.getAttribute("data-interval"), 10) || 10000;
    var errors = 0;
    var timer = null;

    function schedule(delay) {
      window.clearTimeout(timer);
      timer = window.setTimeout(tick, delay);
    }

    function tick() {
      if (document.hidden) {        // Req 19.6: pause while the tab is hidden
        schedule(interval);
        return;
      }
      window.fetch(url, {headers: {"X-Requested-With": "fetch"},
                         credentials: "same-origin"})
        .then(function (response) {
          if (!response.ok) { throw new Error("HTTP " + response.status); }
          return response.text();
        })
        .then(function (html) {
          errors = 0;
          var before = stateOf(region);
          region.innerHTML = html;
          var after = stateOf(region);
          if (region.hasAttribute("data-state-region") && before && after &&
              before !== after) {
            onStateChange(after);
          }
          schedule(interval);
        })
        .catch(function () {
          errors += 1;
          schedule(errors >= ERROR_LIMIT ? BACKOFF_MS : interval);
        });
    }

    schedule(interval);
  }

  function stateOf(region) {
    var node = region.querySelector("[data-state]");
    return node ? node.getAttribute("data-state") : null;
  }

  function announce(text) {
    var region = document.getElementById("announce");
    if (region) { region.textContent = text; }
  }

  function onStateChange(state) {
    if (state !== "final") { return; }
    var panel = document.getElementById("transcript-panel");
    if (!panel) {
      announce("Final transcript ready. Reload to see it.");
      return;
    }
    window.fetch(panel.getAttribute("data-transcript-url"),
                 {credentials: "same-origin"})
      .then(function (response) { return response.text(); })
      .then(function (html) {
        panel.innerHTML = html;                       // Req 21.4
        announce("Final transcript ready.");
      })
      .catch(function () { announce("Final transcript ready. Reload to see it."); });
  }

  function seek(event) {
    var button = event.target.closest("button[data-seek-ms]");
    if (!button) { return; }
    var player = document.querySelector(
      'audio[data-rec="' + button.getAttribute("data-seek-rec") + '"]') ||
      document.querySelector("audio");
    if (!player) { return; }
    player.currentTime = parseInt(button.getAttribute("data-seek-ms"), 10) / 1000;
    var playing = player.play();
    if (playing && playing.catch) { playing.catch(function () {}); }
  }

  document.addEventListener("DOMContentLoaded", function () {
    var regions = document.querySelectorAll("[data-poll]");
    for (var i = 0; i < regions.length; i += 1) { poll(regions[i]); }
    document.addEventListener("click", seek);
  });
}());
