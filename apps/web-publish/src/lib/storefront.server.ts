// Match the configured deployment domain. The request URL and share data
// cannot change the destination or contribute any attribution parameters.
const storefronts = new Map([
	['docs.entire.vc', { label: 'Entire VC Team Relay', productUrl: 'https://entire.vc/team-relay' }],
	['docs.teamrelay.ru', { label: 'Team Relay', productUrl: 'https://teamrelay.ru' }]
]);

export function publishedNoteFooter(domain: string | undefined) {
	const storefront = storefronts.get(domain ?? '');
	if (!storefront) return null;

	const href = new URL(storefront.productUrl);
	href.searchParams.set('utm_source', 'webpublish');
	return { label: storefront.label, href: href.href };
}
