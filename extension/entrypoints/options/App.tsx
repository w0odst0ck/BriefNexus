import { useEffect, useState } from 'react';

import { DEFAULT_SETTINGS, normalizeDir, type Settings } from '../../core/settings.ts';
import { loadSettings, saveSettings } from '../../lib/storage.ts';
import './style.css';

export default function Options() {
  const [dir, setDir] = useState(DEFAULT_SETTINGS.downloadDir);
  const [loading, setLoading] = useState(true);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void (async () => {
      const loaded: Settings = await loadSettings();
      setDir(loaded.downloadDir);
      setLoading(false);
    })();
  }, []);

  const persist = async (value: string): Promise<void> => {
    setStatus(null);
    setError(null);

    const normalized = normalizeDir(value);
    if (normalized === null) {
      setError('Enter a relative folder such as x-media/.');
      return;
    }

    const saved = await saveSettings({ downloadDir: normalized });
    if (!saved) {
      setError('Could not save settings.');
      return;
    }

    setDir(normalized);
    setStatus('Saved');
  };

  return (
    <main className="options">
      <h1>Settings</h1>

      <section className="card">
        <h2>Download location</h2>
        <p className="description">
          Relative to your browser's default download folder. Do not use an absolute path.
        </p>

        <form
          onSubmit={(event) => {
            event.preventDefault();
            void persist(dir);
          }}
        >
          <input
            type="text"
            aria-label="Download folder"
            value={dir}
            disabled={loading}
            onChange={(event) => {
              setDir(event.target.value);
              setStatus(null);
              setError(null);
            }}
          />
          <div className="actions">
            <button type="submit" className="primary" disabled={loading}>
              Save
            </button>
            <button
              type="button"
              className="secondary"
              disabled={loading}
              onClick={() => void persist(DEFAULT_SETTINGS.downloadDir)}
            >
              Restore default
            </button>
          </div>
        </form>

        {status && <p className="ok">{status}</p>}
        {error && <p className="error">{error}</p>}
      </section>
    </main>
  );
}
