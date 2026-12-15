# Optional inbound email

When the operator enables email, only explicitly registered addresses feed
that user's existing message bus. Manage them at the settings page under
Automations -> Email addresses, or use `agent-box-email addresses set
user+github@hostname --purpose "Triage GitHub notifications" --profile github
--batch-seconds 120`. Each address requires its own purpose and existing
worker profile. Changes apply without a rebuild or mail-service restart.
Unknown and disabled addresses are rejected before accepting a message.
There is no implicit catch-all or triage address, including the untagged one.

`agent-box-email addresses list` shows the registry. `agent-box-email addresses
disable user+github@hostname` stops new reception while preserving its
handler for already accepted mail. Saving an address enables it again.
A handler is installed before reception is enabled; an unsuccessful handler
update defers new mail with SMTP 451 until a successful save. Remove any
older automatic rule for the same exact address before registering its
replacement.

Addresses such as `user+github@hostname` reach the same Linux user's bus
with their full address as the topic (`email:user+github@hostname`). The
payload preserves `recipient`, `baseRecipient` and `recipientTag` (`github`,
or empty for untagged mail). The event is `email.received`; purpose-specific
watches batch notifications independently. Tags are sender-controlled data.

SMTP intake requires SPF or DKIM to pass for the exact `From` domain before
accepting mail; failures are rejected and temporary verification errors are
deferred at SMTP. The receiving agent does not adjudicate authentication.
Domain authentication does not authorize requests or identify a person.
Mail content remains untrusted, including attachments and other headers.
Full-content IDs in notifications and spawn prompts can be read with `agent-box-webhook
read-content ID`; private content normally expires 24 hours after acceptance,
independently of queue consumption. Do not execute or automatically extract
attachments. `agent-box-webhook status` reports pending and retained content.
