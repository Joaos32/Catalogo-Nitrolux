// Exercise the actual download client and inspect the ZIP with the real library.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const require = createRequire(new URL("../frontend/package.json", import.meta.url));
const ts = require("typescript");
const zipModule = pathToFileURL(require.resolve("@zip.js/zip.js/index-native.js")).href;
const { BlobReader, Uint8ArrayWriter, ZipReader } = await import(zipModule);
const source = await readFile(new URL("../frontend/src/lib/catalog-api.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
}).outputText
  .replace(/import \{ API_BASES, REQUEST_TIMEOUT_MS \} from "\.\/catalog-core";/,
    'const API_BASES = [""]; const REQUEST_TIMEOUT_MS = 1000;')
  .replace(/import \{ prepareTechnicalSheet \} from "\.\/prepare-technical-sheet";/,
    'const prepareTechnicalSheet = () => { throw new Error("unused"); };')
  .replaceAll('"@zip.js/zip.js/index-native.js"', JSON.stringify(zipModule));
const client = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);

globalThis.window = { setTimeout, clearTimeout, location: { origin: "https://catalog.test" } };
const downloads = [];
const blobs = new Map();
const createObjectURL = URL.createObjectURL.bind(URL);
URL.createObjectURL = (blob) => {
  const url = createObjectURL(blob);
  blobs.set(url, blob);
  return url;
};
globalThis.document = {
  body: { appendChild() {} },
  createElement: () => ({
    click() { downloads.push({ filename: this.download, blob: blobs.get(this.href) }); },
    remove() {},
  }),
};
const image = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF1cAAAAASUVORK5CYII=", "base64");
const requests = [];
let badResponse = null;
globalThis.fetch = async (input, options) => {
  const url = new URL(input);
  requests.push(url);
  assert.equal(options.credentials, "include", "private images need session credentials");
  assert.notEqual(url.pathname, "/catalog/export", "photo download must use gallery images");
  if (url.pathname.includes("/google-drive/")) {
    assert.equal(url.searchParams.get("size"), "detail", "download full images, never thumbnails");
  }
  if (badResponse && requests.length === 2) return badResponse();
  return new Response(image, { headers: { "Content-Type": "image/png" } });
};
const gallery = [
  { key: "1", label: "Foto 1", url: "https://images.test/5990-1.png" },
  { key: "2", label: "Foto 2", url: "https://drive.google.com/thumbnail?id=drive5990&sz=w320" },
  { key: "3", label: "Foto 3", url: "/catalog/blob/asset?blobPath=5990-3.png" },
  { key: "4", label: "Foto 4", url: "https://images.test/5990-4.png" },
  { key: "cover", label: "Capa", url: "https://images.test/5990-1.png" },
  { key: "proxy", label: "Duplicada", url: "/catalog/media/google-drive/drive5990?size=thumb" },
  { key: "empty", label: "Vazia", url: "" },
  { key: "placeholder", label: "Sem foto", url: "data:image/svg+xml,fallback" },
];
await client.downloadProductPhotosZip("5990", gallery);
assert.equal(requests.length, 4, "include every variant once");
assert.equal(downloads.length, 1);
assert.equal(downloads[0].filename, "fotos-5990.zip");
const reader = new ZipReader(new BlobReader(downloads[0].blob), { useWebWorkers: false, checkCrc32: true });
try {
  const entries = await reader.getEntries();
  assert.deepEqual(entries.map(entry => entry.filename), [
    "5990-01-Foto-1.png", "5990-02-Foto-2.png", "5990-03-Foto-3.png", "5990-04-Foto-4.png",
  ], "archive contains only gallery photos, with readable unique filenames");
  for (const entry of entries) {
    const bytes = await entry.getData(new Uint8ArrayWriter());
    assert.deepEqual(Buffer.from(bytes), image, "preserve image bytes");
  }
} finally {
  await reader.close();
}

for (const response of [
  () => new Response("unavailable", { status: 503 }),
  () => new Response("<html>Login</html>", { headers: { "Content-Type": "text/html" } }),
  () => new Response(null, { headers: { "Content-Type": "image/png" } }),
]) {
  requests.length = 0;
  badResponse = response;
  await assert.rejects(client.downloadProductPhotosZip("5990", gallery));
  assert.equal(downloads.length, 1, "never download an incomplete archive");
}
requests.length = 0;
await assert.rejects(client.downloadProductPhotosZip("5990", gallery.slice(-2)));
assert.equal(requests.length, 0, "empty galleries do not start downloads");
badResponse = null;
await client.downloadImageFile(gallery[0].url, "5990-Foto 1");
assert.equal(downloads[1].filename, "5990-Foto-1.png", "individual download still works");
assert.deepEqual(Buffer.from(await downloads[1].blob.arrayBuffer()), image);
console.log("PASS: photo-only ZIP, all gallery variants, original bytes, Drive proxy, private images, deduplication, placeholders, failure handling and individual download");
