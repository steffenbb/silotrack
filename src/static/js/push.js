// Push notifications on this device: Alpine data for the on/off controls.
// Needs the page to set window.TH_PUSH = { key, subscribe, unsubscribe, test, csrf }.
(function () {
  function keyBytes(base64) {
    const padded = (base64 + "=".repeat((4 - (base64.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(padded);
    return Uint8Array.from(raw, (char) => char.charCodeAt(0));
  }

  async function post(url, body) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": window.TH_PUSH.csrf },
      body: JSON.stringify(body || {}),
      credentials: "same-origin",
    });
    if (!response.ok) throw new Error("server " + response.status);
    return response.json();
  }

  async function registration() {
    return navigator.serviceWorker.register("/serviceworker.js", { scope: "/" })
      .then(() => navigator.serviceWorker.ready);
  }

  window.thPush = function (options) {
    const ua = navigator.userAgent || "";
    const ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
    const installed = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
    const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
    const KEY = "th-push-dismissed";
    const prompt = Boolean(options && options.prompt);
    return {
      // unsupported | install | denied | off | on | working
      state: "working",
      message: "",
      show: true,
      async init() {
        if (prompt) {
          let dismissed = false;
          try { dismissed = localStorage.getItem(KEY) === "1"; } catch (e) {}
          // The Home prompt: only where it can work, and until closed
          // Phones: in the installed app, or Android's browser
          const phone = installed || /Android/.test(ua);
          if (dismissed || !supported || !phone || Notification.permission !== "default") {
            this.show = false;
            return;
          }
        }
        if (ios && !installed) { this.state = "install"; return; }
        if (!supported) { this.state = "unsupported"; return; }
        if (Notification.permission === "denied") { this.state = "denied"; return; }
        try {
          const reg = await registration();
          const subscription = await reg.pushManager.getSubscription();
          this.state = subscription ? "on" : "off";
          // Keep the server's copy current (it may have been dropped)
          if (subscription) post(window.TH_PUSH.subscribe, subscription.toJSON()).catch(() => {});
        } catch (error) {
          this.state = "off";
        }
      },
      async enable() {
        this.state = "working";
        this.message = "";
        try {
          const permission = await Notification.requestPermission();
          if (permission !== "granted") {
            this.state = permission === "denied" ? "denied" : "off";
            return;
          }
          const reg = await registration();
          const subscription = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: keyBytes(window.TH_PUSH.key),
          });
          await post(window.TH_PUSH.subscribe, subscription.toJSON());
          this.state = "on";
          this.message = window.TH_PUSH.text.on;
          if (prompt) { setTimeout(() => { this.show = false; }, 2500); }
        } catch (error) {
          this.state = "off";
          this.message = window.TH_PUSH.text.failed + error.message;
        }
      },
      async disable() {
        this.state = "working";
        try {
          const reg = await registration();
          const subscription = await reg.pushManager.getSubscription();
          if (subscription) {
            await post(window.TH_PUSH.unsubscribe, { endpoint: subscription.endpoint });
            await subscription.unsubscribe();
          }
          this.state = "off";
          this.message = window.TH_PUSH.text.off;
        } catch (error) {
          this.state = "on";
          this.message = window.TH_PUSH.text.failed + error.message;
        }
      },
      async test() {
        this.message = window.TH_PUSH.text.sending;
        try {
          const result = await post(window.TH_PUSH.test);
          this.message = result.sent ? window.TH_PUSH.text.sent : window.TH_PUSH.text.none;
        } catch (error) {
          this.message = window.TH_PUSH.text.failed + error.message;
        }
      },
      dismiss() {
        try { localStorage.setItem(KEY, "1"); } catch (e) {}
        this.show = false;
      },
    };
  };
})();
