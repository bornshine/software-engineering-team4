// Resolve and verify one preview asset path for web-canvas-ts.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const target = process.argv[2];
if (!target) {
  console.log(JSON.stringify({ passed: false, skipped: true, result: "NOT_RUN", reason: "未提供 asset_file", engine: "web-canvas-ts" }));
  process.exit(0);
}
const candidates = [
  path.resolve(process.cwd(), target),
  path.resolve(root, target.replace(/^game[\\/]/, "")),
  path.resolve(root, "..", target),
];
const found = candidates.find((cand) => fs.existsSync(cand));
console.log(JSON.stringify({ passed: Boolean(found), asset: target, resolved: found || "", engine: "web-canvas-ts" }));
process.exit(found ? 0 : 1);
