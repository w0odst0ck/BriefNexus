import { useCallback, useEffect, useState } from 'react';
import { browser } from 'wxt/browser';
import type { QueueState } from '../../core/types.ts';
import type { Msg } from '../../core/constants.ts';
import './style.css';

interface Reply {
  ok: boolean;
  reason?: string;
  state?: QueueState;
  enabled?: boolean;
}

async function call(message: Msg): Promise<Reply> {
  try {
    const reply = (await browser.runtime.sendMessage(message)) as Reply | undefined;
    return reply ?? { ok: false, reason: 'no response' };
  } catch (error) {
    return { ok: false, reason: error instanceof Error ? error.message : 'send failed' };
  }
}

export default function Popup() {
  const [state, setState] = useState<QueueState | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmingClear, setConfirmingClear] = useState(false);

  const load = useCallback(async (): Promise<string | null> => {
    const reply = await call({ type: 'state' });
    if (reply.ok && reply.state) {
      setState(reply.state);
      setEnabled(reply.enabled === true);
      return null;
    }
    return reply.reason ?? 'background unreachable';
  }, []);

  useEffect(() => {
    void (async () => {
      setError(await load());
    })();
    const timer = setInterval(() => {
      void (async () => {
        setError(await load());
      })();
    }, 3000);
    return () => clearInterval(timer);
  }, [load]);

  useEffect(() => {
    if (state && state.items.length === 0) setConfirmingClear(false);
  }, [state]);

  const run = async (message: Msg) => {
    const reply = await call(message);
    if (!reply.ok) {
      await load();
      setError(reply.reason ?? 'action failed');
      return;
    }
    setError(await load());
  };

  if (!state) {
    return (
      <div className="popup">
        <header>
          <strong>X Media Grab</strong>
        </header>
        <p className="error">{error ?? 'Loading…'}</p>
      </div>
    );
  }

  const newUser = state.items.length === 0 && state.seen.length === 0;
  const queued = state.items.length;

  return (
    <div className="popup">
      <header>
        <strong>X Media Grab</strong>
        <button
          className={enabled ? 'on' : 'off'}
          onClick={() => void run({ type: 'setEnabled', enabled: !enabled })}
        >
          {enabled ? 'On' : 'Off'}
        </button>
      </header>

      <dl>
        <div>
          <dt>Queued</dt>
          <dd>
            {queued}
            {queued > 0 && (
              <button className="link clear" onClick={() => setConfirmingClear(true)}>
                Clear
              </button>
            )}
          </dd>
        </div>
        <div>
          <dt>Saved</dt>
          <dd>{state.seen.length}</dd>
        </div>
        {state.failed.length > 0 && (
          <div>
            <dt>Failed</dt>
            <dd>{state.failed.length}</dd>
          </div>
        )}
      </dl>

      {newUser && (
        <p className="hint">
          {enabled
            ? "It's on. Like a post with images on X.com to try it."
            : 'Turn it on, then like posts with images on X.com. Images download automatically.'}
        </p>
      )}

      {confirmingClear && queued > 0 && (
        <div className="confirm">
          <p>
            {queued} {queued === 1 ? 'image is' : 'images are'} still waiting to download. Clearing
            stops them from being downloaded. Images already saved are not affected and will not be
            downloaded again.
          </p>
          <div className="confirm-actions">
            <button onClick={() => setConfirmingClear(false)}>Cancel</button>
            <button
              className="danger"
              onClick={() => {
                setConfirmingClear(false);
                void run({ type: 'clearQueue' });
              }}
            >
              Clear {queued}
            </button>
          </div>
        </div>
      )}

      {state.paused && (
        <div className="alert">
          <p>Paused after {state.failureStreak} failed downloads.</p>
          <button onClick={() => void run({ type: 'resume' })}>Resume</button>
        </div>
      )}

      {state.lastError && <p className="error">{state.lastError}</p>}
      {error && <p className="error">{error}</p>}

      <footer>
        <button
          disabled={!enabled || state.items.length === 0 || state.paused}
          onClick={() => void run({ type: 'drainNow' })}
        >
          Download next now
        </button>
      </footer>

      <div className="settings-row">
        <button className="link" onClick={() => void browser.runtime.openOptionsPage()}>
          Settings
        </button>
      </div>
    </div>
  );
}
