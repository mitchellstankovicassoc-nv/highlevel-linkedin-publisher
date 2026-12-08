# HighLevel LinkedIn Publisher

A self-hosted publisher for LinkedIn Company Pages. Approve a Social Planner post in HighLevel, then publish a copy with native personal mentions through LinkedIn's official API. Posts appear under the configured company page. The dashboard shows activity and lets the team register profiles by display name and LinkedIn profile URL.

## Platform access

- **LinkedIn:** Register a developer app under your company Page and request [Community Management API access](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/community-management-app-review). Development is for integration testing. Apply for Standard for production. The Page admin's OAuth token needs `w_organization_social` and access to the restricted `r_organization_followers` lookup. LinkedIn only grants People Typeahead access to select developers. Approval for publishing alone does not guarantee access to member lookup. A person must be discoverable by the Page's follower lookup and allow mentions.
- **HighLevel:** Create a location-level Private Integration token with `socialplanner/post.readonly`. Use the ID of the sub-account where posts are approved. HighLevel's [Get post API](https://marketplace.gohighlevel.com/docs/2023-02-21/ghl/social-planner/get-post/) supplies the caption, approval status, connected accounts, media, and display date.
- **Hosting:** Run Python 3.11 or newer with a persistent local SQLite directory behind an HTTPS reverse proxy. Keep one app process running. Configure the reverse proxy to pass the Authorization header, cap request bodies, and limit repeated login attempts. The dashboard uses one shared team login in this release.

## Configure the publisher

1. Copy `.env.example` to `.env`. Keep it outside any public deployment, commits, and logs. Generate distinct long values for `DASHBOARD_PASSWORD` and `WEBHOOK_SECRET`, for example with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`.
2. Fill in the LinkedIn company URN, a [supported marketing API version](https://learn.microsoft.com/en-us/linkedin/marketing/versioning), and an authorized admin access token. For a test, use the [LinkedIn Developer Portal Token Generator](https://learn.microsoft.com/en-us/linkedin/shared/authentication/developer-portal-tools) if available for your app. Replace the token before it expires and restart. Credentials are supplied through the host environment.
3. Fill in the HighLevel settings. Choose one source social account such as your Facebook Page and set its Social Planner ID as `GHL_ANCHOR_ACCOUNT_ID`. Put any LinkedIn Social Planner account IDs in `GHL_LINKEDIN_ACCOUNT_IDS` as a space-separated list for duplicate protection. Create an internal Social Planner tag such as **LinkedIn via publisher** and set `GHL_ROUTING_TAG_ID` to its internal ID as returned in the Get post response's `tags` array. For image posts, set `GHL_MEDIA_HOSTS` to the exact trusted CDN hosts returned in the media URLs, separated by spaces and without wildcards.
4. Load the settings and run `python3 app.py`. On macOS/Linux, in a shell, use `set -a; source ./.env; set +a`. Quote settings that contain spaces when writing the env file. Open the dashboard at the base URL. Use its form to register the exact LinkedIn display names and URLs. A name must appear with exact spelling and case in the approved caption. Prefixing it with an @ is optional. There are no special placeholders to show on the other channels.

## Wire the HighLevel workflow

1. In the MSA location, create a workflow with the **Social Planner Posts** trigger. Set **Post Status** to **Approved**, **Social Account** to the single source account, and **Tags** to the internal routing tag. Filtering on a single source account avoids processing one approval event per destination.
2. Add **Custom Webhook**. Set **POST**, **Bearer Token** auth with the value of `WEBHOOK_SECRET`, and `Content-Type: application/json`. Send to `https://YOUR-HOST/webhook/highlevel`.
3. Set the JSON body to `{"postId":"INSERT_POST_ID_HERE"}`. Replace the placeholder with **Custom Values → Social Planner Posts → Post ID** in HighLevel. Use the picker for the actual token.
4. Test with a future post routed to the source channel. Include the internal tag, leave LinkedIn unchecked in Social Planner for that post, and approve it. Confirm the job shows **preview** in the app with the intended names. The app makes real read and lookup requests in preview mode but never submits a LinkedIn post.
5. Once ready to publish, set `PUBLISH_MODE=live`, restart, and approve a fresh pilot post with a future time. Earlier preview entries stay in preview. Open the resulting LinkedIn post and verify the rendered name clicks through to the intended profile.

## Publishing behavior

The app rechecks the HighLevel approval and reads the latest post details at the scheduled time. The worker wakes every few seconds and sends the post to LinkedIn. Image transfers and API processing can delay publication beyond that time. This release covers text and standard JPEG/PNG image posts. LinkedIn's automatic treatment of text URLs may differ from HighLevel link cards. Videos, PDFs, and other formats need to be scheduled directly in LinkedIn. A post for LinkedIn only can be scheduled natively on LinkedIn because the workflow requires a source channel.

The dashboard lists blocked and uncertain jobs. Correct a blocked job, then use a new future schedule and replay the approved workflow. If the job says **verify**, check the LinkedIn Page before trying again. The app avoids automatic replays when LinkedIn might already have accepted a post. Back up the SQLite database to preserve the publication history and duplicate protection.

## Verify locally

```sh
python3 -m unittest -v
```

The tests mock HighLevel and LinkedIn. A preview and a live pilot with a real app-approved token are separate deployment checks.
