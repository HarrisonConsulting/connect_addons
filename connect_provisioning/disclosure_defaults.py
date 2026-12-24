"""The starting text of each public disclosure. A company publishes it as it is, edits it,
or cites its own page instead. Counsel review is the company's to arrange."""

DEFAULT_BODIES = {
    'privacy_sms': """<p><strong>Text messaging.</strong> If you opt in to text messages from {brand}, we collect your mobile phone number and the date and time you agreed. We use them to send the messages you asked for and to keep a record of your consent.</p>
<p>Mobile information, including phone numbers and text message consent, will not be shared with or sold to third parties or affiliates for marketing or promotional purposes. Service providers who help us send messages use your information only for that purpose.</p>
<p>We exclude text messaging opt-in data and consent from any other sharing described in this policy, and that includes sharing with our affiliates.</p>
<p>Message types and frequency: {frequency}. Reply STOP at any time to cancel. Reply HELP for help.</p>
<p>Retention: we keep your number and your consent record while you receive messages and for four years afterwards, so we can show when and how you agreed. Security: we protect this information with access controls and encryption in transit.</p>
<p>Questions: email {support_email} or call {support_phone}.</p>""",
    'sms_terms': """<h1>{brand} text messaging terms</h1>
<p>{brand} sends text messages for the {program} program to people who opt in. {frequency}. Message and data rates may apply.</p>
<p>Reply STOP, END, UNSUBSCRIBE, CANCEL or QUIT to stop receiving messages. Reply HELP for help, or call {support_phone} or email {support_email}.</p>
<p>You opt in and opt out on the same phone number that receives the messages. Consent is not a condition of any purchase or service.</p>
<p>No mobile information is shared with third parties or affiliates for marketing or promotional purposes. Read our <a href="{privacy_url}">privacy policy</a>.</p>""",
    'optin': """<p>By checking this box, I agree to receive {program} text messages from {brand} at the mobile number I entered. {frequency}. Message and data rates may apply. Reply HELP for help or STOP to cancel. Consent is not a condition of any purchase or service. See our <a href="{terms_url}">terms</a> and <a href="{privacy_url}">privacy policy</a>.</p>""",
    'call_terms': """<h1>{brand} calling terms</h1>
<p><strong>Recording and transcription.</strong> Calls with {brand} may be recorded and transcribed, including while the call is in progress. Software may read the transcript to summarise and classify the call and to show our staff information that helps them answer you.</p>
<p><strong>Your choice.</strong> If you do not want a call recorded or transcribed, tell the person you are speaking with, or end the call and reach us in writing.</p>
<p><strong>Use and sharing.</strong> We use recordings and transcripts to serve you, to keep an accurate account of what was agreed and to improve our service. Service providers who help us carry or process calls use them only for that purpose. We do not sell them.</p>
<p><strong>Retention and access.</strong> We keep recordings and transcripts only as long as we need them for these purposes or as the law requires. To ask for a copy or for deletion, email {support_email} or call {support_phone}.</p>""",
}
