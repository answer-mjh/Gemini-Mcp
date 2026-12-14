import * as fs from "node:fs/promises";
import * as path from "node:path";

const MAX_READ_BYTES = 10 * 1024 * 1024; // 10 MiB

export function parseAllowedRoots(argv: string[], envValue?: string): string[] {
  const raw: string[] = [];

  for (const arg of argv) {
    if (!arg || arg.startsWith("-")) continue;
    raw.push(arg);
  }

  if (envValue) {
    for (const entry of envValue.split(path.delimiter)) {
      const trimmed = entry.trim();
      if (trimmed) raw.push(trimmed);
    }
  }

  const seen = new Set<string>();
  const roots: string[] = [];
  for (const item of raw) {
    const resolved = path.resolve(item);
    const key = normalizeForCompare(resolved);
    if (!seen.has(key)) {
      seen.add(key);
      roots.push(resolved);
    }
  }

  return roots;
}

function normalizeForCompare(targetPath: string): string {
  const normalized = path.resolve(targetPath);
  return process.platform === "win32" ? normalized.toLowerCase() : normalized;
}

function isInsideRoot(targetPath: string, rootPath: string): boolean {
  const target = normalizeForCompare(targetPath);
  const root = normalizeForCompare(rootPath);
  const rel = path.relative(root, target);
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

async function resolveExistingRealpath(targetPath: string): Promise<string | null> {
  let current = targetPath;
  while (true) {
    try {
      return await fs.realpath(current);
    } catch {
      const parent = path.dirname(current);
      if (parent === current) return null;
      current = parent;
    }
  }
}

export async function resolvePath(inputPath: string, allowedRoots: string[]): Promise<string> {
  if (!inputPath || !inputPath.trim()) {
    throw new Error("Path must not be empty.");
  }

  const resolved = path.resolve(inputPath);

  if (allowedRoots.length > 0) {
    const lexicalAllowed = allowedRoots.some((root) => isInsideRoot(resolved, root));
    if (!lexicalAllowed) {
      throw new Error(
        `Access denied: "${resolved}" is outside allowed roots (${allowedRoots.join(", ")}).`
      );
    }

    const resolvedRoots = await Promise.all(
      allowedRoots.map(async (root) => (await resolveExistingRealpath(root)) ?? root)
    );
    const existingReal = await resolveExistingRealpath(resolved);
    if (existingReal) {
      const realAllowed = resolvedRoots.some((root) => isInsideRoot(existingReal, root));
      if (!realAllowed) {
        throw new Error(
          `Access denied: resolved path "${existingReal}" escapes allowed roots.`
        );
      }
    }
  }

  return resolved;
}

export interface ReadFileInput {
  path: string;
  startLine?: number;
  endLine?: number;
}

export interface ReadFileResult {
  path: string;
  totalLines: number;
  startLine: number;
  endLine: number;
  content: string;
}

export async function readLocalFile(
  input: ReadFileInput,
  allowedRoots: string[] = []
): Promise<ReadFileResult> {
  const target = await resolvePath(input.path, allowedRoots);
  const stat = await fs.stat(target);

  if (!stat.isFile()) {
    throw new Error(`Not a file: "${target}".`);
  }
  if (stat.size > MAX_READ_BYTES) {
    throw new Error(
      `File too large (${stat.size} bytes). Maximum supported size is ${MAX_READ_BYTES} bytes.`
    );
  }

  const raw = await fs.readFile(target, "utf8");
  const lines = raw.length === 0 ? [] : raw.split(/\r?\n/);
  const totalLines = lines.length;

  if (input.startLine === undefined && input.endLine === undefined) {
    return {
      path: target,
      totalLines,
      startLine: totalLines === 0 ? 0 : 1,
      endLine: totalLines,
      content: raw,
    };
  }

  if (totalLines === 0) {
    return {
      path: target,
      totalLines: 0,
      startLine: 0,
      endLine: 0,
      content: "",
    };
  }

  const start = input.startLine ?? 1;
  const end = input.endLine ?? totalLines;

  if (!Number.isInteger(start) || start < 1) {
    throw new Error(`startLine must be an integer >= 1 (got ${start}).`);
  }
  if (!Number.isInteger(end) || end < start) {
    throw new Error(`endLine must be an integer >= startLine (${start}), got ${end}.`);
  }

  const clampedStart = Math.min(start, totalLines);
  const clampedEnd = Math.min(end, totalLines);
  const sliced = lines.slice(clampedStart - 1, clampedEnd).join("\n");

  return {
    path: target,
    totalLines,
    startLine: clampedStart,
    endLine: clampedEnd,
    content: sliced,
  };
}

export interface WriteFileInput {
  path: string;
  content: string;
  append?: boolean;
}

export interface WriteFileResult {
  path: string;
  bytesWritten: number;
  mode: "overwrite" | "append";
}

export async function writeLocalFile(
  input: WriteFileInput,
  allowedRoots: string[] = []
): Promise<WriteFileResult> {
  const target = await resolvePath(input.path, allowedRoots);
  await fs.mkdir(path.dirname(target), { recursive: true });

  const mode = input.append ? "append" : "overwrite";
  if (input.append) {
    await fs.appendFile(target, input.content, "utf8");
  } else {
    await fs.writeFile(target, input.content, "utf8");
  }

  return {
    path: target,
    bytesWritten: Buffer.byteLength(input.content, "utf8"),
    mode,
  };
}

export interface EditFileInput {
  path: string;
  oldText: string;
  newText: string;
  replaceAll?: boolean;
}

export interface EditFileResult {
  path: string;
  replacements: number;
}

function countOccurrences(haystack: string, needle: string): number {
  let count = 0;
  let pos = 0;
  while (true) {
    const idx = haystack.indexOf(needle, pos);
    if (idx === -1) break;
    count++;
    pos = idx + needle.length;
  }
  return count;
}

export async function editLocalFile(
  input: EditFileInput,
  allowedRoots: string[] = []
): Promise<EditFileResult> {
  if (!input.oldText) {
    throw new Error("oldText must not be empty.");
  }

  const target = await resolvePath(input.path, allowedRoots);
  const original = await fs.readFile(target, "utf8");

  let search = input.oldText;
  let replace = input.newText;
  let matches = countOccurrences(original, search);

  // Fallback for Windows CRLF files when caller passes LF line endings.
  if (matches === 0 && original.includes("\r\n") && !search.includes("\r\n")) {
    const crlfSearch = search.replace(/\n/g, "\r\n");
    const crlfMatches = countOccurrences(original, crlfSearch);
    if (crlfMatches > 0) {
      search = crlfSearch;
      replace = replace.replace(/\r?\n/g, "\r\n");
      matches = crlfMatches;
    }
  }

  if (matches === 0) {
    throw new Error(`oldText was not found in "${target}".`);
  }

  if (matches > 1 && !input.replaceAll) {
    throw new Error(
      `oldText matched ${matches} times in "${target}". Provide more surrounding context or set replaceAll=true.`
    );
  }

  const updated = input.replaceAll
    ? original.split(search).join(replace)
    : original.replace(search, () => replace);

  await fs.writeFile(target, updated, "utf8");

  return {
    path: target,
    replacements: input.replaceAll ? matches : 1,
  };
}

export interface ListDirectoryInput {
  path?: string;
  showHidden?: boolean;
}

export interface DirectoryEntry {
  name: string;
  type: "dir" | "file" | "symlink" | "other";
  size?: number;
}

export interface ListDirectoryResult {
  path: string;
  entries: DirectoryEntry[];
}

export async function listLocalDirectory(
  input: ListDirectoryInput,
  allowedRoots: string[] = []
): Promise<ListDirectoryResult> {
  const requested = input.path?.trim() || allowedRoots[0] || process.cwd();
  const target = await resolvePath(requested, allowedRoots);
  const stat = await fs.stat(target);

  if (!stat.isDirectory()) {
    throw new Error(`Not a directory: "${target}".`);
  }

  const showHidden = input.showHidden ?? true;
  const dirents = await fs.readdir(target, { withFileTypes: true });
  const entries: DirectoryEntry[] = [];

  for (const dirent of dirents) {
    if (!showHidden && dirent.name.startsWith(".")) continue;

    let type: DirectoryEntry["type"] = "other";
    let size: number | undefined;

    if (dirent.isDirectory()) {
      type = "dir";
    } else if (dirent.isFile()) {
      type = "file";
      try {
        const entryStat = await fs.lstat(path.join(target, dirent.name));
        size = entryStat.size;
      } catch {
        // Ignore transient stat failures.
      }
    } else if (dirent.isSymbolicLink()) {
      type = "symlink";
    }

    entries.push({ name: dirent.name, type, size });
  }

  entries.sort((a, b) => {
    const aIsDir = a.type === "dir" ? 0 : 1;
    const bIsDir = b.type === "dir" ? 0 : 1;
    if (aIsDir !== bIsDir) return aIsDir - bIsDir;
    return a.name.localeCompare(b.name);
  });

  return {
    path: target,
    entries,
  };
}
