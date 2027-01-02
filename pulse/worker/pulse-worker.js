const EVENTS = new Set(["down", "recovered", "controller_unavailable", "controller_recovered"]);

function subjectFor(event) {
  const group = event.group || "unknown";
  const labels = {
    down: group + " Down",
    recovered: group + " 已恢复",
    controller_unavailable: "mihomo 控制器不可用",
    controller_recovered: "mihomo 控制器已恢复",
  };
  return "pulse: " + (labels[event.event] || event.event);
}

async function seen(key) {
  const hit = await caches.default.match(new Request("https://status.example.com/pulse/dedupe/" + encodeURIComponent(key)));
  return Boolean(hit);
}

async function mark(key) {
  await caches.default.put(
    new Request("https://status.example.com/pulse/dedupe/" + encodeURIComponent(key)),
    new Response("1", { headers: { "Cache-Control": "max-age=86400" } }),
  );
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method !== "POST" || url.pathname !== "/pulse") {
      return new Response("not found", { status: 404 });
    }
    const auth = request.headers.get("Authorization") || "";
    if (!env.PULSE_WEBHOOK_SECRET || auth !== "Bearer " + env.PULSE_WEBHOOK_SECRET) {
      return new Response("unauthorized", { status: 401 });
    }

    let event;
    try {
      event = await request.json();
    } catch {
      return new Response("bad json", { status: 400 });
    }
    if (!event || typeof event !== "object" || !EVENTS.has(event.event)) {
      return new Response("bad event", { status: 400 });
    }

    const base = [event.source || "", event.group || "", event.event || "", event.checked_at || ""].join("|");
    const mailKey = "mail|" + base;
    const forwardKey = "forward|" + base;

    let mailOk = await seen(mailKey);
    let forwardOk = await seen(forwardKey);
    let mailError = null;
    let forwardError = null;

    if (!mailOk) {
      try {
        await env.EMAIL.send({
          from: { email: env.ALERT_FROM, name: "My Pulse" },
          to: env.ALERT_TO,
          subject: subjectFor(event),
          text: JSON.stringify(event, null, 2),
        });
        mailOk = true;
        await mark(mailKey);
      } catch (error) {
        mailError = error && error.code ? String(error.code) : "send_failed";
      }
    }

    if (!forwardOk) {
      if (!env.ROUTINE_WEBHOOK_SECRET || !env.ROUTINE_WEBHOOK_URL) {
        forwardError = "forward_not_configured";
      } else {
        try {
          const resp = await fetch(env.ROUTINE_WEBHOOK_URL, {
            method: "POST",
            headers: {
              "content-type": "application/json",
              authorization: "Bearer " + env.ROUTINE_WEBHOOK_SECRET,
            },
            body: JSON.stringify(event),
          });
          forwardOk = resp.ok;
          if (resp.ok) await mark(forwardKey);
          else forwardError = "http_" + resp.status;
        } catch {
          forwardError = "forward_failed";
        }
      }
    }

    const ok = mailOk && forwardOk;
    return Response.json(
      { ok, mail: mailOk, forward: forwardOk, mailError, forwardError },
      { status: ok ? 200 : 502 },
    );
  },
};
