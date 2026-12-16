// Shipped with both the DSH and OpenClaw plugins.
import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { open, realpath } from 'node:fs/promises';
import { basename, dirname, extname, isAbsolute, join, relative } from 'node:path';

// Match literal path operands only. Never expand shell syntax, execute a command or scan a directory.
function mentions(command, value) {
  if (!value) return false;
  let offset = 0;
  while ((offset = command.indexOf(value, offset)) !== -1) {
    const before = command[offset - 1];
    offset += value.length;
    const after = command[offset];
    if ((!before || /[\s"'=(<>]/.test(before)) && (!after || /[\s"')&;<>]/.test(after))) return true;
  }
  return false;
}

function shellOperand({ command, cwd }, path) {
  const cd = /^\s*cd\s+(?:"([^"]+)"|'([^']+)'|([^\s;&]+))\s*(?:&&|;|\n)/.exec(command);
  const directory = cd ? cd[1] ?? cd[2] ?? cd[3] : cwd;
  if (typeof directory !== 'string' || !isAbsolute(directory)) return;
  const operand = relative(directory, path);
  if (!operand.startsWith('..') && !isAbsolute(operand)) return operand;
}

function inCall(call, ms) {
  return call.start <= ms && Math.floor(ms) <= call.time;
}

// A delivery link is a hint only. Require independent local activity for this path.
// A shell may construct the name in a variable and reference the resolved path later.
export function localEdits(files, path, until, { exactOnly = false } = {}) {
  const stem = basename(path, extname(path));
  const exact = [], indirect = [];
  for (const edit of files.edits) {
    if (edit.time > until) continue;
    if (edit.path) {
      if (edit.path === path) exact.push(edit);
      continue;
    }
    const operand = shellOperand(edit, path);
    if (mentions(edit.command, path) || mentions(edit.command, operand) ||
        (operand && mentions(edit.command, './' + operand))) exact.push(edit);
    else if (!exactOnly && operand && mentions(edit.command, stem) &&
        (dirname(operand) === '.' || edit.command.includes(dirname(operand) + '/$'))) indirect.push(edit);
  }
  return exact.length ? exact.concat(indirect) : [];
}

export async function readVerifiedFile(path, write, edits, limit, { singleEdit = false } = {}) {
  let handle;
  try {
    if (await realpath(path) !== path) return;
    handle = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const stat = await handle.stat();
    if (!stat.isFile() || stat.nlink !== 1 || !stat.size || stat.size > limit) return;
    const created = edit => inCall(edit, stat.birthtimeMs);
    const modified = edit => inCall(edit, stat.mtimeMs);
    const changedByTool = singleEdit
      ? edits.some(edit => created(edit) && modified(edit))
      : edits.some(modified) && ((write?.created && created(write)) || edits.some(created));
    if (!changedByTool && stat.size !== write?.size) return;
    const bytes = Buffer.alloc(stat.size + 1);
    let offset = 0;
    while (offset < bytes.length) {
      const { bytesRead } = await handle.read(bytes, offset, bytes.length - offset, offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    if (offset !== stat.size || (await handle.stat()).ctimeMs !== stat.ctimeMs) return;
    const original = bytes.subarray(0, offset);
    if (!changedByTool && createHash('sha256').update(original).digest('hex') !== write.sha256) return;
    return original;
  } catch {
    // Unavailable or changed files cannot establish a local output.
  } finally {
    await handle?.close();
  }
}

function* markdownImages(text) {
  let fence = "";
  const inline = /`+[^`]*`+|(?<!\\)!\[([^\[\]\n]*)\]\(\s*(?:<([^>\n]+)>|((?:[^\s()]|\([^\s()]*\))+))(?:\s+(?:"[^"\n]*"|'[^'\n]*'))?\s*\)/g;
  for (const line of text.split("\n")) {
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)/.exec(line);
    if (marker) {
      if (!fence) fence = marker[1];
      else if (marker[1].startsWith(fence) && !marker[2].trim()) fence = "";
    } else if (!fence && !/^(    |\t)/.test(line)) {
      for (const match of line.matchAll(inline)) {
        if (match[1] === undefined) continue;
        const target = (match[2] || match[3]).split(/[?#]/, 1)[0];
        let path;
        try { path = decodeURIComponent(target).replace(/^\.\//, ""); }
        catch { continue; }
        yield path;
      }
    }
  }
}

const MAX_RESOURCE_BYTES = 100 * 1024 * 1024;
const MAX_IMAGES = 20;

function rasterImage(data) {
  return data.subarray(0, 8).equals(Buffer.from('89504e470d0a1a0a', 'hex')) ||
    data.subarray(0, 3).equals(Buffer.from('ffd8ff', 'hex')) ||
    /^GIF8[79]a/.test(data.toString('latin1', 0, 6)) ||
    (data.toString('latin1', 0, 4) === 'RIFF' && data.toString('latin1', 8, 12) === 'WEBP');
}

export async function readImages(files, document, text, until) {
  const images = new Map();
  if (!/\.(md|markdown)$/i.test(document)) return images;
  let remaining = MAX_RESOURCE_BYTES - Buffer.byteLength(text);
  for (const path of markdownImages(text)) {
    if (images.size >= MAX_IMAGES || remaining <= 0) break;
    if (images.has(path) || path.length > 491 || !/\.(png|jpe?g|gif|webp)$/i.test(path) ||
        /[:\\\x00-\x1f]/.test(path) || path.split('/').some(part => !part || part === '.' || part === '..')) continue;
    const target = join(dirname(document), path);
    const edits = localEdits(files, target, until, { exactOnly: true });
    if (!edits.length) continue;
    const data = await readVerifiedFile(target, undefined, edits, remaining, { singleEdit: true });
    if (!data || !rasterImage(data)) continue;
    images.set(path, data);
    remaining -= data.length;
  }
  return images;
}

export async function publishScheduledResource({ request, userId, key, text, images, createdAt, warn }) {
  const path = `/v1/users/${encodeURIComponent(userId)}/resources`;
  const document = { input_type: 'document', update_mode: 'replace', text, source_created_at: createdAt };
  let receipt;
  if (images?.size) {
    const form = new FormData();
    const { text: original, ...metadata } = document;
    form.append('metadata', JSON.stringify(metadata));
    form.append('original', new Blob([original], { type: 'text/markdown' }), 'document.md');
    for (const [name, content] of images) form.append('image', new Blob([content]), './' + name);
    try {
      receipt = await request(path, form, key);
    } catch (error) {
      // Older servers accept only one file. A rejected attachment must not lose the report.
      if (![400, 413, 415, 422].includes(error?.status)) throw error;
      warn?.(`image upload rejected (HTTP ${error.status}), submitting report as text`);
      return publishScheduledResource({ request, userId, key, text, createdAt });
    }
  } else {
    try {
      receipt = await request(path, document, key);
    } catch (error) {
      // OAM 0.3.0 rejects the create body before admission unless it includes a client document ID.
      if (error?.status !== 422 && error?.message !== 'HTTP 422') throw error;
      receipt = await request(path, { ...document, document_id: key }, key);
    }
  }
  if (!receipt || typeof receipt.operation_id !== 'string' || !receipt.operation_id.trim() ||
      typeof receipt.source_id !== 'string' || !receipt.source_id.trim() ||
      !Number.isInteger(receipt.revision) || receipt.revision < 1 || receipt.readiness?.accepted !== true) {
    throw new Error('invalid scheduled Resource receipt');
  }
  return receipt;
}
