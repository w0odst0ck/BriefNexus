import { strict as assert } from 'node:assert';
import { test } from 'node:test';

import { buildFilename, isAllowedUrl, isSafeId } from './guard.ts';
import { dequeue, enqueue, fail, head, pause, recordError, recover, succeed } from './queue.ts';
import { emptyState } from './types.ts';
import type { Downloader, MediaRef } from './types.ts';
import { jitterDelay } from './backoff.ts';
import { mediaIdFromUrl, toOrigUrl, xDownloader } from '../sources/x/index.ts';
import { itemIdFromFilename } from './filename.ts';

const HOST = 'pbs.twimg.com';
const PREFIX = '/media/';

const dl: Downloader = {
  name: 'x',
  canHandle: (url) => isAllowedUrl(url, HOST, PREFIX),
  toFinalUrl: (url) => (isAllowedUrl(url, HOST, PREFIX) ? url.replace(/name=\w+/, 'name=orig') : null),
  filename: (url) => {
    const id = new URL(url).pathname.split('/').pop() ?? '';
    return buildFilename(id, 'jpg');
  },
};

const ref = (id: string, name = 'small'): MediaRef => ({
  id,
  rawUrl: `https://pbs.twimg.com/media/${id}?format=jpg&name=${name}`,
});

test('guard rejects traversal and foreign hosts', () => {
  assert.equal(isSafeId('Gabc123'), true);
  assert.equal(isSafeId('../etc'), false);
  assert.equal(isSafeId('a/b'), false);
  assert.equal(buildFilename('../x', 'jpg'), null);
  assert.equal(buildFilename('Gabc', 'jpeg'), 'Gabc.jpeg');
  assert.equal(isAllowedUrl('https://pbs.twimg.com/media/x?format=jpg', HOST, PREFIX), true);
  assert.equal(isAllowedUrl('https://pbs.twimg.com/profile_images/x', HOST, PREFIX), false);
  assert.equal(isAllowedUrl('https://evil.com/media/x', HOST, PREFIX), false);
  assert.equal(isAllowedUrl('http://pbs.twimg.com/media/x', HOST, PREFIX), false);
});

test('enqueue normalizes to orig and dedupes', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('A'), ref('B')], 'x', dl, 1000);
  assert.equal(s.items.length, 2);
  assert.equal(s.items[0]?.url.includes('name=orig'), true);
  assert.equal(s.items[0]?.filename, 'A.jpg');

  s = enqueue(s, [ref('A')], 'x', dl, 2000);
  assert.equal(s.items.length, 2);
});

test('enqueue skips non-media urls', () => {
  let s = emptyState();
  s = enqueue(s, [{ id: 'P1', rawUrl: 'https://pbs.twimg.com/profile_images/P1.jpg' }], 'x', dl, 1);
  assert.equal(s.items.length, 0);
});

test('succeed marks seen so re-like never redownloads, and clears lastError', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1);
  s = recordError(s, 'boom');
  assert.ok(head(s));
  s = succeed(s, 'A');
  assert.equal(s.items.length, 0);
  assert.deepEqual(s.seen, ['A']);
  assert.equal(s.failureStreak, 0);
  assert.equal(s.lastError, null);

  s = enqueue(s, [ref('A')], 'x', dl, 2);
  assert.equal(s.items.length, 0);
});

test('fail pauses after maxStreak consecutive failures', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B'), ref('C')], 'x', dl, 1);
  s = fail(s, 'A', 3);
  assert.equal(s.paused, false);
  s = fail(s, 'B', 3);
  assert.equal(s.paused, false);
  s = fail(s, 'C', 3);
  assert.equal(s.paused, true);
  assert.equal(s.failureStreak, 3);
  assert.equal(s.items.length, 0);
});

test('pause(false) clears the failure streak', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1);
  s = fail(s, 'A', 1);
  assert.equal(s.paused, true);
  s = pause(s, false);
  assert.equal(s.paused, false);
  assert.equal(s.failureStreak, 0);
});

test('dequeue removes pending items by id', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B')], 'x', dl, 1);
  s = dequeue(s, ['A']);
  assert.equal(s.items.length, 1);
  assert.equal(head(s)?.id, 'B');
});

test('jitterDelay stays in range and tolerates bad bounds', () => {
  for (let i = 0; i < 200; i++) {
    const d = jitterDelay(4000, 16000);
    assert.ok(d >= 4000 && d < 16000);
  }
  const inverted = jitterDelay(16000, 4000);
  assert.ok(inverted >= 4000 && inverted < 16000);

  const nonFinite = jitterDelay(Number.POSITIVE_INFINITY, 100);
  assert.ok(Number.isFinite(nonFinite));
  assert.ok(nonFinite >= 0 && nonFinite < 100);

  assert.equal(jitterDelay(500, 500), 500);
});

test('toOrigUrl works with and without an existing query string', () => {
  const withQuery = toOrigUrl('https://pbs.twimg.com/media/ABC?format=jpg&name=small');
  assert.ok(withQuery);
  assert.equal(new URL(withQuery).searchParams.get('name'), 'orig');
  assert.equal(new URL(withQuery).searchParams.get('format'), 'jpg');

  const noQuery = toOrigUrl('https://pbs.twimg.com/media/ABC');
  assert.ok(noQuery);
  assert.equal(new URL(noQuery).pathname, '/media/ABC');
  assert.equal(new URL(noQuery).searchParams.get('name'), 'orig');

  assert.equal(toOrigUrl('https://evil.com/media/ABC?format=jpg'), null);
  assert.equal(toOrigUrl('https://pbs.twimg.com/profile_images/ABC.jpg'), null);
});

test('x downloader filename maps format and rejects unsafe ids', () => {
  assert.equal(xDownloader.filename('https://pbs.twimg.com/media/ABC?format=png&name=small'), 'ABC.png');
  assert.equal(xDownloader.filename('https://pbs.twimg.com/media/ABC?format=jpeg'), 'ABC.jpg');
  assert.equal(xDownloader.filename('https://pbs.twimg.com/media/ABC'), 'ABC.jpg');
  assert.equal(xDownloader.filename('https://pbs.twimg.com/media/ABC?format=webp'), 'ABC.webp');
  assert.equal(xDownloader.filename('https://pbs.twimg.com/media/ABC?format=tiff'), null);
  assert.equal(xDownloader.filename('https://pbs.twimg.com/media/..?format=jpg'), null);
  assert.equal(mediaIdFromUrl('https://pbs.twimg.com/profile_images/ABC.jpg'), null);
});
test('filename round-trips to item id so downloads can be reconciled', () => {
  assert.equal(itemIdFromFilename('ABC123.png'), 'ABC123');
  assert.equal(itemIdFromFilename('ABC123.jpg'), 'ABC123');
  assert.equal(itemIdFromFilename('x-media/ABC123.webp'), 'ABC123');
  assert.equal(itemIdFromFilename('/home/u/Downloads/x-media/ABC123.jpg'), 'ABC123');
  assert.equal(itemIdFromFilename('ABC123 (1).jpg'), 'ABC123');
  assert.equal(itemIdFromFilename('..'), null);
  assert.equal(itemIdFromFilename(''), null);
});

test('transitions are idempotent when the item already left the queue', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B')], 'x', dl, 1);

  const once = fail(s, 'A', 3);
  const twice = fail(once, 'A', 3);
  assert.equal(twice.failureStreak, 1, 're-failing a removed item must not bump the streak');
  assert.equal(twice.items.length, 1);

  const done = succeed(s, 'A');
  const doneAgain = succeed(done, 'A');
  assert.deepEqual(doneAgain.seen, ['A'], 'seen must not gain duplicates');
  assert.equal(doneAgain.failureStreak, 0);
});

test('recover drops the item without counting a failure', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B')], 'x', dl, 1);
  s = recover(s, 'A', 'interrupted');
  assert.equal(s.items.length, 1);
  assert.equal(s.failureStreak, 0);
  assert.equal(s.lastError, 'interrupted');
  assert.equal(head(s)?.id, 'B');
});

test('media id drops a trailing extension so dedupe keys match', () => {
  assert.equal(mediaIdFromUrl('https://pbs.twimg.com/media/ABC123?format=jpg'), 'ABC123');
  assert.equal(mediaIdFromUrl('https://pbs.twimg.com/media/ABC123.jpg'), 'ABC123');
  assert.equal(mediaIdFromUrl('https://pbs.twimg.com/media/ABC123.png?name=orig'), 'ABC123');
});

test('collectMediaFromArticle keeps one ref per media id', async () => {
  const { collectMediaFromArticle } = await import('../sources/x/index.ts');

  const mkImg = (src: string) => {
    const img = { currentSrc: src, src, closest: (sel: string) => (sel === 'article' ? article : null) };
    return img;
  };

  const article = {
    querySelectorAll: () => [
      mkImg('https://pbs.twimg.com/media/AAA?format=jpg&name=small'),
      mkImg('https://pbs.twimg.com/media/AAA?format=jpg&name=orig'),
      mkImg('https://pbs.twimg.com/media/BBB?format=png&name=small'),
      mkImg('https://pbs.twimg.com/profile_images/CCC.jpg'),
    ],
  } as unknown as Element;

  const refs = collectMediaFromArticle(article);
  assert.deepEqual(refs.map((r) => r.id), ['AAA', 'BBB']);
});

test('collectMediaFromArticle excludes images owned by a nested article', async () => {
  const { collectMediaFromArticle } = await import('../sources/x/index.ts');

  type FakeEl = {
    name: string;
    parent: FakeEl | null;
    children: FakeEl[];
    attrs: Record<string, string>;
    src?: string;
    closest: (sel: string) => FakeEl | null;
    querySelectorAll: (sel: string) => FakeEl[];
  };

  const make = (name: string, parent: FakeEl | null = null): FakeEl => {
    const node: FakeEl = {
      name,
      parent,
      children: [],
      attrs: {},
      closest: (sel: string) => {
        let cur: FakeEl | null = node;
        while (cur) {
          if (sel === 'article' && cur.name === 'article') return cur;
          cur = cur.parent;
        }
        return null;
      },
      querySelectorAll: () => {
        const out: FakeEl[] = [];
        const walk = (n: FakeEl) => {
          if (n.name === 'img') out.push(n);
          n.children.forEach(walk);
        };
        walk(node);
        return out;
      },
    };
    if (parent) parent.children.push(node);
    return node;
  };

  const outer = make('article');
  const inner = make('article', outer);
  const innerImg = make('img', inner);
  innerImg.src = 'https://pbs.twimg.com/media/INNER?format=jpg&name=small';
  const outerImg = make('img', outer);
  outerImg.src = 'https://pbs.twimg.com/media/OUTER?format=jpg&name=small';

  const fromOuter = collectMediaFromArticle(outer as unknown as Element);
  assert.deepEqual(fromOuter.map((r) => r.id), ['OUTER']);

  const fromInner = collectMediaFromArticle(inner as unknown as Element);
  assert.deepEqual(fromInner.map((r) => r.id), ['INNER']);
});
