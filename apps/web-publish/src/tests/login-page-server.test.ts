// @ts-nocheck — load() return type includes void (SvelteKit generic), tests use runtime values
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { isRedirect } from '@sveltejs/kit';

// /login load(): starts the OAuth flow by redirecting to the provider's
// authorize URL. SvelteKit 3 refuses external redirect() targets unless
// explicitly allowed; the error used to be swallowed and rendered as text
// (redirect_external_not_allowed), breaking Sign In for every private share.

vi.mock('#lib/api.js', async (importOriginal) => {
	const mod = await importOriginal();
	return {
		...mod,
		getServerInfo: vi.fn(),
		getOAuthAuthorizeUrl: vi.fn()
	};
});

import * as api from '#lib/api.js';
import { load } from '../routes/login/+page.server.js';

const AUTHORIZE_URL =
	'https://login.entire.vc/login/oauth/authorize?client_id=x&state=s1&redirect_uri=https%3A%2F%2Fdocs.entire.vc%2Fapi%2Fauth%2Fcallback';

function makeCookies(values = {}) {
	const set = new Map();
	return {
		get: (k) => values[k],
		set: (k, v, opts) => set.set(k, { v, opts }),
		_set: set
	};
}

async function runLoad(search, cookieValues = {}) {
	const cookies = makeCookies(cookieValues);
	const url = new URL(`https://docs.entire.vc/login${search}`);
	try {
		const result = await load({ url, cookies });
		return { result, cookies };
	} catch (err) {
		return { thrown: err, cookies };
	}
}

describe('/login load()', () => {
	beforeEach(() => {
		vi.mocked(api.getServerInfo).mockResolvedValue({
			features: { oauth_enabled: true, oauth_provider: 'casdoor' }
		});
		vi.mocked(api.getOAuthAuthorizeUrl).mockResolvedValue({
			authorize_url: AUTHORIZE_URL,
			state: 's1'
		});
	});

	it('redirects 302 to the external OAuth authorize URL', async () => {
		const { thrown, result, cookies } = await runLoad('?return=%2Fbb-open%2Fnotes%2Fa.md');
		expect(result).toBeUndefined();
		expect(isRedirect(thrown)).toBe(true);
		expect(thrown.status).toBe(302);
		expect(thrown.location).toBe(AUTHORIZE_URL);
		expect(cookies._set.get('oauth_state').v).toBe('s1');
		expect(cookies._set.get('oauth_return').v).toBe('/bb-open/notes/a.md');
		expect(api.getOAuthAuthorizeUrl).toHaveBeenCalledWith(
			'casdoor',
			'https://docs.entire.vc/api/auth/callback'
		);
	});

	it('does not store an off-site return target (open redirect)', async () => {
		for (const ret of ['https%3A%2F%2Fevil.example%2F', '%2F%2Fevil.example%2F', '%2F%5Cevil.example']) {
			const { thrown, cookies } = await runLoad(`?return=${ret}`);
			expect(isRedirect(thrown)).toBe(true);
			expect(cookies._set.get('oauth_return').v).toBe('/');
		}
	});

	it('already logged in: redirects to a same-site return path', async () => {
		const { thrown } = await runLoad('?return=%2Fx%2Fy.md', { auth_token: 't' });
		expect(isRedirect(thrown)).toBe(true);
		expect(thrown.location).toBe('/x/y.md');
	});

	it('already logged in: off-site return falls back to /', async () => {
		const { thrown } = await runLoad('?return=https%3A%2F%2Fevil.example%2F', { auth_token: 't' });
		expect(isRedirect(thrown)).toBe(true);
		expect(thrown.location).toBe('/');
	});

	it('OAuth not configured: renders the message, no redirect', async () => {
		vi.mocked(api.getServerInfo).mockResolvedValue({ features: { oauth_enabled: false } });
		const { result, thrown } = await runLoad('');
		expect(thrown).toBeUndefined();
		expect(result.oauthEnabled).toBe(false);
	});
});
