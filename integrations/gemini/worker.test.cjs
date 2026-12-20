const { test } = require("node:test");
const assert = require("node:assert/strict");
const { deliver } = require("./worker.cjs");
const prompt = "One-time read-only test. AR-123456789abc";
const reply = "AR-123456789abc Example Domain | Example Domains";

function fixture({ route = "agent", activity = true, draft = "", duplicate = false } = {}) {
  const state = { sends: 0 };
  const page = {
    url: () => "https://gemini.google.com/" + route,
    getByRole(role, opts) {
      if (role === "heading") return page;
      if (role === "textbox") return {
        innerText: async () => draft,
        fill: async text => assert.equal(text, prompt)
      };
      if (role === "log") return {
        waitFor: async () => {},
        getByText: pattern => ({
          count: async () => Number(duplicate),
          waitFor: async () => {
            assert(!pattern.test(prompt));
            assert(!pattern.test("Checking both pages now."));
            assert(pattern.test(reply));
          },
          innerText: async () => reply
        })
      };
      return {
        waitFor: async () => assert(activity && opts.name.test("Agent, ouvrir l'activité")),
        click: async () => { state.sends++; }
      };
    }
  };
  return { state, page };
}

for (const config of [{route:"app"}, {activity:false}, {draft:"unfinished"}, {duplicate:true}]) {
  test("blocks " + JSON.stringify(config), async () => {
    const { page, state } = fixture(config);
    await assert.rejects(deliver(page, prompt));
    assert.equal(state.sends, 0);
  });
}
test("only returns the correlated answer", async () => {
  const { page, state } = fixture();
  assert.equal(await deliver(page, prompt), reply);
  assert.equal(state.sends, 1);
});
