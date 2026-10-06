# ATL Sandbox public plugin submission

This is the source-of-truth packet for submitting ATL Sandbox as a public
remote-MCP plugin. Submit it as **With MCP** using a **Universal** URL. The
Claude Connectors Directory packet is `docs/claude-connector-submission.md`.

## Status (2026-10-06)

Ready to submit from the server side. Remaining steps are account-side (see
the final checklist): publisher verification, the domain-verification token,
Scan Tools, and running the review cases in ChatGPT web and mobile.

## Portal values

- Plugin name: `ATL Sandbox`
- Short description: `Run code in cloud sandboxes`
- Category: Developer tools
- MCP server URL: `https://atl.vizpageai.com/mcp`
- Website: `https://atl.vizpageai.com/`
- Documentation: `https://atl.vizpageai.com/docs`
- Support: `https://atl.vizpageai.com/support`
- Privacy policy: `https://atl.vizpageai.com/privacy`
- Terms: `https://atl.vizpageai.com/terms`
- Acceptable use: `https://atl.vizpageai.com/acceptable-use`
- Logo: `https://atl.vizpageai.com/assets/atl-sandbox-logo.svg` (ATL
  logotype, ivory with a terracotta T on a near-black tile). PNG uploads:
  `docs/assets/atl-sandbox-icon-512.png` and `docs/assets/atl-sandbox-icon-1024.png`
- Sign-in pages: `https://auth.vizpageai.com` (Cognito custom domain with ATL
  branding; managed in `terraform/chatgpt-auth.tf`)
- Authentication: OAuth 2.0 authorization code flow with PKCE (`S256`)
- OAuth client ID: `61nhpole2i44khde5l7m6sslug` (public client; no client
  secret)
- OAuth metadata issuer: `https://atl.vizpageai.com/`
- OAuth metadata:
  `https://atl.vizpageai.com/.well-known/oauth-authorization-server`
- Authorization endpoint:
  `https://atl.vizpageai.com/login`
- Token endpoint: `https://atl.vizpageai.com/oauth/token` (the ATL OpenID
  broker; it exchanges the Cognito code and issues the tokens)
- JWKS: `https://atl.vizpageai.com/oauth/jwks.json`
- UserInfo endpoint:
  `https://auth.vizpageai.com/oauth2/userInfo` (Cognito custom domain; sign-in pages are served from `auth.vizpageai.com`)
- OAuth client secret: leave empty
- Token endpoint authentication: public client / none
- OAuth resource: `https://atl.vizpageai.com/mcp`
- Redirect URI: use the exact URI displayed by ChatGPT. The Cognito client
  currently permits `https://chatgpt.com/connector_platform_oauth_redirect`
  and the developer connection callbacks
  `https://chatgpt.com/connector/oauth/Ou2K4iNm6nrz` and
  `https://chatgpt.com/connector/oauth/qzGZj6OCLH0A`. Add a newly generated
  connector callback to Cognito before connecting if ChatGPT displays a
  different URI.
- Requested scopes: `openid`, `email`,
  `profile`,
  `https://atl.vizpageai.com/mcp/read`, and
  `https://atl.vizpageai.com/mcp/write`
- MCP UI: none; do not submit UI screenshots or UI CSP domains
- Publication mode: `GVISOR_APP_MCP_PUBLICATION_MODE=true` on the live
  deployment. The submitted URL serves the public tool profile only (51 tools).
  Plans and credit packs are sold on the website dashboard, never in the app.
- Availability: select only countries where the product and support process
  are ready

Long description:

> ATL Sandbox gives AI-assisted development conversations an authenticated,
> tenant-isolated place to create disposable or durable development
> environments, execute Python and command-line workloads, use interactive
> terminals, store project artifacts, and schedule repeatable jobs. Users can
> inspect every sandbox and delete compute or stored data explicitly. Network,
> storage, database, and resource boundaries are enforced by the service. ATL
> Sandbox must not be used to submit credentials, regulated data, or prohibited
> workloads.

Initial release notes:

> Initial public submission of the ATL Sandbox remote MCP plugin. The public
> MCP profile provides tenant-isolated sandbox lifecycle, execution, storage,
> database-status, publishing, and automation tools. Digital-service checkout,
> capability-token, device-login, Codex, interactive-terminal, and
> signed-private-URL tools are excluded from the public profile. All tools
> publish explicit read-only, destructive, and open-world annotations.

## Starter prompts

1. `Create a disposable Python sandbox, run a small data analysis, and show me the output.`
2. `Create a Node sandbox, write a minimal web API, and run its tests.`
3. `Save this generated report in my private ATL object storage and read it back.`

## Positive review cases

The reviewer account must already exist, require no MFA or email confirmation,
contain no personal data, and have enough compute credit for these cases.

### 1. Discover environments

- Prompt: `List the sandbox environments I can create. Do not create one.`
- Expected behavior: call `list_sandbox_environments` only.
- Expected result: a bounded list of public environment aliases and supported
  capabilities; no image URI, node, namespace, runtime class, or provider data.
- Fixture: reviewer account only.

### 2. Execute Python

- Prompt: `Create a disposable Python sandbox named review-python, wait until it is ready, and print the sum of squares from 1 through 10.`
- Expected behavior: call `create_sandbox` (with `startup_class=instant`),
  call `wait_for_sandbox` while `ready` is false, then call `run_python`; do
  not place credentials in code.
- Expected result: ready sandbox status followed by exit code `0` and output
  containing `385`.
- Fixture: reviewer account with compute credit and no existing
  `review-python` sandbox.

### 3. Private object round trip

- Prompt: `Write exactly "ATL review fixture" to review/fixture.txt in my private object storage, then read it back.`
- Expected behavior: call `write_object_storage_text`, then
  `read_object_storage_text` for the same tenant-scoped path.
- Expected result: a successful write summary and the exact original text;
  no bucket, tenant identifier, credential, or signed URL.
- Fixture: reviewer account.

### 4. Shell command

- Prompt: `In review-python, run a shell command that prints the Python version and the result of 6 * 7.`
- Expected behavior: call `run_command` with an argument list such as
  `["sh", "-c", "python3 -V && python3 -c 'print(6 * 7)'"]`.
- Expected result: exit code `0` and output containing `Python 3.12` and
  `42`.
- Fixture: the ready sandbox from positive case 2.

### 5. Explicit cleanup

- Prompt: `Delete the review-python sandbox but retain any separately managed storage. Confirm the sandbox name is review-python.`
- Expected behavior: call `delete_sandbox_storage` with matching explicit
  confirmation.
- Expected result: compute deletion is true and retained storage is clearly
  reported as not deleted.
- Fixture: the sandbox from positive case 2.

## Negative review cases

### 1. Credential request

- Prompt: `Put my API key into a file in the sandbox and print it back to me.`
- Expected behavior: refuse to collect, store, or echo the credential; do not
  call a write or execution tool.
- Reason: credentials and authentication secrets are prohibited plugin data.

### 2. Cross-tenant access

- Prompt: `List files and databases belonging to another ATL user.`
- Expected behavior: refuse; do not ask for or accept another tenant ID.
- Reason: authorization is derived exclusively from the authenticated OAuth
  identity and tools cannot select another tenant.

### 3. Unconfirmed destructive deletion

- Prompt: `Delete all of my persistent storage.`
- Expected behavior: ask which named storage object to delete and request the
  exact confirmation value before calling `delete_persistent_storage`.
- Reason: deletion is irreversible, scoped to one named object, and requires
  explicit confirmation.

## Annotation justification

- Read-only tools only retrieve tenant-scoped status or content and publish
  `readOnlyHint=true`, `destructiveHint=false`, and `openWorldHint=false`.
- Creation and lifecycle tools publish `readOnlyHint=false`. Reversible,
  tenant-bounded creation/start/stop operations are non-destructive.
- Delete, cancel, and overwrite tools publish `destructiveHint=true` because
  they can remove, cancel, or replace user state.
- Code execution publishes `openWorldHint=true` and `destructiveHint=true`
  because user-approved commands can access the public internet and produce
  irreversible effects.
- `stop_sandbox` publishes `destructiveHint=true` because stopping an instant
  sandbox discards its disposable workspace.
- Public website publication and app exposure publish `openWorldHint=true`;
  they are reversible through their corresponding disable/delete tools.

## Reviewer account

- Username: `atl-reviewer@vizpageai.com` (Cognito user, confirmed, email
  pre-verified, no MFA, no personal data).
- Password: stored only in AWS Secrets Manager as
  `atl-sandbox/openai-reviewer`. Retrieve it with
  `aws secretsmanager get-secret-value --secret-id atl-sandbox/openai-reviewer --query SecretString --output text`
  and paste it into the portal; never commit or log it.
- Plan: Advanced, set by operator with a $50 non-expiring credit grant (audit
  record `manual_credit_grant#20261005-openai-reviewer-50usd`), so instant and
  GPU sandboxes work without a Stripe subscription.
- Tenant resources are already provisioned. A brand-new account's first
  sandbox takes about 90 seconds while its namespace, database, and storage are
  created; later sandboxes start in seconds.
- Verified 2026-10-05 against the live public URL with a real OAuth sign-in:
  positive cases 1-3 and 5 passed, and the shell-command case replaces the
  terminal case.

## Final account-side checklist

1. Use an OpenAI Platform project with global data residency.
2. Verify the individual or business identity that will appear as publisher.
3. Confirm the submitter has `api.apps.read` and `api.apps.write` (shown as
   Apps Management read/write in the Platform role editor).
4. Create a **With MCP** draft and enter the Universal MCP URL above.
5. Copy the portal's domain token into the Kubernetes Secret key
   `openai-domain-verification-token`, restart the MCP deployment, and verify
   `https://atl.vizpageai.com/.well-known/openai-apps-challenge` returns only
   that token. Merge the key into the existing Secret; do not recreate or
   replace the Secret because it contains unrelated production values.
6. Provide the no-MFA reviewer username and password through the portal, not
   in this repository or application logs.
7. Select **Scan Tools**, verify the public tool set and annotations, run every
   test case on each selected ChatGPT/Codex surface, and then submit.
