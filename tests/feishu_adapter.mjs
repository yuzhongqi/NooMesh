import assert from "node:assert/strict";

let hooks, tick, claimed = null, failSend = false;
const sid = "copilot-session";
const handlers = {}, sent = [], replies = [];
let teams = 0;
function setInterval(fn) { tick = fn; }
async function joinSession(options) {
    hooks = options.hooks;
    return {
        on(event, handler) { handlers[event] = handler; },
        async send({ prompt }) {
            if (failSend) throw new Error("sensitive error");
            sent.push(prompt);
            await hooks.onUserPromptSubmitted({ sessionId: sid, prompt });
        },
    };
}
async function runLlr(args, body) {
    if (args[0] === "inbox-heartbeat" && !args.includes("--heartbeat-only")) {
        assert.ok(args.includes("--feishu-capable"));
        const result = claimed;
        claimed = null;
        return result;
    }
    if (args[0] === "feishu-reply") replies.push({ args, text: body.text });
    if (args[0].startsWith("relay-")) teams++;
    return {};
}

// ADAPTER

const info = { sessionId: sid };
const request = { source: "feishu", message_id: "feishu:m1", status: "CLAIMED", prompt: "手机指令" };
claimed = request;
await hooks.onSessionStart(info);
await tick();
assert.deepEqual(sent, [request.prompt]);
handlers["assistant.message"]({ data: { content: "结果" } });
await hooks.onAgentStop(info);
assert.deepEqual(replies, [{ args: ["feishu-reply", "--session", sid, "--message-id", "feishu:m1"], text: "结果" }]);
assert.equal(teams, 0);
claimed = { ...request, message_id: "feishu:m2" };
failSend = true;
await tick();
assert.match(replies[1].text, /未能接收/);
assert.equal(teams, 0);
failSend = false;
claimed = { ...request, message_id: "feishu:m3" };
await tick();
await hooks.onUserPromptSubmitted({ ...info, prompt: "local prompt" });
handlers["assistant.message"]({ data: { content: "private" } });
await hooks.onAgentStop(info);
assert.equal(replies.length, 3);
assert.match(replies[2].text, /已停止转发/);
assert.equal(teams, 1);
