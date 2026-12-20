const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const agentURL = "https://gemini.google.com/agent";

async function verify(page) {
  assert.equal(page.url(), agentURL, "Gemini Agent route required");
  await page.getByRole("heading", { name: "Agent", exact: true })
    .getByRole("button", { name: /^Agent, .*activit/i }).waitFor({ timeout: 10000 });
  await page.getByRole("log").waitFor({ timeout: 5000 });
}

async function deliver(page, prompt, timeout = 360000) {
  const tag = prompt.match(/\bAR-[a-f0-9]{12}\b/)?.[0];
  assert(tag && prompt.startsWith("One-time read-only test."));
  await verify(page);
  const log = page.getByRole("log");
  assert.equal(await log.getByText(tag).count(), 0, "Already sent");
  const box = page.getByRole("textbox", { name: /^(Demandez à Gemini|Ask Gemini)$/i });
  assert.equal((await box.innerText()).trim(), "", "Existing draft");
  await box.fill(prompt);
  await verify(page);
  await page.getByRole("button", { name: /^(Envoyer un message|Send message)$/i }).click();
  const reply = log.getByText(new RegExp("^" + tag + " [^|]+\\|.+$"));
  await reply.waitFor({ timeout });
  await verify(page);
  return (await reply.innerText()).trim();
}

async function main(url, profile) {
  assert(/^http:\/\/127\.0\.0\.1:\d+\/[\w-]{32}$/.test(url), "Expected probe URL");
  assert(profile, "Supply a dedicated profile outside the repository");
  const context = await chromium.launchPersistentContext(profile, { channel: "chrome", headless: false });
  try {
    const agent = await context.newPage();
    await agent.goto(agentURL);
    await agent.getByRole("heading", { name: "Agent", exact: true }).waitFor({ timeout: 120000 });
    await verify(agent);
    const relay = await context.newPage();
    await relay.goto(url);
    const prompt = await relay.locator("main p").innerText();
    const result = await deliver(agent, prompt);
    await relay.getByLabel("Agent reply").fill(result);
    await relay.getByRole("button", { name: "Return result" }).click();
    await relay.getByText("Received", { exact: true }).waitFor();
  } finally {
    await context.close();
  }
}
module.exports = { deliver, verify };
if (require.main === module) main(...process.argv.slice(2)).catch(error => {
  console.error(error.name, "Probe stopped. Check Agent activity before retrying.");
  process.exitCode = 1;
});
