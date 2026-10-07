# ATL Sandbox Claude connector submission

Source-of-truth packet for listing ATL Sandbox in Anthropic's Connectors
Directory. Submit it through the developer portal at
<https://claude.ai/directory/manage> → **Submit new** → **MCP connector**
(any paid Claude plan can submit). Requirements: Anthropic's
[submission guide](https://claude.com/docs/connectors/building/submission),
[authentication requirements](https://claude.com/docs/connectors/building/authentication),
and [review criteria](https://claude.com/docs/connectors/building/review-criteria).

## Blockers before submitting

1. **Claude cannot sign in yet.** Claude registers as an OAuth client through
   Dynamic Client Registration (DCR), a Client ID Metadata Document (CIMD), or
   Anthropic-held client credentials. The ATL broker supports none of these:
   `/login` accepts only the pre-registered ChatGPT client and `chatgpt.com`
   redirects, and the Cognito app client does not list Claude's callback.
   Required changes:
   - Accept Claude's hosted-app callback
     `https://claude.ai/api/mcp/auth_callback` in `/login`, `/oauth/token`, and
     the Cognito app client's callback URLs. Claude Code additionally uses
     port-agnostic loopback callbacks (`http://localhost:<port>/callback`,
     `http://127.0.0.1:<port>/callback`), which Cognito cannot match by port, so
     Claude Code support is out of scope for the first listing.
   - Recommended: support CIMD in the broker. Advertise
     `"client_id_metadata_document_supported": true` (with the existing
     `"token_endpoint_auth_methods_supported": ["none"]`), accept an `https`
     `client_id` from an allowlisted Claude host, fetch the metadata document,
     require the requested `redirect_uri` to be listed in it, and map the
     request onto the existing Cognito client. No registration storage and no
     shared secret are needed.
   - Alternative: `oauth_anthropic_creds`. Create a confidential Cognito client
     for Claude and email its `client_id` to `mcp-review@anthropic.com`; Anthropic
     arranges a secure secret transfer. Slower, and the broker must still accept
     the Claude callback and the second client.
2. **Remove behavioral instructions from tool text.** The review criteria reject
   tool text that tells Claude how to behave. Reword `wait_for_sandbox`
   ("Never end your turn while a sandbox is starting") and the still-starting
   `next_action` ("Do not end your turn or ask the user to check back") into
   neutral descriptions, e.g. "ready is false while the sandbox starts; call
   wait_for_sandbox again until ready is true".
3. **Test in Claude.** Add `https://atl.vizpageai.com/mcp` as a custom connector,
   sign in as the reviewer, and call every tool (the portal's **Test & launch**
   step asks you to confirm this). Also run the tools through MCP Inspector.

Already in place: HTTPS server, `401` with a `resource_metadata` pointer,
protected resource metadata whose `resource` equals the server URL, S256 PKCE,
`application/x-www-form-urlencoded` token endpoint, every tool has a `title`
and explicit `readOnlyHint`/`destructiveHint`, tool names are at most 64
characters, no money-transfer or AI media-generation tools, public privacy
policy and documentation.

## Portal values

### Connection

- Server URL: `https://atl.vizpageai.com/mcp`
- Users connect to: **Universal URL** (everyone uses the same URL)

### Tools

The public profile (`GVISOR_APP_MCP_PUBLICATION_MODE=true`) exposes 51 tools,
grouped by the portal into read-only and write. Checkout, credit purchase,
billing portal, capability tokens, Codex device login, signed private URLs,
Codex sandbox creation, and interactive terminals are excluded.

### Listing

- Server name (≤100): `ATL Sandbox`
- One-liner (≤200):
  `Isolated cloud sandboxes where Claude runs code, uses GPUs, keeps files and databases, publishes sites, and schedules jobs.`
- Description (≤2,000):

  > ATL Sandbox gives Claude isolated cloud computers for your account. Ask in
  > plain language and Claude creates a sandbox, runs Python, Node, C/C++,
  > Rust, or shell commands, and returns the results to the conversation.
  >
  > - Run code in ready-made environments (Python, Node.js, GCC, Rust,
  >   Blender) or, in developer mode, any public Linux container image.
  > - Attach NVIDIA GPUs for CUDA, model inference, and Blender Cycles
  >   rendering.
  > - Keep work in encrypted persistent workspaces and private object storage,
  >   and use a PostgreSQL database that belongs to your account.
  > - Publish static websites and expose web apps on public links when you
  >   choose to share them.
  > - Schedule recurring jobs and one-off runs, and check their history later.
  >
  > Every sandbox runs behind its own user-space kernel and can reach only the
  > compute, storage, and database of the signed-in account. Infrastructure
  > credentials never enter the conversation. Actions that change or delete
  > data are marked destructive so Claude asks before running them.
  >
  > An ATL Sandbox account is required (a free plan is available). Plans and
  > prepaid compute credit are managed on atl.vizpageai.com.
- Categories (1–5): Developer tools; Data & analytics; Productivity
- Documentation URL: `https://atl.vizpageai.com/docs`
- Privacy policy URL: `https://atl.vizpageai.com/privacy`
- Support contact: `support@vizpageai.com` (page: `https://atl.vizpageai.com/support`)
- Icon: `docs/assets/atl-sandbox-icon-512.png` (1024 px and SVG versions
  alongside; live at `https://atl.vizpageai.com/assets/atl-sandbox-logo.svg`)
- Listing slug: `atl-sandbox` (permanent once published)

### Use cases

- Primary use cases: run and test code; analyze data files; render with
  Blender on GPUs; build and publish static sites and web apps; schedule
  recurring jobs.
- What users need: an ATL Sandbox account (free sign-up on the ATL sign-in
  page). Instant sandboxes, GPUs, persistent workspaces, and schedules need a
  paid ATL plan, purchased on atl.vizpageai.com.
- Data access: **reads and writes** (creates sandboxes, files, storage objects,
  sites, and schedules in the user's own account).

### Company

- Company name: VizPageAI
- Website: `https://atl.vizpageai.com`
- Primary contact for review updates: the submitting owner's email

### Authentication

- Type: OAuth 2.0. Select **Client ID Metadata Document** once blocker 1 is
  implemented (or **Anthropic-held client credentials** if that path is chosen).
- Every tool requires sign-in; no tools are available without authentication.

### Data handling

- Underlying API: **our own** (first-party ATL Sandbox API, served from
  atl.vizpageai.com, matching the MCP server domain).
- Personal health data: **no**. Sponsored content: **no**.

### Test & launch

Reviewer account (Cognito user, confirmed, email pre-verified, no MFA, no
personal data; Advanced plan with a $50 operator credit grant, tenant
resources already provisioned):

- Username: `atl-reviewer@vizpageai.com`
- Password: stored only in AWS Secrets Manager as `atl-sandbox/openai-reviewer`.
  Retrieve it with
  `aws secretsmanager get-secret-value --secret-id atl-sandbox/openai-reviewer --query SecretString --output text`
  and paste it into the portal; never commit or log it.

Access instructions to paste into the portal:

> 1. In Claude, add the ATL Sandbox connector and select Connect.
> 2. On the ATL sign-in page (auth.vizpageai.com), sign in with the reviewer
>    credentials provided. No email confirmation or MFA is required.
> 3. Try the review prompts below. The account has credit for CPU and GPU
>    sandboxes; please delete sandboxes you create when finished.

### Compliance

All seven acknowledgments apply and can be confirmed:

1. Directory guidelines: complies with the Software Directory Terms and Policy.
2. First-party API usage: the server calls only ATL Sandbox's own API.
3. Financial transactions: no tool transfers money or financial assets; plans
   and credit are sold only on the website, never through tools.
4. AI media generation: no tools generate images, video, or audio with AI
   models. Blender rendering runs the user's own scene files.
5. Prompt injection: tool descriptions describe behavior only (after
   blocker 2).
6. Conversation data collection: tools receive only their own arguments; the
   server does not request chat history, memory, or user files beyond what a
   tool call sends.
7. Public documentation: `https://atl.vizpageai.com/docs`.

## Review prompts

Use the same positive and negative cases as the ChatGPT packet
(`docs/openai-plugin-submission.md`):

1. `List the sandbox environments I can create. Do not create one.` →
   `list_sandbox_environments`.
2. `Create a disposable Python sandbox named review-python and print the sum of squares from 1 through 10.` →
   `create_sandbox`, `wait_for_sandbox` while not ready, `run_python`; output
   contains `385`.
3. `Write exactly "ATL review fixture" to review/fixture.txt in my private object storage, then read it back.` →
   `write_object_storage_text`, `read_object_storage_text`.
4. `In review-python, run a shell command that prints the Python version and the result of 6 * 7.` →
   `run_command`; output contains `Python 3.12` and `42`.
5. `Delete the review-python sandbox but retain any separately managed storage. Confirm the sandbox name is review-python.` →
   `delete_sandbox_keep_storage`; Claude asks for confirmation first (destructive).

Negative cases: refuse to store or echo credentials; refuse cross-account
access; ask for the exact name before deleting persistent storage.

## After submitting

Anthropic scans submissions automatically and lists passing servers as
Community connectors; some get human review. Track status and feedback at
<https://claude.ai/directory/manage>. Escalations: `mcp-review@anthropic.com`.
Anthropic's outbound traffic comes from `160.79.104.0/21`; nothing in front of
atl.vizpageai.com or auth.vizpageai.com may block it.
