import { describe, expect, it } from 'vitest';
import { publishedNoteFooter } from './storefront.server.js';

describe('published note footer', () => {
	it.each([
		['docs.entire.vc', 'Entire VC Team Relay', 'https://entire.vc/team-relay?utm_source=webpublish'],
		['docs.teamrelay.ru', 'Team Relay', 'https://teamrelay.ru/?utm_source=webpublish']
	])('uses the configured storefront for %s', (domain, label, href) => {
		expect(publishedNoteFooter(domain)).toEqual({ label, href });
	});

	it.each([undefined, 'docs.example.com', 'docs.teamrelay.ru.example.com'])('omits attribution on %s', (domain) => {
		expect(publishedNoteFooter(domain)).toBeNull();
	});
});
