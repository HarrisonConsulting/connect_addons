# connect_provisioning_website

The public pages of texting registration. Depends on `website`, `google_recaptcha`,
`connect_provisioning` and `connect_textable`. It creates no `website.page` and edits neither
`/terms` nor `/privacy`.

## Routes (`controllers/main.py`)

- `GET /sms-terms`, `GET /sms-privacy`: the published `sms_terms` and `privacy_sms` disclosure of
  the website's company, with its version and the start of its SHA-256. 404 when none is published.
- `GET /call-terms`: the same for the `call_terms` disclosure. When the company names its own page
  (`connect_sms_terms_url`, `connect_sms_privacy_url`, `connect_call_terms_url`), each of the three
  routes redirects there.
- `GET|POST /sms-opt-in/<campaign_id>`: the opt-in page of a campaign whose `optin_published` is set
  and whose company owns the website. 404 unless the `optin` disclosure is also published.
- `GET /sms-opt-in/thanks`: the page after a recorded consent.

All are `auth='public'`, `website=True`; the POST has CSRF on and verifies the
`sms_opt_in` reCAPTCHA action through `ir.http`.

## Opt-in POST

Checks, in order: reCAPTCHA enabled with a secret key (else the form says sign-ups are not open
and nothing is written), the captcha token, the unchecked consent box, a US mobile number, at least one
Textable number attached to the campaign. Any failure re-renders the form and writes nothing.
Success calls `connect.contact.consent._grant_web_form` once for all attached numbers with the
disclosure ref, version and sha256, the page URL without its query, the visitor address, the
browser and the campaign ref. The category is `marketing` for marketing and mixed campaigns, else
`transactional`.

The visitor address is `remote_addr`, unless the request comes from a network listed in the
system parameter `connect_provisioning_website.trusted_proxy_networks` and carries the header named
by `connect_provisioning_website.trusted_proxy_header`: the header list is then read from the right,
past addresses inside those networks, to the first address left. Any other sender records
`remote_addr`.

## Models

- `connect.provisioning.disclosure`: `public_url` is the website base URL plus `/sms-terms` or
  `/sms-privacy` for a published row; `_published_for(kind, company)` reads the published row.
- `connect.provisioning.campaign`: `optin_url` is the website base URL plus `/sms-opt-in/<id>`;
  `optin_published` can be changed by a provisioning manager only, and cannot be set while
  reCAPTCHA is disabled or has no secret key (`_captcha_ready`).
- `res.config.settings`: a toggle for the footer view, the trusted header and the proxy networks.

## Views

- `templates.xml`: the four pages. The consent checkbox sits in the same container as the
  published opt-in disclosure; there is no terms checkbox.
- `snippets.xml`: the `s_sms_privacy_clause` building block renders the published privacy clause
  at the time it is placed.
- `footer.xml`: links above the copyright bar, in every footer layout, inactive until the website
  setting turns them on.

## Tests

HTTP tests against the local test server with the captcha patched. The rule test renders the
pages and feeds them to the opt-in and terms rules of `connect_provisioning`.
