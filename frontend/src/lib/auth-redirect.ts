/** Where a newly confirmed account should land so ShopGoodwill can be connected. */
export const AFTER_CONFIRM_PATH = "/account";

export function confirmRedirectUrl(origin: string): string {
  return `${origin}/auth/callback?next=${encodeURIComponent(AFTER_CONFIRM_PATH)}`;
}

/** Allow only same-origin relative paths. */
export function safeNextPath(next: string | null | undefined, fallback: string): string {
  if (!next || !next.startsWith("/") || next.startsWith("//") || next.includes("\\")) {
    return fallback;
  }
  return next;
}
