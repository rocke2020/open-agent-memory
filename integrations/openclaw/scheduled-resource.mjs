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

function* markdownLines(text, forTitle = false) {
  const lines = forTitle ? text.replace(/^\uFEFF/, '').split(/\r\n?|\n/) : text.split("\n");
  let start = 0;
  if (forTitle && lines[0].trimEnd() === '---') {
    const end = lines.findIndex((line, i) => i > 0 && /^(?:---|\.\.\.)[ \t]*$/.test(line));
    // A horizontal rule alone is not YAML front matter.
    if (end > 0 && lines.slice(1, end).some(line => /^[^#\s:][^:]*:(?:\s|$)/.test(line))) start = end + 1;
  }
  let fence = "", listIndent = 0, comment = false;
  for (let i = start; i < lines.length; i++) {
    const line = lines[i];
    if (forTitle && !fence && (comment || /^ {0,3}<!--/.test(line))) {
      comment = !line.includes('-->');
      yield "";
      continue;
    }
    // Keep image discovery aligned with the server's top-level fence rules.
    let candidate = line;
    if (forTitle && !fence) {
      candidate = line.replace(/^ {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]+/, '');
      listIndent = line.length - candidate.length;
    } else if (listIndent && line.startsWith(' '.repeat(listIndent))) {
      candidate = line.slice(listIndent);
    }
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)/.exec(candidate);
    if (marker) {
      if (!fence) fence = marker[1];
      else if (marker[1].startsWith(fence) && !marker[2].trim()) fence = "";
      yield "";
    } else if (!fence) {
      yield /^(    |\t)/.test(line) ? "" : line;
    }
  }
}

function markdownHeading(text) {
  let paragraph = "";
  for (const line of markdownLines(text, true)) {
    if (/^ {0,3}#(?:[ \t]|$)/.test(line)) {
      return line.trimStart().slice(1).trimEnd().replace(/[ \t]#+$/, '').trim();
    }
    if (paragraph && /^ {0,3}=+[ \t]*$/.test(line)) return paragraph;
    const part = line.trim();
    if (!part || /^ {0,3}(?:#{2,6}(?:[ \t]|$)|>|(?:[-+*]|\d{1,9}[.)])[ \t]|-+[ \t]*$)/.test(line)) {
      paragraph = "";
    } else if (paragraph.length < MAX_TITLE_CHARS * 2) {
      paragraph = paragraph ? paragraph + ' ' + part : part;
    }
  }
}

function* markdownImages(text) {
  const inline = /`+[^`]*`+|(?<!\\)!\[([^\[\]\n]*)\]\(\s*(?:<([^>\n]+)>|((?:[^\s()]|\([^\s()]*\))+))(?:\s+(?:"[^"\n]*"|'[^'\n]*'))?\s*\)/g;
  for (const line of markdownLines(text)) {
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

const MAX_TITLE_CHARS = 256;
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

export async function publishScheduledResource({ request, userId, key, text, filename, images, createdAt, warn }) {
  const path = `/v1/users/${encodeURIComponent(userId)}/resources`;
  const document = { input_type: 'document', update_mode: 'replace', text, source_created_at: createdAt };
  if (filename) {
    const heading = /\.(md|markdown|mdx)$/i.test(filename) && markdownHeading(text);
    // Bound the UTF-16 input before counting Unicode code points.
    const prefix = (heading || filename).slice(0, MAX_TITLE_CHARS * 2);
    document.title = Array.from(prefix).slice(0, MAX_TITLE_CHARS).join('').trimEnd();
  }
  let receipt;
  if (images?.size) {
    const form = new FormData();
    const { text: original, ...metadata } = document;
    form.append('metadata', JSON.stringify(metadata));
    form.append('original', new Blob([original], { type: 'text/markdown' }), filename);
    for (const [name, content] of images) form.append('image', new Blob([content]), './' + name);
    try {
      receipt = await request(path, form, key);
    } catch (error) {
      // Older servers accept only one file. A rejected attachment must not lose the report.
      if (![400, 413, 415, 422].includes(error?.status)) throw error;
      warn?.(`image upload rejected (HTTP ${error.status}), submitting report as text`);
      return publishScheduledResource({ request, userId, key, text, filename, createdAt });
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

// Interactive uploads accept only original bytes supplied by a host reader.
// Never resolve names or follow links found in user or assistant text.
const attachmentTypes = new Map(Object.entries({
  txt: 'text/plain', md: 'text/markdown', markdown: 'text/markdown', html: 'text/html', htm: 'text/html',
  pdf: 'application/pdf', png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif',
}));

function validOriginal(data, type) {
  if (type === 'application/pdf') return data.toString('latin1', 0, 5) === '%PDF-';
  if (type.startsWith('image/')) {
    if (!rasterImage(data)) return false;
    const format = { 137: 'png', 255: 'jpeg', 71: 'gif', 82: 'webp' }[data[0]];
    return type === 'image/' + format;
  }
  const text = new TextDecoder('utf-8', { fatal: true }).decode(data);
  return text.trim() && !/[\x00-\x08\x0b\x0e-\x1f\x7f]/.test(text);
}

export async function uploadAttachment({request, userId, capabilities, key, name, read}) {
  const {resource, api} = capabilities.limits ?? {};
  const limit = Math.min(MAX_RESOURCE_BYTES, resource?.max_bytes ?? MAX_RESOURCE_BYTES, api?.max_request_bytes ?? Infinity);
  const type = typeof name === 'string' && attachmentTypes.get(/\.([a-z]+)$/i.exec(name)?.[1].toLowerCase());
  if (!type || /[\\/\x00-\x1f]/.test(name) || !Number.isSafeInteger(limit) || limit < 1) throw new Error('unsupported attachment');
  const data = await read(limit);
  if (!Buffer.isBuffer(data) || !data.length || data.length > limit || !validOriginal(data, type)) throw new Error('invalid attachment');
  const form = new FormData();
  form.append('metadata', JSON.stringify({input_type: 'document'}));
  form.append('original', new Blob([data], {type}), name);
  const submit = () => request(`/v1/users/${encodeURIComponent(userId)}/resources`, form, key);
  let receipt;
  try {
    receipt = await submit();
  } catch (error) {
    // Replay a lost receipt once. A server rejection is definitive.
    if (error?.status || error?.name === 'AbortError') throw error;
    receipt = await submit();
  }
  if (receipt?.readiness?.accepted !== true || !Number.isSafeInteger(receipt.revision) || receipt.revision <= 0 || receipt.revision > 2147483647 ||
      ![receipt.operation_id, receipt.source_id].every(id => typeof id === 'string' && id.trim() && id === id.trim() && !id.includes('\0') && [...id].length <= 256)) {
    throw new Error('invalid Resource receipt');
  }
  return { source_id: receipt.source_id, source_version: receipt.revision };
}
