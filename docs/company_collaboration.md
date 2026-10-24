# Company knowledge collaboration: implementation plan

Status: implementation started with the workspace and access-control foundation described below. This plan supersedes the personal-only scope in the original specification. The earlier bug fixes remain intact.

## Product outcome and boundaries

An employee signs into a company workspace, discovers the bins they can access, adds or reads documents according to their role, and asks questions with citations drawn only from currently authorized sources. Administrators manage membership, departments/projects, sharing, and audit history. Existing personal data never becomes company-visible automatically. Chat transcripts remain private to their author in this release; sharing documents does not share conversations.

Clerk continues to verify identity. Application-owned workspaces, membership, and permissions live in Postgres so local membership removal immediately affects API authorization without waiting for token expiry. No email-domain auto-enrollment. A user may belong to several companies; the selected workspace scopes every list and newly created session. The server derives authorization from the stored resource and membership, never solely from a client-selected workspace ID.

## User experience and placement

Retain the current Fraunces headings, Manrope body, teal #0f5f58 actions, white surfaces, #d9e1ea borders, restrained rounded panels, and existing responsive chat layout. Reuse existing buttons, form controls, spacing and error patterns. No redesign of the application shell.

```
Desktop top bar
[Self-RAG Atlas] [Personal / Company switcher] [Bins] [Chat] [History] [Settings] [Account]

Bins
[Company name / Personal]                  [Create bin]
[search] [All accessible / Company / Private / Restricted]
[existing bin cards: title, visibility, your permission]
[selected bin: description, owner, allowed actions]
[Documents | Access]
[document list / upload or paste form]     [sharing editor, when authorized]

Settings inside a company
[Workspace] [People] [Departments & projects] [Activity]
[role-aware content and actions]
```

The workspace selector stays visible while chatting. Switching workspace aborts the browser stream, clears cached data, resets the active session, and returns to the bin list. On mobile the top bar wraps, controls become full-width, member rows become compact cards and other tables scroll horizontally, and primary actions remain reachable. Every input has a visible label; busy actions disable duplicate submissions and report errors inline. No color-only permission indicators.

New company flow: sign in -> create company (name only) -> creator becomes owner -> invite colleagues or create a shared bin -> upload -> wait for ready -> chat with selected accessible bins. Empty states offer the next available action. A viewer sees useful reading actions without edit controls.

Invite flow: admin enters email and role -> backend returns a one-time copyable invitation link -> recipient signs in -> reviews company and role -> accepts using a verified identity matching the invited email -> workspace becomes available. This slice does not send emails. Tokens are hashed at rest, expire, and can be revoked. Tokens are never included in normal invitation lists, audit logs, or analytics.

Employee flow: choose company -> browse available company/restricted bins -> inspect a bin's documents -> select bins in chat -> open authorized source previews. Access-denied states use generic wording and do not reveal the hidden resource's title or owner.

Offboarding flow: owner/admin reviews member role -> removes membership -> explicit direct/group grants are cleared -> fresh reads, uploads, history and replay requests recheck access. Company documents remain company resources. Private documents are not silently published. Ownership transfer requires an explicit audited action by a current manager; administrators cannot use transfer to bypass private-bin access. Transfer private work before offboarding, or use a separately approved recovery process. The last active owner cannot be removed or demoted.

## Access policy

| Workspace role | Read accessible bins | Create/upload/edit | Manage people/groups | Grant owner role |
| --- | --- | --- | --- | --- |
| Owner | Yes | Yes | Yes | Yes |
| Admin | Yes | Yes | Yes, except owners | No |
| Editor | Yes | Where bin policy permits | No | No |
| Viewer | Yes | No | No | No |

Workspace membership is required even for bins created by that person. Workspace role is a ceiling: a viewer cannot gain edit rights through a bin grant. Legacy personal bins continue to require their original owner.

Bin visibility:
- Private: accessible only to its active creator. Workspace administrators do not automatically read private content.
- Company: readable by all active workspace members; workspace editors/admins/owners can contribute. Creator or workspace admins can manage sharing/delete.
- Restricted: creator plus explicitly granted employees or groups. Groups represent departments or projects; each grant is viewer/editor. Workspace admins manage non-private company resources.

Sharing changes are explicit and audited. The UI states who will gain access before saving. Private is the default when creating a bin. No public links. Cross-workspace users/groups cannot be granted access. Moving a bin between companies is excluded: use an explicit import/export flow later.

## Data model and migration

Add workspaces; workspace_members (unique company/user, role and active flag); workspace_invitations (email, role, token hash, expiry, status, inviter); workspace_groups (department/project); workspace_group_members; bin_grants (exactly one user or group principal); workspace_audit_events (actor, action, resource type/ID, safe metadata, timestamp).

Add nullable workspace_id and visibility to bins, and nullable workspace_id to sessions. Null preserves legacy personal scope. Keep creator attribution separate from effective permissions. New namespaces are generated on the server. The migration does not publish, move, or re-embed old personal data.

Use database unique/check constraints and transaction locks around membership/invitation/group/sharing mutations. Serialize membership changes on the workspace row to enforce the last-owner invariant during concurrent requests. All invitation and owner changes are idempotent or return a clear conflict. Use bounded list endpoints and indexes on membership, workspace, bin principals and audit date.

## Backend implementation order

1. Add models and reversible Alembic migration; verify upgrade/downgrade/upgrade on isolated Postgres.
2. Build one permission service used by bins, uploads, status, item previews/downloads, retrieval, session/history and SSE replay. Keep inaccessible objects at 404 and visible-but-read-only mutations at 403.
3. Add workspace creation/listing, membership/role/offboarding, invitation creation/revocation/acceptance, group membership, sharing and audit APIs. Require a verified email for email-bound invite acceptance; do not trust an email string without verification.
4. Integrate accessible bins with the existing chat pipeline. Validate all selected IDs together; do not partially answer from unauthorized selections. Record source bin IDs per message. When previously used sources become inaccessible, withhold the derived message/citations and explain that access changed. Revalidate before persisting/delivering/replaying company-derived answers. Stop a stream if access is revoked during generation. Previously downloaded content cannot be recalled.
5. Add document listing, authenticated download and contributor attribution for shared bins. Add source previews and individual deletion with stable document/version references in the following lifecycle slice. Authorization follows the containing bin, not the uploader. Serialize deletion and ingestion as already established. No user-controlled filesystem paths.
6. Add frontend workspace context, cache separation, company setup, people/groups/activity, sharing editor and accessible-bin selection. Preserve existing chat layout and disable unavailable write actions.
7. Add database/API/UI regressions and visual checks; update the original product specification and operating guide.

## Versioning and document maintenance: following slice

Implement stable Document identity and immutable DocumentVersion records linked to ingestion items. States: queued, processing, ready, failed, superseded. Existing items become version 1 without changing their text or chunk IDs. Uploading a replacement creates a pending version; the previous ready version remains searchable until the replacement is fully indexed. Activation is transactional with a version counter, and retrieval filters to active versions. A stale/slow older job cannot replace a newer successfully activated version. Failed replacements leave the previous ready version active. Retain who uploaded each version, timestamps, source hash and optional change note; duplicate identical uploads prompt to reuse the current version. Version history is read-only with explicit restore-as-new-version. Citations preserve stable document/version/page identifiers; existing answers do not silently switch to newer text. Document owner transfer is audited, and company resources survive employee removal.

UI: document row -> version badge -> history side panel; Replace document is available to editors and opens the existing upload pattern with a change-note field. Show Current / Processing replacement / Previous / Failed labels. Never make a replacement look current before ingestion succeeds. Version comparison and generated change summaries come after reliable activation and citation provenance.

## Edge cases and expected behavior

| Case | Expected behavior / coverage |
| --- | --- |
| Forged company/bin/group/member IDs | Membership and resource-level checks; no cross-company metadata, previews, vectors, or audit records |
| Reused/expired/revoked invite; concurrent accepts | Token hash lookup + expiry/status + workspace lock; at most one membership change; clear conflict |
| Wrong/unverified invite email | Refuse acceptance; prompt to use a verified matching account; no domain-based fallback |
| Already a member | Accept without duplicate membership or silent role escalation |
| Last owner removed/demoted concurrently | Workspace lock + active-owner count; at least one owner remains |
| Admin attempts to edit an owner | Refuse; owner role changes require an owner |
| Membership revoked with JWT still valid | Database membership wins on the next operation |
| Removed member rejoins | Explicit grants and group memberships do not silently return |
| Private bin belonging to removed employee | Remains private; no automatic sharing or admin read bypass; transfer before offboarding or use a separately approved recovery process |
| Group deleted or user removed from group | Effective access disappears immediately; no stale vector allow-list cached across requests |
| Sharing changed during chat generation/replay | Recheck selected source permissions before sensitive output; terminate with generic access-changed event if revoked |
| Old history includes revoked/deleted sources | Withhold derived answer/citations/stream metadata; show an access-changed placeholder without source names |
| Workspace changed during upload/chat | Cancel browser operation and separate cache/session context; server resource authorization remains authoritative |
| User account switched in same browser | Clear workspace choice, query cache and transient chat state; abort requests from previous identity |
| Viewer calls write endpoint directly | 403 even when UI hides action; grants cannot exceed workspace role ceiling |
| Duplicate names | Allow user-friendly company/bin names; use UUIDs for identity and namespaces |
| Legacy data | Stays owner-only under Personal; no automatic company migration |
| Invitation creation email-delivery failure | No automatic email delivery in first slice; admin has copyable link and revoke/reissue controls |
| Audit access | Owner/admin only; no raw content, invitation tokens, provider secrets, or private document excerpts |
| Deletion/external provider failure | Preserve retryable metadata; do not claim atomic cleanup across Postgres, files and Pinecone |
| Scanned/empty/unsupported file | Existing safe ingestion errors; file stays visibly failed and retryable; OCR is a separate feature |
| Version races/failure/rollback | Previous ready version remains active until a valid replacement is committed; older jobs cannot overtake newer version |
| Revoked user already downloaded an answer/file | Cannot recall local copies; deny subsequent server access |
| Large company | Paginate people/documents/audit, debounce search, avoid fetching every colleague's messages |
| Offline/timeout/conflict | Keep entered form data, show a retryable inline error; refresh stale membership/policy on 409 |
| Multiple browser tabs | Each request rechecks access; cache resets on identity/workspace changes; reconnect never assumes old rights |

## Acceptance and release gates

A real Postgres test matrix covers owner/admin/editor/viewer, private/company/restricted, direct/group grants, outsiders, offboarded users, expired tokens and concurrent owner changes. Add tests for upload/status/download/history/resume after revocation and for mixed authorized/unauthorized selections. Preserve the prior backend/frontend regression suites. Build the frontend; check desktop/mobile screenshots and keyboard flow with Playwright. No live Clerk/Pinecone credentials are required for the tests; integration boundaries use controlled fakes. Do not claim live identity/email delivery or version management is complete until the corresponding acceptance gates pass.

Roll out additively: migrate -> deploy backend -> deploy UI -> create a company -> invite a small pilot -> explicitly share selected bins -> validate revocation and audit -> expand. Keep backups and a tested migration rollback. Future work includes version activation, organization identity-provider provisioning/SSO, external connectors, shared chat threads and per-company billing; these are separate from the initial access-control slice.


## Implementation delivered in the first increment

- Additive migration `20261024_0006`, preserving existing bins and sessions under Personal.
- Company creation/rename/list, four roles, membership changes and offboarding with last-owner serialization.
- Copyable invitation links, seven-day expiry, hashed token storage, verified-email inspection/acceptance, revocation, delayed-inviter permission check and concurrent acceptance protection. Existing members do not gain a higher role by accepting a link.
- Department/project groups, member selection and group grants. Group edits compare the original member snapshot to reject stale access changes.
- Private/Company/Restricted bins, direct and group read/contribute grants, workspace role ceiling, audited access and ownership transfer. Sharing forms keep their original revision even during background refreshes.
- Paginated server search for bins, document library/status, authenticated original downloads, contributor attribution, role-aware upload controls and persistent document status. Successful uploads refresh the document list. Partial batch-upload failures retain failed files for retry without losing successful jobs.
- Workspace picker and separate query caches per account/company; switches abort requests/streams and reset conversation state. Settings has Workspace, People, Departments & projects, and Activity sections. Mobile navigation uses three compact rows; forms stack and member rows become compact cards.
- Explicit chat source reset for bins removed from the picker; access-changed events clear partial drafts, citations and resume cursors and refresh history.
- Retrieval and session scope validation. Company assistant history, stored citations, stream journals and live/replayed frames recheck current source access. A failed permission check withholds derived content. Heartbeats also check membership while a provider is taking time.
- Global usage/ingestion operational endpoints now require an explicit operator allow-list rather than any signed-in employee.
- Follow-up fixes discovered during verification: preserve webhook profile emails when JWTs omit email; register usage-rollup metadata so Alembic does not propose dropping its table; constrain SQLAlchemy below 2.1 to match the installed OpenTelemetry integration's supported range.

Document versions/replacements, individual document deletion, source preview navigation, shared chats, connectors, SSO/provisioning, and company billing are **not implemented** in this increment. Individual deletion is intentionally paired with document-level citation provenance: a bin-only permission check must not leave deleted excerpts readable in historical answers. Existing whole-bin deletion remains available through the API and invalidates derived company history access.

## Remaining delivery sequence and acceptance criteria

### Increment 2 — Document lifecycle and source navigation

Introduce `Document` (workspace/bin, owner, title, active_version_id, archived_at) and immutable `DocumentVersion` (document, sequence, item, uploader, source hash, change note, state, timestamps). Preserve the existing Item identity for initial imports. Ingestion produces vectors for an unpublished version, then locks the Document to activate only the intended latest ready replacement. Keep the prior ready version searchable until activation succeeds. Use a transactional outbox for vector/file cleanup so provider failures can be retried without publishing a partially removed document.

Retrieval must compare candidate document/version IDs against live SQL state, in addition to bin ACLs, before passing chunks to the model. This protects against stale vectors after deletion or replacement. Add item/document/version/page provenance to citations and saved messages; redact historical answers when any required document is no longer available under the applicable retention policy. Do not expose source storage paths.

Place a version badge and overflow menu on each document row: Preview, Download, Replace, Version history, Transfer responsibility, Archive. Preview opens a source panel beside the answer, or a full-screen sheet on mobile, positioned at the cited page/excerpt. Replace reuses the upload form with a change note. Deletion is explicit about its effect on search and saved citations. Restore creates a new version, retaining the audit trail.

Acceptance: replacement failure preserves the previous ready source; concurrent/slow jobs cannot overtake newer versions; duplicate hashes in another company never reveal that company's content; partial cleanup retries safely; citations do not drift to newer text; archived/deleted sources disappear from retrieval and fresh history reads; empty/scanned files show actionable status without becoming current.

### Increment 3 — Improve answer quality and knowledge maintenance

Build a workspace-scoped evaluation set of representative questions, expected source passages and forbidden-source cases before changing ranking. Measure retrieval recall, citation support, abstention, latency and cost. Add hybrid keyword/vector retrieval and reranking behind flags only when the evaluation set demonstrates improvement. Search and reranking inputs remain permission-filtered; never filter only after an answer has been generated.

Add document owner, review-due date, last verified date, authoritative/draft status and project/department metadata. Surface stale and conflicting policies in document rows and citations. Offer a concise clarification when the question could refer to several teams or versions. Treat retrieved documents as untrusted content; evaluate embedded prompt instructions, fabricated citations and requests to reveal hidden resources. Feedback should capture answer/source IDs and a reason, without publishing a person's private conversation to colleagues. Use aggregated workspace reports for administrators and explicit consent if an employee submits a transcript to a maintainer.

Place quick answer feedback next to citations, maintenance reminders on the document detail panel, and workspace quality/coverage reports under Settings. Avoid adding setup fields to the chat composer. Acceptance: no hidden-resource leakage through snippets, counts, caches, feedback, provider traces or reports; clear grounded/ungrounded labeling; a useful no-answer state; measured quality improvement and a rollback flag.

### Increment 4 — Connect existing company tools and scale administration

Add one connector at a time (selected company document sources), with explicit administrator consent, encrypted server-side credentials, checkpointed sync, idempotent source IDs, retry/backoff, tombstones and source permission synchronization. Connector access must be the intersection of source ACLs and application policy. A failed permission sync fails closed for affected documents. Surface connected source, last sync and errors in Settings → Sources; employees continue using the same bins and chat flow.

Then add company identity-provider SSO/provisioning and operational quotas/retention/export controls. Provisioning removal must use the same offboarding service as manual removal. Add searchable/paginated people/group pickers beyond the initial bounded selectors and searchable session history beyond the current list flow. Chat bin selection currently loads up to 500 accessible bins; replace it with server search and paged selection before companies approach that scale. Company deletion and legal retention need an explicit policy and reviewable export/recovery flow before implementation.

Acceptance: renamed/moved/deleted external documents reconcile correctly; revoked external access cannot survive sync failure; credential rotation and disconnected sources have clear recovery states; provisioning races preserve at least one owner or route to an audited recovery process; costs and quotas are isolated by company; restore drills and staged rollout complete before broad deployment.

## Pilot and verification notes

Apply the migration to a backed-up environment, configure Clerk including its server secret for invitation acceptance, and configure `OPERATOR_CLERK_USER_IDS` only for trusted operators. Keep Prometheus on a protected operational network. The migration downgrade removes company membership/sharing metadata; use it only with a reviewed backup/restore plan, not as a way to preserve an active company's access policy.

The automated suite uses real isolated Postgres for application state and controlled provider boundaries. Browser review uses synthetic people/documents and a local-only identity adapter; that adapter is outside application source and is removed from the deliverable. A live Clerk invitation acceptance and live Pinecone/LLM pilot remain deployment gates. No invitation emails are sent by this release; administrators explicitly copy links.

Identity verification implementation reference: [Clerk Backend API](https://clerk.com/docs/reference/backend-api). Application authorization and the membership database remain authoritative for company access.
