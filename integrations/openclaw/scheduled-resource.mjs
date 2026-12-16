// Shipped with both the DSH and OpenClaw plugins.
import { constants } from 'node:fs';
import { lstat, open, realpath } from 'node:fs/promises';
import { dirname, join } from 'node:path';

export async function readStableFile(path, limit, acceptStat) {
  let handle;
  try {
    if (await realpath(path) !== path) return;
    handle = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const stat = await handle.stat();
    if (!stat.isFile() || stat.nlink !== 1 || !stat.size || stat.size > limit) return;
    if (acceptStat && !acceptStat(stat)) return;
    // O_NOFOLLOW only protects the last component. Check the opened file against its path.
    const current = await lstat(path);
    if (stat.dev !== current.dev || stat.ino !== current.ino || await realpath(path) !== path) return;
    const bytes = Buffer.alloc(stat.size + 1);
    let offset = 0;
    while (offset < bytes.length) {
      const { bytesRead } = await handle.read(bytes, offset, bytes.length - offset, offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    if (offset !== stat.size || (await handle.stat()).ctimeMs !== stat.ctimeMs) return;
    return bytes.subarray(0, offset);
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

export async function readImages(document, text) {
  const images = new Map();
  if (!/\.(md|markdown)$/i.test(document)) return images;
  const seen = new Set();
  let remaining = MAX_RESOURCE_BYTES - Buffer.byteLength(text);
  for (const path of markdownImages(text)) {
    if (images.size >= MAX_IMAGES || remaining <= 0) break;
    if (seen.has(path) || path.length > 491 || !/\.(png|jpe?g|gif|webp)$/i.test(path) ||
        /[:\\\x00-\x1f]/.test(path) || path.split('/').some(part => !part || part === '.' || part === '..')) continue;
    seen.add(path);
    const data = await readStableFile(join(dirname(document), path), remaining);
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
