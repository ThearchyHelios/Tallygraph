// HTTP intranet sites can use getRandomValues but may not have randomUUID.
export function monitoringRequestKey(): string {
  return crypto.randomUUID?.() ?? crypto.getRandomValues(new Uint32Array(4)).join('-')
}
