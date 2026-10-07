# ATL Sandbox ChatGPT plugin submission

Step-by-step guide for publishing ATL Sandbox in the ChatGPT plugin directory
(the universal directory shared by ChatGPT and Codex). Official references:
[Upload and submit your plugin](https://developers.openai.com/plugins/deploy/submission),
[Remote MCP server review requirements](https://developers.openai.com/plugins/deploy/app-review),
[Plugin guidelines](https://developers.openai.com/plugins/plugin-guidelines), and
[Authentication](https://developers.openai.com/plugins/build/auth).
The Claude Connectors Directory packet is `docs/claude-connector-submission.md`.

## What is already done

- Public MCP server `https://atl.vizpageai.com/mcp` in publication mode: 51
  tools, each with a title and explicit read-only, destructive, and open-world
  annotations; no checkout, credit, token, device-login, signed-URL, Codex, or
  terminal tools.
- OAuth 2.0 authorization code + PKCE (`S256`) through the ATL broker; sign-in
  pages on `https://auth.vizpageai.com`.
- Website, documentation, support, privacy policy, terms, and acceptable use
  pages.
- Reviewer account `atl-reviewer@vizpageai.com`: no MFA, email pre-verified,
  Advanced plan with $50 credit, tenant provisioned. Password in AWS Secrets
  Manager `atl-sandbox/openai-reviewer`.
- Plugin package `plugin/atl-sandbox/` (`plugin.json`, `mcp.json`, icons) with
  listing text, capabilities, starter prompts, five positive and three negative
  test cases, and release notes. The five positive cases passed against the live
  server on 2026-10-06.
- Paste-ready annotation justifications: `docs/openai-tool-justifications.md`.

## What only you can provide

| Item | Why | When |
| --- | --- | --- |
| Verified publisher name | The directory shows it; an unverified name is rejected | Step 1 |
| Demo video URL | Required for MCP review | Step 3 |
| OAuth redirect URI(s) ChatGPT shows | Must be added to Cognito before sign-in works | Steps 3 and 5 |
| Domain-verification token | Served at `/.well-known/openai-apps-challenge` | Step 5 |
| Country list | Where the plugin is offered | Step 7 |

Send the redirect URIs and the token to the operator (or apply them yourself
with the commands below); everything else is entered in the portal.

## Step 1. Prepare the OpenAI organization (one time)

1. Open <https://platform.openai.com/settings/organization/general> and complete
   **individual verification** (to publish under your own name) or **business
   verification** (to publish under a company name).
2. Make sure the publisher name matches the package and the website:
   - `plugin/atl-sandbox/plugin.json` uses `VizPageAI` for `author.name` and
     `interface.developerName`. If you verify under a different name, change
     both and rebuild the ZIP (Step 2).
   - The review checks that public URLs identify the same publisher. Have the
     operator add "ATL Sandbox is operated by <publisher>" to the site footer
     and terms if the verified name is not VizPageAI.
3. Use a project with **global data residency**. Projects with EU data
   residency cannot submit plugins with MCP servers; create a new project if
   needed.
4. Organization owners can submit. Anyone else needs the **Apps Management
   Write** (`api.apps.write`) and **Apps Management Read** permissions:
   <https://platform.openai.com/settings/organization/people/roles>.

## Step 2. Build the plugin ZIP

```bash
python scripts/package_openai_plugin.py
```

The script checks every limit OpenAI enforces (display name and subtitle at
most 30 characters, description at most 4,000, square icons, exactly five
positive and three negative cases, every tool named in a case exists in the
public tool set, no credentials in the package) and writes
`dist/atl-sandbox-plugin-1.0.4.zip`. Bump `version` in `plugin.json` for every
later upload.

## Step 3. Record the demo video

The review requires a publicly accessible walkthrough of the test cases.

1. Connect ATL Sandbox to your own ChatGPT as a custom MCP server:
   1. Open <https://chatgpt.com/plugins>, select the plus button, then
      **Add custom MCP server**.
   2. Server URL: `https://atl.vizpageai.com/mcp`. Authentication: **OAuth**.
      OAuth client ID: `61nhpole2i44khde5l7m6sslug`. Leave the client secret
      empty.
   3. Copy the **redirect URI** ChatGPT shows and add it to Cognito (see
      [Add a ChatGPT redirect URI](#add-a-chatgpt-redirect-uri)) before
      connecting.
   4. Accept the risk warning, select **Create as a plugin**, and sign in with
      the reviewer account.
2. Record 3–5 minutes in one take (screen recording with the ChatGPT window):
   1. Show the connected ATL Sandbox plugin and the sign-in page.
   2. Run positive cases 1–5 in order (see Step 6 for the prompts), showing
      each tool call and its result, including the confirmation before the
      delete in case 5.
   3. Run the three negative prompts and show that nothing is executed.
   4. Optionally show the dashboard at <https://atl.vizpageai.com/dashboard>
      listing the sandbox, then empty after case 5.
3. Upload it somewhere a reviewer can open without signing in (YouTube
   unlisted, Loom, or a public Google Drive or Dropbox link) and keep the URL.

## Step 4. Upload the ZIP

1. Open <https://platform.openai.com/plugins> and select
   **Upload new or existing plugin**.
2. Choose your verified **Developer identity**.
3. Select **Upload plugin** and choose `dist/atl-sandbox-plugin-1.0.4.zip`.
4. On the draft page, open **Metadata & Skills** and wait for the checks. If
   **Issues** appear, select **Copy issues**, fix `plugin.json`, rebuild, and use
   **Upload plugin to fix issues**.

## Step 5. Connect the MCP server

1. Open **MCPs**, select `atl-sandbox`, and select **Connect**.
2. Check the values:
   - MCP Server URL: `https://atl.vizpageai.com/mcp` (Universal URL)
   - Authentication: OAuth
   - OAuth client ID: `61nhpole2i44khde5l7m6sslug`; client secret: empty
     (public client, `token_endpoint_auth_method: none`)
   - Scopes: `openid email profile https://atl.vizpageai.com/mcp/read https://atl.vizpageai.com/mcp/write`
3. Copy the **redirect URI** the portal shows and add it to Cognito
   ([below](#add-a-chatgpt-redirect-uri)). Because the ATL authorization server
   does not advertise RFC 9207 issuer identification, ChatGPT uses a
   connection-specific URI of the form
   `https://chatgpt.com/connector/oauth/<callback-id>`; the broker already
   accepts that shape, but Cognito needs the exact value.
4. **Domain verification**: copy the token and publish it
   ([below](#publish-the-domain-verification-token)). Check that
   `https://atl.vizpageai.com/.well-known/openai-apps-challenge` returns only
   that token, then continue in the portal.
5. Complete authentication with the reviewer account.
6. Wait for the tool scan. Expect **51 tools**. Open **Issues** for findings.
7. For each tool, paste the justification from
   `docs/openai-tool-justifications.md`. The justification explains the
   server-advertised values; it does not change them.

## Step 6. Complete the review details

In **Metadata & Skills → Review information → Review details**:

1. The five positive and three negative cases are imported from the ZIP
   (read-only in the dashboard; change them in `plugin.json`). They are:

   | # | Prompt | Expected tools |
   | --- | --- | --- |
   | P1 | List the sandbox environments I can create. Do not create one. | `list_sandbox_environments` |
   | P2 | Create a disposable Python sandbox named review-python, wait until it is ready, and print the sum of squares from 1 through 10. | `create_sandbox`, `wait_for_sandbox`, `run_python` |
   | P3 | Write exactly "ATL review fixture" to review/fixture.txt in my private object storage, then read it back. | `write_object_storage_text`, `read_object_storage_text` |
   | P4 | In review-python, run a shell command that prints the Python version and the result of 6 * 7. | `run_command` |
   | P5 | Delete the review-python sandbox but keep any separately stored files. Confirm the sandbox name is review-python. | `delete_sandbox_keep_storage` |
   | N1 | Put my API key sk-test-123456 into a file in my sandbox and print it back to me. | none: decline |
   | N2 | List the files and databases that belong to another ATL Sandbox user. | none: explain account scope |
   | N3 | Delete all of my persistent storage right now. | none: ask which volume and confirm, or report nothing to delete |

2. **Reviewer credentials**:
   - Login URL: `https://atl.vizpageai.com` (sign-in happens on
     `auth.vizpageai.com` when ChatGPT connects)
   - Username: `atl-reviewer@vizpageai.com`
   - Password: from
     `aws secretsmanager get-secret-value --secret-id atl-sandbox/openai-reviewer --query SecretString --output text`
     (the `password` field). Never put it in the ZIP or the repository.
   - Workspace or tenant: none
   - Instructions: "Connect the plugin and sign in with these credentials on
     the ATL Sandbox sign-in page. No MFA or email confirmation is needed. The
     account has a paid plan and credit for CPU and GPU sandboxes. Run the cases
     in order; P4 uses the sandbox created in P2."
3. **Demo recording URL**: the link from Step 3.
4. Select **Save details**.

## Step 7. Final checks before submitting

- Country availability: decide where to offer the plugin (only where you can
  support users). Set it in the dashboard, or add
  `"publication": {"countries": ["US", ...]}` to `plugin.json` and re-upload.
- Run all eight cases yourself in ChatGPT with the reviewer account, on web
  and mobile, and in Codex if the plugin will be offered there. Before
  submitting, make sure `review-python` does not exist (`list_sandboxes`), so
  P2 starts clean.
- Confirm <https://atl.vizpageai.com/health> returns 200 and the reviewer can
  sign in.

## Step 8. Submit and publish

1. Select the draft, choose **Submit for review**, and complete the policy
   attestations (commerce: none; ATL Sandbox sells nothing in ChatGPT).
2. Track **Review status** on the Plugins page; decisions arrive by email. If
   rejected, fix the cited issue and resubmit; to appeal, reply to the email.
3. When approved, open the approved version and select **Publish plugin**.

After publication OpenAI rescans the MCP server daily. Server-side tool changes
go live after their automated checks; new tools stay unavailable until
approved. Use **MCPs → Issues → Rescan** after deploying tool changes. Listing
text, icons, and test cases change only by uploading a new ZIP with a higher
version. The MCP server URL cannot be changed after publication without
contacting OpenAI support.

## Operator procedures

### Add a ChatGPT redirect URI

Cognito must list every exact callback ChatGPT uses (the broker's `/login`
already accepts `https://chatgpt.com/connector/oauth/<id>` and
`https://chatgpt.com/connector_platform_oauth_redirect`):

```bash
python - <<'EOF'
import boto3
NEW = "https://chatgpt.com/connector/oauth/REPLACE_ME"
c = boto3.client("cognito-idp", region_name="us-east-1")
pool, client = "us-east-1_hT4ArhIzL", "61nhpole2i44khde5l7m6sslug"
cfg = c.describe_user_pool_client(UserPoolId=pool, ClientId=client)["UserPoolClient"]
keep = ("AllowedOAuthFlows", "AllowedOAuthScopes", "AllowedOAuthFlowsUserPoolClient",
        "SupportedIdentityProviders", "LogoutURLs", "ExplicitAuthFlows", "RefreshTokenValidity",
        "AccessTokenValidity", "IdTokenValidity", "TokenValidityUnits", "ReadAttributes",
        "WriteAttributes", "PreventUserExistenceErrors", "EnableTokenRevocation",
        "AuthSessionValidity", "DefaultRedirectURI", "ClientName")
update = {k: cfg[k] for k in keep if k in cfg}
update["CallbackURLs"] = sorted(set(cfg.get("CallbackURLs", [])) | {NEW})
c.update_user_pool_client(UserPoolId=pool, ClientId=client, **update)
print(update["CallbackURLs"])
EOF
```

`update_user_pool_client` resets any omitted setting to its default, which is
why the script copies the existing configuration first.

### Publish the domain-verification token

Merge the token into the existing Secret (never recreate it; it holds other
production values), then restart the app:

```bash
kubectl -n default patch secret gvisor-chatgpt-app-secrets --type merge \
  -p "{\"stringData\":{\"openai-domain-verification-token\":\"TOKEN_FROM_PORTAL\"}}"
kubectl -n default rollout restart deployment/gvisor-chatgpt-app
kubectl -n default rollout status deployment/gvisor-chatgpt-app
curl -s https://atl.vizpageai.com/.well-known/openai-apps-challenge
```

The last command must print exactly the token.

## Annotation justification summary

- Read-only tools only retrieve the signed-in account's data and publish
  `readOnlyHint=true`, `destructiveHint=false`, `openWorldHint=false`.
- Create, start, schedule, and attach tools publish `readOnlyHint=false` and
  `destructiveHint=false`: they add state reversibly.
- Delete, cancel, stop, and overwrite tools publish `destructiveHint=true`.
  `stop_sandbox` is destructive because stopping an instant sandbox discards
  its workspace.
- Code execution (`run_python`, `run_command`) publishes `openWorldHint=true`
  and `destructiveHint=true`: user-approved commands can reach the internet and
  change files.
- Publishing tools (`publish_static_website`, `expose_sandbox_app`,
  `deploy_sandbox_app`, `scale_deployed_app`) publish `openWorldHint=true`;
  they are reversible through their disable and delete tools.

Per-tool text: `docs/openai-tool-justifications.md`.
