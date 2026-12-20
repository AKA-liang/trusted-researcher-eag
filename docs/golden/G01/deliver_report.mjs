#!/usr/bin/env node

import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const scripts = process.env.REPORT_SCRIPTS_DIR;
if (!scripts) throw new Error("Set REPORT_SCRIPTS_DIR to the build-report scripts directory.");
const { buildPortableArtifact, readPackagedReaderRuntime } = await import(
  pathToFileURL(resolve(scripts, "build_portable_artifact.mjs")).href
);
const { deliverPortableArtifact } = await import(
  pathToFileURL(resolve(scripts, "deliver_portable_artifact.mjs")).href
);

const inputPath = resolve(process.argv[2] ?? "artifact.json");
const outputPath = resolve(process.argv[3] ?? "report.html");

const packagedRuntime = readPackagedReaderRuntime().html;
const topBarPattern = /(\.analytics-top-bar\s*\{[\s\S]*?)width:\s*100vw;([\s\S]*?)margin-right:\s*calc\(50%\s*-\s*50vw\);([\s\S]*?)margin-left:\s*calc\(50%\s*-\s*50vw\);/;
const patchedRuntime = packagedRuntime.replace(
  topBarPattern,
  "$1width:100%;$2margin-right:0;$3margin-left:0;",
);
if (patchedRuntime === packagedRuntime) {
  throw new Error("Portable reader top-bar compatibility rule was not found.");
}

function buildWithWindowsScrollbarFix(input, options = {}) {
  let html = buildPortableArtifact(input, {
    ...options,
    runtimeHtml: patchedRuntime,
  });
  html = html.replace(
    ".portable-page-header{position:sticky;top:0;z-index:60;display:flex;align-items:center;justify-content:space-between;width:100vw;height:48px;min-height:48px;margin-right:calc(50% - 50vw);margin-left:calc(50% - 50vw);",
    ".portable-page-header{position:sticky;top:0;z-index:60;display:flex;align-items:center;justify-content:space-between;width:100%;height:48px;min-height:48px;margin-right:0;margin-left:0;",
  );
  return html;
}

const receipt = await deliverPortableArtifact(
  {
    inputPath,
    outputPath,
    readyTimeoutMs: 15000,
    actionTimeoutMs: 5000,
    timeoutMs: 30000,
  },
  { build: buildWithWindowsScrollbarFix },
);

process.stdout.write(`${JSON.stringify(receipt)}\n`);
if (!receipt.ok) process.exitCode = 1;
