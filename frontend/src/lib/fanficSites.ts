/*
 * Which books FanFicFare can refresh, mirroring the server's candidate rule in
 * `cps/services/fanfic_updates.py` (`SUPPORTED_FANFIC_HOSTS` and `FANFIC_TAGS`).
 *
 * Kept import-free so the Node unit lane can exercise it directly; the hooks
 * that queue and follow a run live in `fanficUpdates.ts`.
 */

/** Host suffix -> the label the classic admin page shows for it. */
const SUPPORTED_FANFIC_HOSTS: readonly (readonly [string, string])[] = [
  ['sufficientvelocity.com', 'Sufficient Velocity'],
  ['spacebattles.com', 'SpaceBattles'],
  ['questionablequesting.com', 'Questionable Questing'],
  ['archiveofourown.org', 'Archive of Our Own'],
  ['fanfiction.net', 'FanFiction.net'],
  ['royalroad.com', 'Royal Road'],
];

export interface FanficIdentifier {
  type: string;
  val: string;
}

export interface FanficBookLike {
  /** List items carry tag names as strings; the detail payload carries
   *  `{ id, name }` entities. Both are accepted. */
  tags?: (string | { name: string })[] | null;
  identifiers?: FanficIdentifier[] | null;
}

/** The supported site a URL belongs to, or null. Subdomains match too. */
export function fanficSiteForUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  let hostname: string;
  try {
    hostname = new URL(url).hostname.trim().toLowerCase().replace(/\.$/, '');
  } catch {
    return null;
  }
  if (!hostname) return null;
  for (const [host, label] of SUPPORTED_FANFIC_HOSTS) {
    if (hostname === host || hostname.endsWith(`.${host}`)) return label;
  }
  return null;
}

/** The site label for a book's supported URL, or its FanFiction/Serial tag. */
export function fanficSiteForBook(book: FanficBookLike): string | null {
  for (const identifier of book.identifiers ?? []) {
    if ((identifier.type ?? '').trim().toLowerCase() !== 'url') continue;
    const site = fanficSiteForUrl(identifier.val);
    if (site) return site;
  }
  for (const tag of book.tags ?? []) {
    const name = (typeof tag === 'string' ? tag : tag.name ?? '').trim().toLowerCase();
    if (name === 'fanfiction') return 'FanFiction tag';
    if (name === 'serial') return 'Serial tag';
  }
  return null;
}
