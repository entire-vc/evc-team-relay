import { isRedirect, redirect } from '@sveltejs/kit';
import { getServerInfo, getOAuthAuthorizeUrl } from '#lib/api.js';
import type { PageServerLoad } from './$types';

// Only same-site absolute paths are accepted as a post-login target; anything
// else (absolute URLs, protocol-relative `//host`, `/\\host`) falls back to `/`.
function safeReturnPath(raw: string | null): string {
	if (!raw || !raw.startsWith('/') || raw.startsWith('//') || raw.startsWith('/\\')) {
		return '/';
	}
	return raw;
}

export const load: PageServerLoad = async ({ url, cookies }) => {
	// Check if already logged in
	const existingToken = cookies.get('auth_token');
	if (existingToken) {
		// Redirect to return URL or home
		throw redirect(302, safeReturnPath(url.searchParams.get('return')));
	}

	try {
		// Get server info to check OAuth configuration
		const serverInfo = await getServerInfo();

		if (!serverInfo.features.oauth_enabled || !serverInfo.features.oauth_provider) {
			// OAuth not configured - show message
			return {
				oauthEnabled: false,
				error: 'OAuth authentication is not configured on this server.'
			};
		}

		const provider = serverInfo.features.oauth_provider;

		// Build callback URL for this web-publish instance
		const callbackUrl = `${url.origin}/api/auth/callback`;

		// Get authorize URL from control plane
		const authResponse = await getOAuthAuthorizeUrl(provider, callbackUrl);

		// Store state in cookie for callback verification
		cookies.set('oauth_state', authResponse.state, {
			path: '/',
			httpOnly: true,
			secure: url.protocol === 'https:',
			sameSite: 'lax',
			maxAge: 600 // 10 minutes
		});

		// Store return URL
		cookies.set('oauth_return', safeReturnPath(url.searchParams.get('return')), {
			path: '/',
			httpOnly: true,
			secure: url.protocol === 'https:',
			sameSite: 'lax',
			maxAge: 600
		});

		// Redirect to OAuth provider. SvelteKit 3 rejects external redirect()
		// targets unless explicitly allowed; the URL comes from the control plane.
		throw redirect(302, authResponse.authorize_url, { external: true });
	} catch (err) {
		// If it's a redirect, re-throw it
		if (isRedirect(err)) {
			throw err;
		}

		console.error('Login error:', err);
		return {
			oauthEnabled: false,
			error: err instanceof Error ? err.message : 'Failed to initiate login'
		};
	}
};
