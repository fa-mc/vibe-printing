import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const outDir = path.resolve(__dirname, "../src/vibe_printing/ui");
fs.mkdirSync(outDir, { recursive: true });

const built = await esbuild.build({
  entryPoints: [path.join(__dirname, "src/main.ts")],
  bundle: true,
  minify: true,
  format: "iife",
  platform: "browser",
  target: ["es2022"],
  write: false,
});

const jsCode = built.outputFiles[0].text.replace(/<\/script/gi, "<\\/script");
const cssCode = fs.readFileSync(path.join(__dirname, "src/styles.css"), "utf8");
const template = fs.readFileSync(path.join(__dirname, "src/index.html"), "utf8");

const finalHtml = template
  .replace("/*__INLINE_CSS__*/", () => cssCode)
  .replace("/*__INLINE_JS__*/", () => jsCode);

const outFile = path.join(outDir, "app.html");
fs.writeFileSync(outFile, finalHtml, "utf8");
console.log(`Built ${outFile} (${Buffer.byteLength(finalHtml, "utf8")} bytes)`);
