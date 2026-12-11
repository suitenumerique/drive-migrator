import {
  RESANA_RETURN_STORAGE_KEY,
  getConnectPath,
  getMigrationDestination,
  isMigrationTarget,
  needsProConnect,
  takeResanaReturnPath,
} from '../migrationTarget';

describe('isMigrationTarget', () => {
  it.each(['lasuite-fichiers', 'archive-zip'])('accepts %s', (value) => {
    expect(isMigrationTarget(value)).toBe(true);
  });

  it.each([null, '', 'drive', 'archive'])('rejects %s', (value) => {
    expect(isMigrationTarget(value)).toBe(false);
  });
});

describe('needsProConnect', () => {
  it('requires ProConnect for La Suite Fichiers', () => {
    expect(needsProConnect('lasuite-fichiers')).toBe(true);
  });

  it('does not require ProConnect for a zip archive', () => {
    expect(needsProConnect('archive-zip')).toBe(false);
  });
});

describe('getConnectPath', () => {
  it('keeps the chosen target in the connect query', () => {
    expect(getConnectPath('archive-zip')).toBe('/connect?target=archive-zip');
    expect(getConnectPath('lasuite-fichiers')).toBe(
      '/connect?target=lasuite-fichiers',
    );
  });
});

describe('getMigrationDestination', () => {
  it('maps a zip archive to the archive destination', () => {
    expect(getMigrationDestination('archive-zip')).toBe('archive');
  });

  it('maps La Suite Fichiers to Drive', () => {
    expect(getMigrationDestination('lasuite-fichiers')).toBe('drive');
  });
});

describe('takeResanaReturnPath', () => {
  afterEach(() => sessionStorage.clear());

  it('returns the stored path once', () => {
    sessionStorage.setItem(
      RESANA_RETURN_STORAGE_KEY,
      '/org-admin/?organization=12',
    );

    expect(takeResanaReturnPath()).toBe('/org-admin/?organization=12');
    expect(takeResanaReturnPath()).toBeNull();
  });

  it.each(['https://evil.example', '//evil.example', 'org-admin'])(
    'ignores %s, which is not a same-origin path',
    (value) => {
      sessionStorage.setItem(RESANA_RETURN_STORAGE_KEY, value);

      expect(takeResanaReturnPath()).toBeNull();
      expect(sessionStorage.getItem(RESANA_RETURN_STORAGE_KEY)).toBeNull();
    },
  );
});
