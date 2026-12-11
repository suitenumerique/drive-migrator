'use client';

import { Loader } from '@gouvfr-lasuite/cunningham-react';
import { useRouter, useSearchParams } from 'next/navigation';
import { Suspense, useEffect, useRef } from 'react';

import {
  MIGRATION_TARGET_STORAGE_KEY,
  getConnectPath,
  isMigrationTarget,
  takeResanaReturnPath,
} from '@/core/migrationTarget';

import './page.scss';

/**
 * Pure transit page: this is where the backend redirects the browser back to
 * after the Keycloak/bridge round-trip (RESANA_MIGRATOR_REDIRECT_URL_SUCCESS
 * / _FAILURE), since that redirect target is a fixed URL with no target
 * query param. Forwards to the page that started the login when one is
 * stored (the admin page), else back to /connect with the stored target.
 * Either way the resana_error flag goes along.
 */
function ConnectResanaContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  // StrictMode runs effects twice in development: a second run would find
  // the return path already taken and redirect to /connect or /.
  const forwarded = useRef(false);

  useEffect(() => {
    if (forwarded.current) {
      return;
    }
    forwarded.current = true;
    // A login started outside the migration flow (the admin page) goes back
    // where it started, not through /connect.
    const returnPath = takeResanaReturnPath();
    if (returnPath) {
      const failed = searchParams.get('resana_error') === '1';
      const separator = returnPath.includes('?') ? '&' : '?';
      router.replace(
        failed ? `${returnPath}${separator}resana_error=1` : returnPath,
      );
      return;
    }
    const storedTarget = sessionStorage.getItem(MIGRATION_TARGET_STORAGE_KEY);
    const target = isMigrationTarget(storedTarget) ? storedTarget : null;
    if (!target) {
      router.replace('/');
      return;
    }

    const flag =
      searchParams.get('resana_connected') === '1'
        ? 'resana_connected=1'
        : searchParams.get('resana_error') === '1'
          ? 'resana_error=1'
          : null;

    router.replace(`${getConnectPath(target)}${flag ? `&${flag}` : ''}`);
  }, [router, searchParams]);

  return (
    <div className="resana-connect-page container">
      <Loader />
    </div>
  );
}

export default function ConnectResana() {
  return (
    <Suspense fallback={null}>
      <ConnectResanaContent />
    </Suspense>
  );
}
