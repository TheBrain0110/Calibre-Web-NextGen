import test from 'node:test';
import assert from 'node:assert/strict';

import { fanficSiteForBook, fanficSiteForUrl } from '../../src/lib/fanficSites.ts';

test('supported fanfic hosts match exactly and through a subdomain', () => {
  assert.equal(
    fanficSiteForUrl('https://archiveofourown.org/works/123'),
    'Archive of Our Own',
  );
  assert.equal(
    fanficSiteForUrl('https://forums.spacebattles.com/threads/1/'),
    'SpaceBattles',
  );
  assert.equal(
    fanficSiteForUrl('https://www.fanfiction.net/s/1/2'),
    'FanFiction.net',
  );
  // A trailing dot and uppercase host still name the same site.
  assert.equal(
    fanficSiteForUrl('HTTPS://ROYALROAD.COM./fiction/1'),
    'Royal Road',
  );
});

test('lookalike hosts, unsupported sites and malformed urls are ignored', () => {
  assert.equal(fanficSiteForUrl('https://archiveofourown.org.evil.example/works/1'), null);
  assert.equal(fanficSiteForUrl('https://example.com/works/1'), null);
  assert.equal(fanficSiteForUrl('archiveofourown.org/works/1'), null);
  assert.equal(fanficSiteForUrl(''), null);
  assert.equal(fanficSiteForUrl(null), null);
});

test('a url identifier selects the book and wins over its tags', () => {
  const book = {
    identifiers: [{ type: 'url', val: 'https://www.questionablequesting.com/threads/1/' }],
    tags: ['FanFiction'],
  };
  assert.equal(fanficSiteForBook(book), 'Questionable Questing');
});

test('only url identifiers are considered', () => {
  const book = {
    identifiers: [
      { type: 'isbn', val: 'https://archiveofourown.org/works/1' },
      { type: 'url', val: 'https://example.com/works/1' },
    ],
  };
  assert.equal(fanficSiteForBook(book), null);
});

test('the FanFiction and Serial tags select a book without a url', () => {
  assert.equal(fanficSiteForBook({ tags: ['FanFiction'] }), 'FanFiction tag');
  assert.equal(fanficSiteForBook({ tags: ['serial'] }), 'Serial tag');
  assert.equal(fanficSiteForBook({ tags: [{ name: 'FanFiction' }] }), 'FanFiction tag');
  assert.equal(fanficSiteForBook({ tags: ['fantasy'] }), null);
  assert.equal(fanficSiteForBook({}), null);
});
