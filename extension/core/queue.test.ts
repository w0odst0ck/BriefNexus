import { strict as assert } from 'node:assert';
import { test } from 'node:test';

import { buildFilename, isAllowedUrl, isSafeId } from './guard.ts';
import {
  dequeue,
  enqueue,
  clearAttempt,
  fail,
  head,
  markAttempt,
  nextReady,
  pause,
  pruneFailed,
  recordError,
  recover,
  succeed,
} from './queue.ts';
import { emptyState } from './types.ts';
import type { Downloader, MediaRef } from './types.ts';
import { jitterDelay, retryDelay, RETRY_DELAYS_MS } from './backoff.ts';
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

test('retryable failures do not pause the queue', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B'), ref('C')], 'x', dl, 1);
  s = fail(s, 'A', 3, 2);
  s = fail(s, 'B', 3, 2);
  s = fail(s, 'C', 3, 2);

  assert.equal(s.paused, false, 'three items each backing off is not a system failure');
  assert.equal(s.failureStreak, 0, 'only exhausted items count toward the streak');
  assert.equal(s.items.length, 3);
  assert.equal(s.failed.length, 0);
});

test('pauses once maxStreak items exhaust their retries', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B'), ref('C')], 'x', dl, 1);

  const exhaust = (id: string) => {
    s = fail(s, id, 3);
    s = fail(s, id, 3);
    s = fail(s, id, 3);
  };

  exhaust('A');
  assert.equal(s.paused, false);
  assert.equal(s.failureStreak, 1);
  exhaust('B');
  assert.equal(s.paused, false);
  exhaust('C');
  assert.equal(s.paused, true);
  assert.equal(s.failureStreak, 3);
  assert.deepEqual(s.failed, ['A', 'B', 'C']);
});

test('enqueue ignores ids that already exhausted their retries', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1);
  s = fail(s, 'A', 3);
  s = fail(s, 'A', 3);
  s = fail(s, 'A', 3);
  assert.deepEqual(s.failed, ['A']);

  s = enqueue(s, [ref('A')], 'x', dl, 9);
  assert.equal(s.items.length, 0, 'an abandoned id must not be re-queued');
  assert.deepEqual(s.failed, ['A']);
});

test('fail keeps the item queued and schedules a retry after the first failure', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1);

  s = fail(s, 'A', 3, 50_000);
  assert.equal(s.items.length, 1);
  const item = s.items[0];
  assert.ok(item);
  assert.equal(item.attempts, 1);
  assert.equal(item.nextAttemptAt, 80_000);
  assert.ok(item.nextAttemptAt > 50_000);
  assert.equal(item.lastDownloadId, null);
  assert.equal(s.failureStreak, 0, 'a retryable failure is not a system-level failure');
  assert.equal(s.paused, false);
  assert.deepEqual(s.failed, []);
});

test('fail moves the item to failed after the third failure', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1);

  s = fail(s, 'A', 3, 1_000);
  s = fail(s, 'A', 3, 2_000);
  s = fail(s, 'A', 3, 3_000);

  assert.equal(s.items.length, 0);
  assert.deepEqual(s.failed, ['A']);
  assert.equal(s.failureStreak, 1, 'only the exhausted attempt counts');
  assert.equal(s.paused, false, 'one exhausted item is below the pause threshold');

  const again = fail(s, 'A', 3, 4_000);
  assert.equal(again, s);
  assert.deepEqual(again.failed, ['A']);
});

test('nextReady skips items that are backing off and returns a later ready item', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B')], 'x', dl, 1);
  s = fail(s, 'A', 10, 1_000);

  assert.equal(nextReady(s, 1_000)?.id, 'B');
  assert.equal(nextReady(s, 31_000)?.id, 'A');
});

test('nextReady returns null while every item is backing off', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B')], 'x', dl, 1);
  s = fail(s, 'A', 10, 1_000);
  s = fail(s, 'B', 10, 1_000);

  assert.equal(nextReady(s, 1_000), null);
  assert.equal(nextReady(s, 31_000)?.id, 'A');
});

test('markAttempt records the download id and clears the backoff window', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A'), ref('B')], 'x', dl, 1);
  s = fail(s, 'A', 10, 1_000);
  s = markAttempt(s, 'A', 4242);

  const item = s.items[0];
  assert.ok(item);
  assert.equal(item.attempts, 1);
  assert.equal(item.lastDownloadId, 4242);
  assert.equal(item.nextAttemptAt, 0);
  assert.equal(nextReady(s, 1_000)?.id, 'A');
  assert.equal(s.items[1]?.lastDownloadId, null);
});

test('succeed clears the id from failed without leaving it queued', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1);
  s = fail(s, 'A', 3, 1_000);
  s = fail(s, 'A', 3, 2_000);
  s = fail(s, 'A', 3, 3_000);
  assert.deepEqual(s.failed, ['A']);
  assert.equal(s.items.length, 0);

  const direct = { ...s, items: [...s.items, { ...ref('A'), attempts: 0, nextAttemptAt: 0, lastDownloadId: null, url: 'https://pbs.twimg.com/media/A?format=jpg', filename: 'A.jpg', source: 'x', addedAt: 4 }] };
  const done = succeed(direct, 'A');

  assert.deepEqual(done.failed, [], 'succeed must clear a previously abandoned id');
  assert.deepEqual(done.seen, ['A']);
  assert.equal(done.items.length, 0);
});

test('pause(false) clears the failure streak', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1);
  s = fail(s, 'A', 1);
  s = fail(s, 'A', 1);
  s = fail(s, 'A', 1);
  assert.equal(s.paused, true);
  s = pause(s, false);
  assert.equal(s.paused, false);
  assert.equal(s.failureStreak, 0);
});

test('retryDelay follows the backoff schedule and clamps out-of-range attempts', () => {
  assert.deepEqual([...RETRY_DELAYS_MS], [30_000, 120_000, 600_000]);
  assert.equal(retryDelay(1), 30_000);
  assert.equal(retryDelay(2), 120_000);
  assert.equal(retryDelay(3), 600_000);
  assert.equal(retryDelay(4), 600_000);
  assert.equal(retryDelay(99), 600_000);
  assert.equal(retryDelay(0), 30_000);
  assert.equal(retryDelay(-1), 30_000);
  assert.equal(retryDelay(Number.NaN), 30_000);
  assert.equal(retryDelay(Number.POSITIVE_INFINITY), 30_000);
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

  let removed = fail(s, 'A', 3);
  removed = fail(removed, 'A', 3);
  removed = fail(removed, 'A', 3);
  assert.deepEqual(removed.failed, ['A']);
  const again = fail(removed, 'A', 3);
  assert.equal(again, removed, 're-failing a removed item must not bump the streak');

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

test('pruneFailed forgets abandoned ids after the ttl so they can be retried', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1_000);
  s = fail(s, 'A', 3, 2_000);
  s = fail(s, 'A', 3, 3_000);
  s = fail(s, 'A', 3, 4_000);
  assert.deepEqual(s.failed, ['A']);
  assert.equal(s.failedAt['A'], 4_000);

  const stillFresh = pruneFailed(s, 10_000, 10_000);
  assert.deepEqual(stillFresh.failed, ['A'], 'inside the ttl the id stays abandoned');

  const expired = pruneFailed(s, 10_000, 20_000);
  assert.deepEqual(expired.failed, [], 'past the ttl the id is forgotten');
  assert.deepEqual(expired.failedAt, {});

  const requeued = enqueue(expired, [ref('A')], 'x', dl, 21_000);
  assert.equal(requeued.items.length, 1, 'a forgotten id can queue again');
  assert.equal(requeued.items[0]?.attempts, 0);
});

test('missing download records do not consume the retry budget', () => {
  let s = emptyState();
  s = enqueue(s, [ref('A')], 'x', dl, 1_000);
  assert.equal(s.items[0]?.attempts, 0);

  const cleared = clearAttempt(s, 'A');
  assert.equal(cleared.items[0]?.attempts, 0);
  assert.equal(cleared.items[0]?.lastDownloadId, null);
  assert.equal(cleared.items[0]?.nextAttemptAt, 0);
  assert.equal(cleared.failureStreak, 0);
});
