// Test kontraktu z lokalną kopią gry. Hono obsługuje Request w pamięci, bez nasłuchu HTTP.
import { createInterface } from "node:readline";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";

// Ogranicz czas oczekiwania testu również wtedy, gdy moduł gry nie odpowie.
setTimeout(() => process.exit(124), 90000).unref();
const source = name => pathToFileURL(resolve(process.argv[2], "apps/server/src", name)).href;
const { invoiceSyncApi } = await import(source("invoice-api.ts"));
const { InvoiceService } = await import(source("invoices.ts"));
const { Hono } = createRequire(source("invoice-api.ts"))("hono");

// Podstawiane są tylko wyniki kolejnych zapytań. Walidacja, mapowanie i odpowiedzi
// pochodzą z InvoiceService i invoiceSyncApi. Nie sprawdzamy wykonania SQL.
let reads, changes, qr, returned;
const db = {
  transaction: fn => fn(db),
  insert: () => ({ values: () => ({ onConflictDoUpdate() {} }) }),
  select() {
    if (!reads.length) throw Error("Nieoczekiwany odczyt");
    const rows = reads.shift();
    return {
      from() { return this }, where() { return this }, orderBy() { return this },
      innerJoin() { return this }, leftJoin() { return this },
      for() { return rows }, limit(n) { return rows.slice(0, n) },
      then(done) { done(rows) },
    };
  },
  update: () => ({
    set(values) {
      changes.push(values);
      return { where: () => ({ returning: () => returned }) };
    },
  }),
};
const storage = { put: async (key, bytes) => { qr = { key, size: bytes.length } } };
const service = new InvoiceService(db, storage, {});
const app = new Hono().route("/api/operator", invoiceSyncApi(service, "x".repeat(40)));

for await (const line of createInterface({ input: process.stdin })) {
  const data = JSON.parse(line, (key, value) =>
    value && ["saleDate", "paidAt", "approvedAt", "requestedAt", "at", "createdAt", "updatedAt"].includes(key)
      ? new Date(value) : value
  );
  reads = data.reads;
  returned = data.returned;
  changes = [];
  qr = null;
  const response = await app.request(data.path, data.options);
  const body = await response.text();
  console.log(JSON.stringify({ status: response.status, body, changes, qr, unused: reads.length }));
}
