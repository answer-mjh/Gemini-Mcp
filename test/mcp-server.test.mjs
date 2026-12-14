import assert from "node:assert/strict";
import * as fs from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

import {
  editLocalFile,
  listLocalDirectory,
  parseAllowedRoots,
  readLocalFile,
  writeLocalFile,
} from "../dist/fs-tools.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const serverEntry = path.resolve(__dirname, "../dist/index.js");

describe("fs-tools unit tests", () => {
  let tmpDir;

  before(async () => {
    tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "gemini-mcp-unit-"));
  });

  after(async () => {
    await fs.rm(tmpDir, { recursive: true, force: true });
  });

  it("writes, appends, and reads files with optional line ranges", async () => {
    const filePath = path.join(tmpDir, "nested", "notes.txt");

    const w1 = await writeLocalFile({ path: filePath, content: "line1\nline2\n" }, [tmpDir]);
    assert.equal(w1.mode, "overwrite");

    const w2 = await writeLocalFile(
      { path: filePath, content: "line3\nline4", append: true },
      [tmpDir]
    );
    assert.equal(w2.mode, "append");

    const full = await readLocalFile({ path: filePath }, [tmpDir]);
    assert.equal(full.totalLines, 4);
    assert.equal(full.content, "line1\nline2\nline3\nline4");

    const slice = await readLocalFile({ path: filePath, startLine: 2, endLine: 3 }, [tmpDir]);
    assert.equal(slice.startLine, 2);
    assert.equal(slice.endLine, 3);
    assert.equal(slice.content, "line2\nline3");
  });

  it("edits files safely and preserves CRLF line endings", async () => {
    const filePath = path.join(tmpDir, "crlf.txt");
    await writeLocalFile({ path: filePath, content: "alpha\r\nbeta\r\nbeta\r\ngamma" }, [tmpDir]);

    await assert.rejects(
      () => editLocalFile({ path: filePath, oldText: "beta", newText: "BETA" }, [tmpDir]),
      /matched 2 times/
    );

    const res1 = await editLocalFile(
      { path: filePath, oldText: "alpha\nbeta", newText: "ALPHA\nFIRST_BETA" },
      [tmpDir]
    );
    assert.equal(res1.replacements, 1);

    const afterFirst = await fs.readFile(filePath, "utf8");
    assert.equal(afterFirst, "ALPHA\r\nFIRST_BETA\r\nbeta\r\ngamma");

    const res2 = await editLocalFile(
      { path: filePath, oldText: "BETA", newText: "X", replaceAll: true },
      [tmpDir]
    );
    assert.equal(res2.replacements, 1);
  });

  it("lists directory entries sorted with directories first and optional hidden filtering", async () => {
    const dir = path.join(tmpDir, "listing");
    await fs.mkdir(path.join(dir, "sub"), { recursive: true });
    await fs.writeFile(path.join(dir, ".hidden"), "secret", "utf8");
    await fs.writeFile(path.join(dir, "a.txt"), "hello", "utf8");

    const all = await listLocalDirectory({ path: dir, showHidden: true }, [tmpDir]);
    assert.deepEqual(
      all.entries.map((e) => `${e.type}:${e.name}`),
      ["dir:sub", "file:.hidden", "file:a.txt"]
    );

    const visible = await listLocalDirectory({ path: dir, showHidden: false }, [tmpDir]);
    assert.deepEqual(
      visible.entries.map((e) => `${e.type}:${e.name}`),
      ["dir:sub", "file:a.txt"]
    );
  });

  it("enforces allowedRoots when configured", async () => {
    const roots = parseAllowedRoots([tmpDir]);
    const outsidePath = path.resolve(tmpDir, "..", "outside.txt");
    await assert.rejects(() => readLocalFile({ path: outsidePath }, roots), /Access denied/);
  });
});

describe("MCP stdio server end-to-end", () => {
  let tmpDir;
  let client;
  let transport;

  before(async () => {
    tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "gemini-mcp-e2e-"));
    transport = new StdioClientTransport({
      command: process.execPath,
      args: [serverEntry, tmpDir],
      stderr: "pipe",
    });
    client = new Client({ name: "test-client", version: "1.0.0" }, { capabilities: {} });
    await client.connect(transport);
  });

  after(async () => {
    await client.close();
    await fs.rm(tmpDir, { recursive: true, force: true });
  });

  it("exposes all four tools and executes read/write/edit/list over stdio", async () => {
    const { tools } = await client.listTools();
    const names = tools.map((t) => t.name).sort();
    assert.deepEqual(names, ["edit_file", "list_directory", "read_file", "write_file"]);

    const target = path.join(tmpDir, "demo.md");

    const writeRes = await client.callTool({
      name: "write_file",
      arguments: { path: target, content: "# Hello\nWorld\n" },
    });
    assert.notEqual(writeRes.isError, true);

    const editRes = await client.callTool({
      name: "edit_file",
      arguments: { path: target, oldText: "World", newText: "Gemini MCP" },
    });
    assert.notEqual(editRes.isError, true);

    const readRes = await client.callTool({
      name: "read_file",
      arguments: { path: target },
    });
    assert.notEqual(readRes.isError, true);
    assert.match(readRes.content[0].text, /# Hello\nGemini MCP/);

    const listRes = await client.callTool({
      name: "list_directory",
      arguments: { path: tmpDir },
    });
    assert.notEqual(listRes.isError, true);
    assert.match(listRes.content[0].text, /\[file\] demo\.md/);

    const blockedRes = await client.callTool({
      name: "read_file",
      arguments: { path: path.resolve(tmpDir, "..", "should-fail.txt") },
    });
    assert.equal(blockedRes.isError, true);
    assert.match(blockedRes.content[0].text, /Access denied/);
  });
});
