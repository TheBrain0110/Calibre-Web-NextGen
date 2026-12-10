# Kobo Store/OPDS design

Status: design only. The code accompanying this document is the inert scaffold in
`cps/kobo_store.py`; no storefront catalogue is enabled by default.

The goal is to let a Kobo's Store/Search surfaces describe the books CWNG already
serves, without pretending CWNG is the Kobo Store and without touching the
library-sync entitlement ledger. This document first records what the tree does
today, then inventories the storefront paths it already knows, proposes a
metadata/OPDS mapping, names the risks, and gives a phased plan with kill
criteria.

“Verified” below means a route or behaviour is present in this tree and is
covered by a test. It does **not** mean the Store response schema is verified.
Only three empty placeholder shapes have been reported by a third party
(`cps/kobo_store.py:32-38`); every other storefront response shape is inferred.

## Current behaviour

### Library sync stays local

Kobo library sync is CWNG's own protocol, not the store:

- `/v1/library/sync` is added as `kobo.HandleSyncRequest`
  (`cps/kobo.py:3893-3901`), and the handler requires the Kobo token
  (`cps/kobo.py:2074-2076`).
- Per-book metadata is served by `HandleMetadataRequest`
  (`cps/kobo.py:3959-3962`), reading state by `HandleStateRequest`
  (`cps/kobo.py:4703-4705`), and initialization by `HandleInitRequest`
  (`cps/kobo.py:6125-6127`).
- Sync results are built from `BookEntitlement` plus `BookMetadata`
  (`cps/kobo.py:2861-2873`) and emitted as `NewEntitlement`,
  `ChangedEntitlement`, or `ChangedProductMetadata` (`cps/kobo.py:2958-2973`).
- Book delivery uses `kobo.download_book`
  (`cps/kobo.py:6249-6251`) and the URL builder at
  `cps/kobo.py:3979-4024`.

The storefront scaffold deliberately does not register any sync, metadata, state,
initialization, auth, profile, benefits, subscription, deal, asset, next-read, or
analytics route (`cps/kobo_store.py:74-102`, tests in
`tests/unit/test_kobo_store_catalog_scaffold.py:30-50`). Those remain owned by
`cps/kobo.py`.

### Storefront calls are a proxy or an empty answer

`config_kobo_proxy` is the “Proxy unknown requests to Kobo Store” preference
(`cps/config_sql.py:185`; label in `cps/templates/config_edit.html:241-242`).
The shared decision is:

- proxy off: answer `200` with `{}`;
- proxy on: send the request to `storeapi.kobo.com` and return its answer, with a
  `502`/`504` when the store cannot be reached.

That is `redirect_or_proxy_request` at `cps/kobo.py:1870-1883`. Three handlers
route storefront traffic through it:

- `HandleProductsRequest` (`cps/kobo.py:5934-5955`) covers products, featured
  products, external books, series, categories, affiliate, and product deals.
- `HandleUnknownStoreRequest` (`cps/kobo.py:5958-5969`) catches any remaining
  `/v1/...` or `/v2/...` store call that no explicit route matched.
- `HandleStoreCallBeforeSync` (`cps/kobo.py:5980-6015`) covers the calls Nickel
  queues immediately before a sync (`profile`, `subscriptions`, `nextread`,
  `deals`, `assets`). With the proxy on it forwards, but turns a refusal into the
  same empty answer the device gets with the proxy off, except `ExpiredToken`,
  which must reach the device so it can sign in again.

None of the storefront fallbacks above requires the Kobo token. The scaffold adds
that auth requirement to the paths it takes (`cps/kobo_store.py:117-125`).

### The scaffold is opt-in and refuses the proxy-on case

`register_if_enabled` is inert unless the environment variable
`CWNG_KOBO_STORE_CATALOG_STUB` equals the exact acknowledgement
`I_UNDERSTAND_THESE_STORE_RESPONSES_ARE_UNVERIFIED` **and**
`config_kobo_proxy` is false (`cps/kobo_store.py:52-55`, `128-135`). The
production hook calls it before the `kobo` blueprint so an exact rule tie goes to
the scaffold (`cps/main.py:118-129`). With the proxy on, the scaffold refuses to
register: the device is being given the real store, and empty placeholders must
not shadow it (`cps/kobo_store.py:138-157`).

With the flag unset or the acknowledgement wrong, `cps/main.py` does not import
the module and no route or blueprint is added. The test suite verifies that the
default surface is unchanged
(`tests/unit/test_kobo_store_catalog_scaffold.py:120-162`,
`251-261`).

## Endpoint inventory

`Need` means the endpoint is needed by a usable browse/search/download flow.
`Empty?` means the endpoint can safely return an empty answer while that flow is
still absent or degraded. The paths and resource names come from
`NATIVE_KOBO_RESOURCES()` (`cps/kobo.py:6269-6437`) and the explicit route table
in the same file.

| Store endpoint | Current handler in `cps/kobo.py` | Need | Empty? | Evidence |
| --- | --- | --- | --- | --- |
| `GET /v1/products/featured/` | `HandleProductsRequest` (`5938`) | P2 carousel | yes | Verified route; device asks with trailing slash (`tests/unit/test_2797_kobo_store_calls_before_sync.py:156`) |
| `GET /v1/products/featured/<id>` | `HandleProductsRequest` (`5937`) | P2 carousel | yes | Verified route; resource `featured_list` (`6325`) |
| `GET /v1/products/featuredforkoboplus/` | `HandleProductsRequest` (`5945`) | no | yes | Verified route |
| `GET /v1/categories` | generic `HandleUnknownStoreRequest` (`5963`) | P2 browse | yes | Inferred; resource only (`6299`) |
| `GET /v1/categories/<id>` | `HandleProductsRequest` (`5948`) | P2 browse | yes | Verified route |
| `GET /v1/categories/<id>/products` | `HandleProductsRequest` (`5949-5950`) | P2 browse | yes | Verified route |
| `GET /v1/categories/<id>/featured` | `HandleProductsRequest` (`5949`) | P2 browse | yes | Verified route |
| `GET /v1/products` | `HandleProductsRequest` (`5946`) | P0 search/listing | yes | Verified route; resource `products` (`6390`) |
| `GET /v1/products/autocomplete` | generic `HandleUnknownStoreRequest` (`5963`) | P0 search | yes | Inferred; resource only (`6288`) |
| `GET /v1/library/search` | generic `HandleUnknownStoreRequest` (`5963`) | P0 search (store-side) | yes | Inferred; resource only (`6371`); not CWNG's local OPDS search |
| `GET /v1/products/books/<id>` and `/` | `HandleProductsRequest` (`5941-5942`) | P1 detail (required) | no | Verified route; resource `book` (`6293`) |
| `GET /v1/products/books/<id>/access` | generic `HandleUnknownStoreRequest` (`5963`) | P1 acquisition (required) | no | Inferred; resource `content_access_book` (`6307`) |
| `GET /v1/products/books/series/<id>` | `HandleProductsRequest` (`5940`) | P2 series | yes | Verified route; resource `remaining_book_series` (`6404`) |
| `GET /v1/products/books/external/<ids>` | `HandleProductsRequest` (`5939`) | P1 optional lookup | yes | Verified route; resource `external_book` (`6323`) |
| `GET /v1/products/<ids>/prices` | `HandleProductsRequest` (`5934`) | P1 detail (required) | yes, with `{"Items": []}` | Verified route; observed empty shape (`cps/kobo_store.py:93`) |
| `GET /v1/products/<id>/related` | generic `HandleUnknownStoreRequest` (`5963`) | P2 related | yes | Inferred; resource only (`6403`) |
| `GET /v1/products/<id>/recommendations` | `HandleProductsRequest` (`5935`) | P2 related | yes | Verified route; resource (`6388`) |
| `GET /v1/products/<id>/reviews` | `HandleProductsRequest` (`5936`) | no | yes | Verified route; resource (`6389`) |
| `GET /v1/products/dailydeal` | `HandleProductsRequest` (`5943`) | no | yes | Verified route; resource (`6309`) |
| `GET /v1/products/deals` | `HandleProductsRequest` (`5944`) | no | yes | Verified route; resource (`6310`) |
| `GET /v1/user/wishlist` | `HandleUserRequest` (`5904`) | P2 optional | yes, with `{"Items": []}` | Verified route; observed empty shape (`cps/kobo_store.py:99`) |
| `GET /v1/user/recommendations` | `HandleUserRequest` (`5905`) | P2 optional | yes, with `[]` | Verified route; observed empty shape (`cps/kobo_store.py:100`) |
| `GET /v2/users/personalizedrecommendations` | generic `HandleUnknownStoreRequest` (`5964`) | P2 optional | yes | Inferred; resource only (`6381`) |

Deliberately excluded from any storefront mapping, because they are sync or
bootstrap calls (`cps/kobo.py:5980-6015`, `cps/kobo_store.py:74-77`):
`/v1/initialization`, `/v1/library/sync`, `/v1/library/<uuid>/metadata`,
`/v1/library/<uuid>/state`, `/v1/user/profile`,
`/v1/products/books/subscriptions`, `/v1/products/<id>/nextread`, `/v1/deals`,
`/v1/assets`, `/v1/user/loyalty/benefits`, and `/v1/analytics/*`.

## Proposed mapping

The storefront should be a view over the same Calibre rows and OPDS feeds, not a
second catalogue database. `get_metadata` already translates a Calibre book into
the wire fields used by local sync, and should be reused rather than copied.

### Identity and list items

- **Book/product id.** Use `book.uuid` for `ProductId`, `RevisionId`,
  `CrossRevisionId`, and `EntitlementId`. The local entitlement builder already
  does this (`cps/kobo.py:4027-4048`), so a book has one identity whether it is
  reached through sync or through the storefront.
- **Title, authors, description, language, publisher, publication date,
  subtitle.** Take them from `get_metadata` (`cps/kobo.py:4311-4394`), which uses
  `get_author` (`cps/kobo.py:4119-4127`), `get_description` (`4113-4117`),
  `get_language` (`4167-4170`), and `get_subtitle` (`4142-4160`).
- **Series.** Reuse `get_metadata`'s `Series` object: name, number, float number,
  and the deterministic UUID3 based on the series name (`cps/kobo.py:4379-4391`).
  The same id should be returned by the series endpoint.
- **List/search items.** A search or featured result should carry exactly the
  subset of these fields Nickel needs to render a row, with the same
  `ProductId`/`RevisionId` as the detail response. The precise item envelope is
  inferred, not verified; keep it in one adapter so a Nickel change does not leak
  into Calibre/OPDS code.
- **Source queries.** Search, author/series listings, and shelf carousels should
  call the same query helpers used by OPDS (`cps/opds.py:581-1010`) or issue
  equivalent SQL, with the same visibility and download policy. OPDS is the
  metadata source and a fallback acquisition path, not the Kobo wire format.

### Covers

Use the existing cover identity and image route:

- `_get_cover_image_id` (`cps/kobo.py:4267-4295`) builds a cache-busting cover id
  from the book UUID, `last_modified`, and cover file, with padding settings when
  enabled.
- The Kobo image URL template is generated during initialization
  (`cps/kobo.py:6177-6225`) and served by `HandleCoverImageRequest`
  (`cps/kobo.py:5724-5727`).

A storefront product must use the same `CoverImageId`, so a book discovered in
the store and a book already in My Books share one image cache entry.

### Formats and the acquisition step

- **Format choice.** Reuse `get_metadata`'s existing priority
  (`cps/kobo.py:4311-4346`): a real KEPUB if present; otherwise EPUB, optionally
  converted when `config_kepubifypath` and `config_kobo_prefer_kepub` are set.
  Fixed-layout EPUB is declared `EPUB3FL`.
- **Download URL.** Build it with `get_download_url_for_book`
  (`cps/kobo.py:3979-4024`) and advertise `DrmType: "None"` exactly as
  `build_download_url` does (`cps/kobo.py:4297-4308`). It points at
  `kobo.download_book` (`cps/kobo.py:6249-6251`) and therefore keeps the existing
  token, download-permission, and post-download restore handling.
- **No fake checkout.** CWNG cannot take payment and must not proxy a real
  purchase. A local product is either already in the reader's library or it is
  not available. The safest P1 is to advertise local `DownloadUrls` for books
  the reader can already see. `content_access_book` then answers from the same
  visibility check (“available to this reader”) rather than pretending a store
  purchase succeeded. If a local add-to-Kobo action is required, it must be a
  CWNG-owned action that reuses the sync/ledger path; it must not be implemented
  by returning a fabricated store purchase response.

### Entitlements

Entitlements stay in the existing sync pipeline:

- The wire object remains `{"BookEntitlement": ..., "BookMetadata": ...}` built
  by `create_book_entitlement` (`cps/kobo.py:4027-4048`) and `get_metadata`
  (`cps/kobo.py:4311-4394`).
- New/changed classification remains `NewEntitlement` or `ChangedEntitlement`
  (`cps/kobo.py:2958-2973`), with the existing per-device fingerprints and
  replay suppression (`cps/kobo.py:139-162`, `274-315`).
- The storefront must never write `KoboDeviceBookEntitlement` or
  `KoboDeviceDeletedEntitlement` directly. If a book becomes newly available, the
  sync layer is the only writer that announces it. A storefront response is a
  read-only catalogue view.

A product detail can therefore describe a book that is already an entitlement,
with the same id and download URL. Making an unentitled book downloadable is a
separate acquisition decision for P1 and must not be smuggled in as product
metadata.

## Risks

1. **Store-delivered books can disappear from KOReader.** Books delivered through
   Nickel's store path are kept in the device's `.kobo/kepub` area rather than the
   visible library folders, and KOReader does not scan that area. A storefront
   that makes Nickel “own” a local book may make it invisible to KOReader even
   though CWNG still has the file. This is a product-level trade-off, not a
   serialization detail.

2. **The entitlement/fingerprint ledger is the highest-risk surface.** Local sync
   already has careful fingerprint projection, replay suppression, per-device
   ledgers, pending-page recovery, and archive handling
   (`cps/kobo.py:139-162`, `274-315`, `752-806`, `1038-1162`). A storefront that
   invents ids, changes `LastModified` per request, or emits entitlements outside
   the sync transaction can force mass re-downloads or lose reading positions.
   The storefront must be read-only with respect to these rows.

3. **DRM expectations.** Real store products may be DRM-protected and may require
   a store purchase/entitlement handshake. CWNG can only deliver its own files.
   Advertise `DrmType: "None"` only for files CWNG can actually serve, and do not
   imply that Kobo purchases will work. A “Buy” action that silently becomes a
   local download is misleading.

4. **Caching and scale.** A library can be large. Search, category, and featured
   responses must paginate in SQL and cache only derived, non-user-specific
   views. Cache keys must include book identity, `last_modified`, cover id, and
   the reader's visibility scope; a cached response must never cross users.
   The current scaffold also inherits the `3/minute` blueprint rate limit
   (`cps/kobo_store.py:150-153`); browsing will need a separate, measured budget
   before it is usable.

5. **Nickel upgrade fragility.** Store endpoints are undocumented. The init
   resource table (`cps/kobo.py:6269-6437`) is the best local evidence, but a
   firmware update can change required fields, add signing, or change the search
   flow. Keep the adapter behind the environment gate, pin captured fixtures, and
   do not make it a default path until hardware evidence exists.

6. **Route and authentication drift.** Several store paths are only caught by the
   generic `/v1/<path>`/`/v2/<path>` fallback (`cps/kobo.py:5963-5964`), and some
   explicit store routes are not authenticated. A new scaffold route must stay
   behind `requires_kobo_auth` and must not shadow sync or bootstrap routes. The
   trailing-slash variant of `/v1/products/featured` is already a live example:
   the scaffold now matches the slash form (`cps/kobo_store.py:79-81`) because
   that is what Nickel requests.

7. **Policy and privacy.** The catalogue must apply the same book visibility,
   age, language, and download-permission rules as the web UI and OPDS. Store
   responses should not log titles or reader identifiers at INFO; the proxy path
   already avoids logging store bodies (`cps/kobo.py:1886-1890`).

## Phased plan

Each phase is a separate opt-in step. A phase is only kept if its kill criterion
is not met on real hardware; otherwise the scaffold stays empty and the flag stays
off.

### P0 — search

**Scope.** Map `/v1/products/autocomplete`, `/v1/products` (query form), and, if
hardware confirms it is the store-side call, `/v1/library/search` to the same
Calibre/OPDS search used by the web UI and OPDS (`cps/opds.py:635-665`). Return
local books with stable `ProductId`/`RevisionId` = `book.uuid`, title, authors,
series, cover id, and zero price. No entitlement or download side effects.

**Kill criterion.** Stop if Nickel ignores the local result envelope, requires a
signed or opaque store search token, or if enabling search changes sync traffic,
auth behaviour, or the `3/minute` budget in a way that cannot be isolated without
weakening the existing Kobo route. Also stop if the local search cannot preserve
web/OPDS visibility policy.

### P1 — detail and acquisition

**Scope.** Implement `/v1/products/books/<id>` (and its trailing-slash variant),
`/v1/products/<ids>/prices`, and `/v1/products/books/<id>/access` by reusing
`get_metadata`, `get_download_url_for_book`, and the existing download route.
Return the same cover id, series id, and file format the local sync would use.
Do not write ledger rows from these handlers; if a book is already entitled, the
detail page is a view of that fact. Any new “add to Kobo” action is a separate,
explicit design using the sync machinery, not a fake purchase response.

**Kill criterion.** Stop if Nickel requires a store purchase/DRM handshake that
CWNG cannot honestly emulate, if a detail response changes the device's
New/Changed entitlement classification, if download delivery bypasses the
existing download-permission or ledger path, or if the only way to make
acquisition work is to hide the resulting file from KOReader under
`.kobo/kepub`.

### P2 — carousels from smart shelves

**Scope.** Populate `/v1/products/featured/`,
`/v1/products/featured/<id>`, `/v1/categories`, and
`/v1/categories/<id>/products` from CWNG smart shelves, series, or saved
searches. Keep `/v1/user/wishlist` and `/v1/user/recommendations` empty until
there is a clear local owner for them.

**Kill criterion.** Stop if the carousel shape cannot be produced without
store-only fields, if refreshing a carousel causes repeated entitlement churn or
re-downloads, or if a large library cannot answer within the device's timeout
without a cache that risks cross-reader leakage.

## Open questions for the maintainer

1. Is the intended product “browse/search the local library inside Nickel” or
   only “make local search results open the existing CWNG web/OPDS page”? The
   answer changes P1 from a catalogue adapter to a simple result/redirect bridge.
2. Are store-delivered books in `.kobo/kepub` acceptable if they become invisible
   to KOReader, or must acquisition prefer a path that keeps the file in the
   visible library tree?
3. Should local books appear as free/owned products, as “already in your
   library”, or through a non-purchase action? What should the “Buy” label do?
4. Should a book be pre-entitled through normal sync, or should P1 add one
   explicit “add to Kobo” route that reuses the ledger? Who owns that write path?
5. Which storefront surfaces matter first: Search, Discover carousels, Related
   titles, or Series pages? P0 assumes Search; P2 assumes carousels.
6. Can we obtain captured, redacted response bodies from a real Nickel version
   for the P0/P1 paths, and may those fixtures live in the repository? Without
   them every non-empty response remains inferred.
7. What is the rate-limit budget for browsing, and should it be separate from the
   Kobo sync budget?
8. How should multi-device users be handled if the same `book.uuid` is both a
   local entitlement and a storefront product on different devices?
