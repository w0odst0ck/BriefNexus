import { browser } from 'wxt/browser';
import { defineContentScript } from 'wxt/utils/define-content-script';

import { ENABLED_KEY } from '../core/constants.ts';
import type { Msg } from '../core/constants.ts';
import type { MediaRef } from '../core/types.ts';
import { triggerFor } from '../sources/index.ts';

const CHUNK = 20;

async function sendAll(refs: MediaRef[]): Promise<void> {
  for (let i = 0; i < refs.length; i += CHUNK) {
    const slice = refs.slice(i, i + CHUNK);
    try {
      await browser.runtime.sendMessage({ type: 'enqueue', refs: slice } satisfies Msg);
    } catch {
      // Background asleep or restarting; the like is simply not captured.
    }
  }
}

export default defineContentScript({
  matches: ['https://x.com/*', 'https://twitter.com/*'],
  runAt: 'document_idle',

  async main() {
    const trigger = triggerFor('x');
    if (!trigger) return;

    let stopObserver: (() => void) | null = null;

    function start() {
      if (stopObserver) return;
      stopObserver = trigger!.observe({
        onAdd(refs) {
          void sendAll(refs);
        },
        onRemove(ids) {
          void browser.runtime
            .sendMessage({ type: 'remove', ids } satisfies Msg)
            .catch(() => undefined);
        },
      });
    }

    function stop() {
      stopObserver?.();
      stopObserver = null;
    }

    let enabled = false;
    let sawToggle = false;

    browser.storage.onChanged.addListener((changes, area) => {
      if (area !== 'local' || !changes[ENABLED_KEY]) return;
      sawToggle = true;
      apply(changes[ENABLED_KEY].newValue === true);
    });

    function apply(next: boolean) {
      if (next === enabled) return;
      enabled = next;
      if (enabled) start();
      else stop();
    }

    let initial = false;
    try {
      const got = await browser.storage.local.get(ENABLED_KEY);
      initial = got[ENABLED_KEY] === true;
    } catch {
      initial = false;
    }

    if (!sawToggle) apply(initial);
  },
});