export async function publishScheduledResource({ request, userId, key, text, createdAt }) {
  const path = `/v1/users/${encodeURIComponent(userId)}/resources`;
  const document = { input_type: 'document', update_mode: 'replace', text, source_created_at: createdAt };
  let receipt;
  try {
    receipt = await request(path, document, key);
  } catch (error) {
    // OAM 0.3.0 rejects the create body before admission unless it includes a client document ID.
    if (error?.status !== 422 && error?.message !== 'HTTP 422') throw error;
    receipt = await request(path, { ...document, document_id: key }, key);
  }
  if (!receipt || typeof receipt.operation_id !== 'string' || !receipt.operation_id.trim() ||
      typeof receipt.source_id !== 'string' || !receipt.source_id.trim() ||
      !Number.isInteger(receipt.revision) || receipt.revision < 1 || receipt.readiness?.accepted !== true) {
    throw new Error('invalid scheduled Resource receipt');
  }
  return receipt;
}
