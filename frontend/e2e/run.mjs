import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { setTimeout as delay } from "node:timers/promises";

const frontend = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const root = resolve(frontend, "..");
const localPython = resolve(root, ".venv/bin/python");
const python = process.env.PYTHON || (existsSync(localPython) ? localPython : "python");
const children = [];

function command(program, args, options = {}) {
  const child = spawn(program, args, { cwd: frontend, env: process.env, ...options });
  children.push(child);
  return child;
}
async function run(program, args, options) {
  const child = command(program, args, { stdio: "inherit", ...options });
  const code = await new Promise((ok, fail) => {
    child.once("error", fail); child.once("exit", ok);
  });
  if (code !== 0) throw new Error(`${program} exited with ${code}`);
}
async function server(program, args, pattern, options) {
  const child = command(program, args, options);
  let output = "";
  const port = await new Promise((ok, fail) => {
    const timer = setTimeout(() => fail(new Error(`Server readiness timed out:\n${output}`)), 120_000);
    const done = (error, value) => { clearTimeout(timer); if (error) fail(error); else ok(value); };
    child.once("error", (error) => done(error));
    child.once("exit", (code) => done(new Error(`Server exited with ${code}:\n${output}`)));
    const read = (data) => {
      output = (output + data).slice(-12_000);
      const match = pattern.exec(output); if (match) done(null, Number(match[1]));
    };
    child.stdout.on("data", read); child.stderr.on("data", read);
  });
  return { child, port };
}
async function ready(url, child) {
  for (let attempt = 0; attempt < 120; attempt++) {
    if (child.exitCode !== null) throw new Error("Owned server stopped before readiness.");
    try { if ((await fetch(url, { signal: AbortSignal.timeout(2000) })).ok) return; }
    catch (error) { if (attempt === 119) throw error; }
    await delay(250);
  }
  throw new Error(`Readiness failed: ${url}`);
}
async function stop() {
  await Promise.all(children.filter((child) => child.pid !== undefined && child.exitCode === null && child.signalCode === null).map(async (child) => {
    const stopped = new Promise((ok) => child.once("exit", ok));
    child.kill("SIGTERM");
    const timer = setTimeout(() => child.kill("SIGKILL"), 10_000);
    await stopped; clearTimeout(timer);
  }));
}
for (const signal of ["SIGINT", "SIGTERM"]) process.once(signal, () => { void stop().finally(() => process.exit(1)); });
try {
  const backend = await server(python, ["-m", "frontend.e2e.backend"], /E2E_API_PORT=(\d+)/, { cwd: root });
  await ready(`http://127.0.0.1:${backend.port}/health`, backend.child);
  const env = { ...process.env, BACKEND_URL: `http://127.0.0.1:${backend.port}`, NEXT_TELEMETRY_DISABLED: "1" };
  await run(process.execPath, ["node_modules/next/dist/bin/next", "build"], { env });
  const ui = await server(process.execPath, ["node_modules/next/dist/bin/next", "start", "--hostname", "127.0.0.1", "--port", "0"], /http:\/\/127\.0\.0\.1:(\d+)/, { env });
  const url = `http://127.0.0.1:${ui.port}`;
  await ready(`${url}/login`, ui.child);
  await run(process.execPath, ["node_modules/@playwright/test/cli.js", "test", "--trace", "off", ...process.argv.slice(2)], { env: { ...env, PLAYWRIGHT_BASE_URL: url } });
} catch (error) {
  console.error(error instanceof Error ? error.message : error);
  process.exitCode = 1;
} finally {
  await stop();
}
