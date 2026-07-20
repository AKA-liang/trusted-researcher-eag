#!/usr/bin/env node

import { resolve } from "node:path";

import {
  buildPortableArtifact,
  readPackagedReaderRuntime,
} from "file:///C:/Users/Administrator/.codex/plugins/cache/openai-curated-remote/data-analytics/0.2.8-13ceeea1f599/skills/build-report/scripts/build_portable_artifact.mjs";
import {
  deliverPortableArtifact,
} from "file:///C:/Users/Administrator/.codex/plugins/cache/openai-curated-remote/data-analytics/0.2.8-13ceeea1f599/skills/build-report/scripts/deliver_portable_artifact.mjs";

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
