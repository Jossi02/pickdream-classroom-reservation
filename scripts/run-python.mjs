#!/usr/bin/env node
// Resolves the project's Python interpreter on Windows, macOS, and Linux.
//
// npm scripts cannot hardcode a venv path: "functions\venv\Scripts\python.exe"
// works in cmd.exe but POSIX shells treat the backslashes as escapes and
// collapse it into a single unresolvable token. This resolver picks the venv
// interpreter for whichever platform is running and falls back to the system
// Python when no venv is present.
//
// Usage: node scripts/run-python.mjs -m unittest discover -s functions/tests -v

import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";

const root = process.cwd();

const candidates = [
  path.join(root, "functions", "venv", "Scripts", "python.exe"), // Windows venv
  path.join(root, "functions", "venv", "bin", "python"), // macOS / Linux venv
];

const python =
  candidates.find(existsSync) ??
  (process.platform === "win32" ? "python" : "python3");

const result = spawnSync(python, process.argv.slice(2), { stdio: "inherit" });

if (result.error) {
  console.error(`Failed to start Python interpreter "${python}":`, result.error.message);
  process.exit(1);
}

process.exit(result.status ?? 1);
