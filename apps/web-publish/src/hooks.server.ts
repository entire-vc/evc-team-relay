import { WEB_FRAME_ANCESTORS } from '$app/env/private';
import type { Handle } from '@sveltejs/kit/hooks';
import buildSha from '../BUILD_SHA?raw';

const revision = buildSha.trim();

export const handle: Handle = async ({ event, resolve }) => {
	const response = await resolve(event);

	// X-Frame-Options omitted — frame-ancestors CSP is the modern replacement
	// and supports allowlists; X-Frame-Options only supports DENY/SAMEORIGIN.
	response.headers.set('X-Content-Type-Options', 'nosniff');
	response.headers.set('Referrer-Policy', 'strict-origin-when-cross-origin');

	const frameAncestors = WEB_FRAME_ANCESTORS
		? `'self' ${WEB_FRAME_ANCESTORS}`
		: "'none'";

	// SvelteKit authorizes its own bootstrap with a per-response nonce. Keep
	// that policy and add the deployment's runtime frame allowlist.
	const pagePolicy = response.headers.get('Content-Security-Policy');
	const isSvg = response.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() === 'image/svg+xml';
	if (pagePolicy) {
		response.headers.set('Content-Security-Policy', `${pagePolicy}; frame-ancestors ${frameAncestors}`);
	} else if (isSvg) {
		// Proxied SVGs are still displayable via <img>. Navigating to the asset
		// directly must not grant an uploaded document the application's origin.
		response.headers.set('Content-Security-Policy', [
			"default-src 'none'",
			"script-src 'none'",
			"style-src 'unsafe-inline'",
			"img-src 'self' data: https:",
			"frame-ancestors 'none'",
			'sandbox'
		].join('; '));
	} else {
		response.headers.set('Content-Security-Policy', `default-src 'none'; frame-ancestors ${frameAncestors}`);
	}

	if (/^[0-9a-f]{40}$/.test(revision)) response.headers.set('X-Web-Publish-Revision', revision);
	response.headers.set(
		'Permissions-Policy',
		'geolocation=(), microphone=(), camera=(), payment=(), usb=()'
	);

	return response;
};
