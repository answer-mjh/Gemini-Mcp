#!/usr/bin/env node
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";
import {
  editLocalFile,
  listLocalDirectory,
  parseAllowedRoots,
  readLocalFile,
  writeLocalFile,
} from "./fs-tools.js";

const allowedRoots = parseAllowedRoots(
  process.argv.slice(2),
  process.env.MCP_ALLOWED_ROOTS
);

const server = new McpServer({
  name: "gemini-local-fs-mcp",
  version: "1.0.0",
});

function formatError(err: unknown): { isError: true; content: [{ type: "text"; text: string }] } {
  const message = err instanceof Error ? err.message : String(err);
  return {
    isError: true,
    content: [{ type: "text", text: `Error: ${message}` }],
  };
}

server.tool(
  "read_file",
  "Read a local UTF-8 text file. Optionally specify 1-based inclusive startLine and endLine.",
  {
    path: z.string().min(1).describe("Absolute or relative path to the file."),
    startLine: z
      .number()
      .int()
      .min(1)
      .optional()
      .describe("Optional 1-based start line (inclusive)."),
    endLine: z
      .number()
      .int()
      .min(1)
      .optional()
      .describe("Optional 1-based end line (inclusive)."),
  },
  async ({ path: filePath, startLine, endLine }) => {
    try {
      const result = await readLocalFile({ path: filePath, startLine, endLine }, allowedRoots);
      const header = `File: ${result.path} (lines ${result.startLine}-${result.endLine} of ${result.totalLines})`;
      return {
        content: [{ type: "text", text: `${header}\n\n${result.content}` }],
      };
    } catch (err) {
      return formatError(err);
    }
  }
);

server.tool(
  "write_file",
  "Create or write a local UTF-8 text file. Parent directories are created automatically. Set append=true to append instead of overwriting.",
  {
    path: z.string().min(1).describe("Absolute or relative path to the file."),
    content: z.string().describe("Text content to write."),
    append: z
      .boolean()
      .optional()
      .default(false)
      .describe("Append to the end of the file instead of overwriting."),
  },
  async ({ path: filePath, content, append }) => {
    try {
      const result = await writeLocalFile({ path: filePath, content, append }, allowedRoots);
      return {
        content: [
          {
            type: "text",
            text: `Wrote ${result.bytesWritten} bytes to ${result.path} (mode: ${result.mode}).`,
          },
        ],
      };
    } catch (err) {
      return formatError(err);
    }
  }
);

server.tool(
  "edit_file",
  "Replace an exact text snippet in an existing local UTF-8 text file. Fails if oldText is not found, or if it matches multiple times unless replaceAll=true.",
  {
    path: z.string().min(1).describe("Absolute or relative path to the file."),
    oldText: z.string().min(1).describe("Exact existing text to search for."),
    newText: z.string().describe("Replacement text (may be empty to delete oldText)."),
    replaceAll: z
      .boolean()
      .optional()
      .default(false)
      .describe("Replace all occurrences instead of requiring a single unique match."),
  },
  async ({ path: filePath, oldText, newText, replaceAll }) => {
    try {
      const result = await editLocalFile(
        { path: filePath, oldText, newText, replaceAll },
        allowedRoots
      );
      return {
        content: [
          {
            type: "text",
            text: `Updated ${result.path} (${result.replacements} replacement${result.replacements === 1 ? "" : "s"}).`,
          },
        ],
      };
    } catch (err) {
      return formatError(err);
    }
  }
);

server.tool(
  "list_directory",
  "List files and subdirectories in a local directory.",
  {
    path: z
      .string()
      .optional()
      .describe("Directory path to list. Defaults to the first allowed root or current working directory."),
    showHidden: z
      .boolean()
      .optional()
      .default(true)
      .describe("Whether to include dotfiles/hidden entries (default: true)."),
  },
  async ({ path: dirPath, showHidden }) => {
    try {
      const result = await listLocalDirectory({ path: dirPath, showHidden }, allowedRoots);
      if (result.entries.length === 0) {
        return {
          content: [{ type: "text", text: `Directory: ${result.path}\n(empty)` }],
        };
      }

      const lines = result.entries.map((entry) => {
        const sizeSuffix = entry.size !== undefined ? ` (${entry.size} B)` : "";
        return `[${entry.type}] ${entry.name}${sizeSuffix}`;
      });

      return {
        content: [{ type: "text", text: `Directory: ${result.path}\n${lines.join("\n")}` }],
      };
    } catch (err) {
      return formatError(err);
    }
  }
);

async function main(): Promise<void> {
  const transport = new StdioServerTransport();
  await server.connect(transport);
  const scopeInfo =
    allowedRoots.length > 0 ? `allowedRoots=${allowedRoots.join(process.platform === "win32" ? ";" : ":")}` : "unrestricted";
  console.error(`[gemini-local-fs-mcp] running on stdio (${scopeInfo})`);
}

main().catch((err) => {
  console.error("[gemini-local-fs-mcp] fatal error:", err);
  process.exit(1);
});
